"""Kuechenbon ueber die Druckbruecke: abholen, Rueckmeldung, Waechter (T-4.6, docs/04 §Kuechenbon).

Der Server steht im Rechenzentrum, der Bondrucker im Lokal. Der Server erreicht
den Drucker nicht, die Druckbruecke im Lokal den Server schon: sie holt faellige
Bons ab (`claim_tickets`), druckt und meldet zurueck (`ack_ticket`). Kein Loch in
der Firewall des Restaurants, und faellt die Bruecke aus, warten die Bons in der
Outbox, statt verloren zu gehen.

Regeln:
- Abholen zaehlt als Versuch und leiht den Bon fuer `LEASE_SECONDS` aus. Kommt
  keine Rueckmeldung, ist er danach wieder faellig. Die Bruecke erkennt einen
  schon gedruckten Bon und druckt ihn nicht zweimal.
- Ein Bon, zu dem es schon eine hoehere Revision gibt, wird nicht mehr
  ausgeliefert: die Kueche soll nie einen ueberholten Stand kochen (docs/04
  §confirm, Vertrag b). Er gilt als erledigt, `last_error` sagt warum.
- `handover_state` folgt nur dem Bon mit der neuesten Revision (Vertrag c).
- Rot wird die Karte, sobald die Kueche den Bon nicht hat: beim ersten
  Druckfehler oder wenn ein faelliger Bon `PICKUP_TIMEOUT_SECONDS` lang nicht
  abgeholt wurde (Bruecke aus, Netz weg). Das Team sieht es sofort, nicht erst
  nach dem letzten Backoff. Der Bon bleibt faellig: kommt die Bruecke zurueck,
  druckt sie ihn, und die Karte wird wieder normal (CLAUDE.md §2 Regel 5).
- Beim Wechsel auf rot: Alarm im Log und `order.handover_failed` fuer n8n.
"""

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Integer, cast, exists, or_, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session

from api.core.errors import NotFound
from api.core.logging import get_logger, log
from api.domain.ordering.ticket import CANCELLED
from api.domain.reservations.slip import (
    IS_RESERVATION_SLIP,
    is_slip_of_a_reservation,
    still_booked,
)
from api.domain.status.bridge import note_poll
from api.events import enqueue
from api.events.outbox import MAX_ATTEMPTS, mark_attempt_failed, mark_sent
from api.events.types import KITCHEN, ORDER_HANDOVER_FAILED
from api.models import AuditLog, Order, OutboxEvent, Tenant

logger = get_logger("api.domain.ordering.handover")

# So lange darf die Bruecke fuer Druck und Rueckmeldung brauchen.
LEASE_SECONDS = 60
# So lange darf ein faelliger Bon unabgeholt liegen, bevor die Karte rot wird.
PICKUP_TIMEOUT_SECONDS = 60
CLAIM_LIMIT_MAX = 10
# What the print bridge reads (printbridge/bridge.py, escpos.py) and nothing more:
# a stolen kitchen token gets no phone number (security audit 02.11.2026). The
# outbox event keeps the whole payload for n8n.
SLIP_FIELDS = (
    "order_id",
    "type",
    "pickup_code",
    "customer_name",
    "ready_at",
    "address",
    "note",
    "revision",
    "correction_reason",
    "items_total_cents",
    "delivery_fee_cents",
    "total_cents",
    "items",
    # A reservation's slip (domain/reservations/slip.py).
    "party_size",
    "reserved_day",
    "reserved_time",
)
ITEM_FIELDS = ("quantity", "number", "name", "options", "note")
# A cancellation note only names the slip it voids: escpos prints no address and
# no note on it (security re-audit 02.11.2026).
NOT_ON_A_CANCELLATION = ("address", "note")


def _slip(payload: dict[str, Any]) -> dict[str, Any]:
    """The part of a kitchen event the bridge prints (`SLIP_FIELDS`)."""
    cancelled = payload.get("correction_reason") == CANCELLED
    drop = NOT_ON_A_CANCELLATION if cancelled else ()
    slip = {k: payload[k] for k in SLIP_FIELDS if k in payload and k not in drop}
    slip["items"] = [
        {k: item[k] for k in ITEM_FIELDS if k in item and k not in drop}
        for item in slip.get("items") or []
    ]
    return slip


PENDING = "pending"
SENT = "sent"
FAILED = "failed"

ACTOR = "system"
ACTION_HANDOVER_SENT = "order.handover_sent"
ACTION_HANDOVER_FAILED = "order.handover_failed"
WITHDRAWN = "not printed: order cancelled"
NOT_BOOKED = "reservation cancelled, deleted or past"
# Starts the `last_error` of a superseded ticket that may have printed.
UNANSWERED = "no answer: "


def _revision(event: OutboxEvent) -> int:
    return int(event.payload.get("revision") or 0)


def _order_id(event: OutboxEvent) -> uuid.UUID:
    return uuid.UUID(event.payload["order_id"])


def _newest_revision(session: Session, event: OutboxEvent) -> int | None:
    """Hoechste Revision unter allen Bons dieser Bestellung."""
    return session.scalar(
        select(cast(OutboxEvent.payload["revision"].astext, Integer))
        .where(
            OutboxEvent.tenant_id == event.tenant_id,
            OutboxEvent.event_type.in_(KITCHEN),
            OutboxEvent.payload["order_id"].astext == event.payload["order_id"],
        )
        .order_by(
            cast(OutboxEvent.payload["revision"].astext, Integer).desc().nulls_last()
        )
        .limit(1)
    )


def _tickets_of(order: Order) -> tuple[ColumnElement[bool], ...]:
    return (
        OutboxEvent.tenant_id == order.tenant_id,
        OutboxEvent.event_type.in_(KITCHEN),
        OutboxEvent.payload["order_id"].astext == str(order.id),
    )


def may_hold_a_slip(session: Session, order: Order) -> bool:
    """May the bridge have printed a slip of this order? A ticket it picked up
    whose pickup got no error back: acked as printed, or never answered (the
    network went down after the print). A reported print error, a ticket never
    picked up and one superseded before its print are no slip; one superseded
    while its answer was open is. The card's state cannot tell: the watchdog
    turns it red after a lost ack, and a newer ticket's error turns it red while
    an older slip is at the register."""
    return bool(
        session.scalar(
            select(
                exists().where(
                    *_tickets_of(order),
                    OutboxEvent.attempts > 0,
                    or_(
                        OutboxEvent.last_error.is_(None),
                        OutboxEvent.last_error.startswith(UNANSWERED),
                    ),
                )
            )
        )
    )


def withdraw_tickets(session: Session, order: Order, now: datetime) -> bool:
    """Take back the tickets of a cancelled order that nobody printed. True when
    a slip may exist all the same. Does not commit; the caller holds the order.

    A ticket never picked up goes, and so does one with a reported print error:
    still due, it would print the order once the printer is back. One picked up
    and not answered stays: the note's revision passes it over at the next pickup.

    SKIP LOCKED as in `send_ticket`: an answer takes the ticket first and then
    the order, so waiting here could deadlock with it. A ticket a pickup holds
    right now is on its way out, so a ticket left pending counts as a slip.
    """
    pending = (*_tickets_of(order), OutboxEvent.status == PENDING)
    unprinted = session.scalars(
        select(OutboxEvent)
        .where(
            *pending,
            or_(OutboxEvent.attempts == 0, OutboxEvent.last_error.is_not(None)),
        )
        .with_for_update(skip_locked=True)
    ).all()
    for event in unprinted:
        mark_sent(event, now, count_attempt=False)
        event.last_error = WITHDRAWN
    session.flush()
    held = bool(session.scalar(select(exists().where(*pending))))
    return held or may_hold_a_slip(session, order)


def _is_current(session: Session, event: OutboxEvent) -> bool:
    return _revision(event) >= (_newest_revision(session, event) or 0)


def _order(session: Session, event: OutboxEvent) -> Order | None:
    return session.scalar(
        select(Order)
        .where(Order.id == _order_id(event), Order.tenant_id == event.tenant_id)
        .with_for_update(key_share=True)
        # Nach dem Warten auf die Sperre den Stand der Datenbank, nicht den alten.
        .execution_options(populate_existing=True)
    )


def _to_red(session: Session, event: OutboxEvent, reason: str) -> None:
    """Karte rot, wenn dieser Bon der aktuelle ist und die Kueche ihn noch nicht hat.

    Erst die Bestellung sperren, dann die Revision pruefen: eine Korrektur, die
    gerade committet, haelt dieselbe Sperre. Vorher gelesen, galte ein Bon als
    aktuell, den die Korrektur eben ueberholt hat (Codex PR #143).
    """
    order = _order(session, event)
    if order is None or not _is_current(session, event):
        return
    # Nur aus `pending`: `sent` hat ein anderer Bon derselben Revision schon
    # geschafft ("Nochmal senden"), `failed` ist schon gemeldet.
    if order.handover_state != PENDING:
        return
    order.handover_state = FAILED
    _audit(session, event, order, ACTION_HANDOVER_FAILED, reason)
    # Alarm: die Kueche hat den Bon nicht, ein Mensch muss ran (docs/02 §Ausfall).
    log(
        logger,
        logging.ERROR,
        "Alarm: Kuechenbon nicht angekommen",
        event_id=str(event.id),
        order_id=str(order.id),
        revision=_revision(event),
        reason=reason,
    )
    enqueue(
        session,
        tenant_id=event.tenant_id,
        event_type=ORDER_HANDOVER_FAILED,
        payload={
            "order_id": str(order.id),
            "call_id": str(order.call_id),
            "pickup_code": order.pickup_code,
            "revision": _revision(event),
            "reason": reason,
        },
    )


def _to_sent(session: Session, event: OutboxEvent) -> None:
    # Reihenfolge wie in `_to_red`: Sperre vor der Revisionspruefung.
    order = _order(session, event)
    if order is None or not _is_current(session, event):
        return
    if order.handover_state in (PENDING, FAILED):
        order.handover_state = SENT
        _audit(session, event, order, ACTION_HANDOVER_SENT)


def _audit(
    session: Session,
    event: OutboxEvent,
    order: Order,
    action: str,
    reason: str | None = None,
) -> None:
    """Jeder Wechsel der Karte steht im audit_log (docs/02 §7), ohne Personendaten."""
    payload: dict[str, Any] = {
        "call_id": str(order.call_id),
        "event_id": str(event.id),
        "revision": _revision(event),
    }
    if reason:
        payload["reason"] = reason
    session.add(
        AuditLog(
            tenant_id=order.tenant_id,
            actor=ACTOR,
            action=action,
            entity="order",
            entity_id=order.id,
            payload=payload,
        )
    )


def _supersede(event: OutboxEvent, newest: int, now: datetime) -> None:
    """Ueberholter Bon: erledigt, ohne Druck und ohne Alarm."""
    # Picked up and never answered: it may lie at the register (`may_hold_a_slip`).
    unanswered = event.attempts > 0 and event.last_error is None
    mark_sent(event, now, count_attempt=False)
    head = UNANSWERED if unanswered else "nicht gedruckt: "
    event.last_error = f"{head}ueberholt von Revision {newest}"


def _local_times(
    session: Session, tenant_id: uuid.UUID, now: datetime
) -> tuple[ZoneInfo, str]:
    """Zeitzone des Betriebs: der Bon zeigt Europe/Berlin, egal wo die Bruecke laeuft."""
    # scalar_one: only called with tickets of this tenant, and their foreign key
    # guarantees the row.
    tz = ZoneInfo(
        session.execute(
            select(Tenant.timezone).where(Tenant.id == tenant_id)
        ).scalar_one()
    )
    return tz, now.astimezone(tz).strftime("%H:%M")


def _booked(session: Session, event: OutboxEvent, now: datetime) -> bool:
    return bool(
        session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.id == event.id, still_booked(now))
        )
    )


def _take_back(event: OutboxEvent, now: datetime) -> None:
    # Picked up and never answered: it may lie at the printer (as `_supersede`).
    unanswered = event.attempts > 0 and event.last_error is None
    mark_sent(event, now, count_attempt=False)
    head = UNANSWERED if unanswered else "not printed: "
    event.last_error = f"{head}{NOT_BOOKED}"


def _settle_reservation_slips(session: Session, now: datetime) -> None:
    """A reservation's slip is due only while its table stands, and it belongs
    to no order, so the order watchdog never ends it. Take back the one
    whose reservation is gone or past (a silent bridge would keep it queued
    with the guest's name), and fail the one whose last pickup got no answer.
    Neither touches a card or raises an alarm: the tablet shows the table."""
    cutoff = now - timedelta(seconds=PICKUP_TIMEOUT_SECONDS)
    slips = session.scalars(
        select(OutboxEvent)
        .where(
            OutboxEvent.event_type.in_(KITCHEN),
            OutboxEvent.status == PENDING,
            IS_RESERVATION_SLIP,
            or_(
                ~still_booked(now),
                (OutboxEvent.attempts >= MAX_ATTEMPTS)
                & (OutboxEvent.next_attempt_at <= cutoff),
            ),
        )
        .with_for_update(skip_locked=True)
    ).all()
    for event in slips:
        if _booked(session, event, now):
            mark_attempt_failed(
                event, "no answer from the print bridge", now, count_attempt=False
            )
        else:
            _take_back(event, now)
    session.commit()


def claim_tickets(
    session: Session,
    tenant_id: uuid.UUID,
    now: datetime,
    limit: int = 5,
    *,
    reservation_slips: bool = False,
) -> list[dict[str, Any]]:
    """Faellige Bons fuer die Druckbruecke, aelteste zuerst. Committet.

    SKIP LOCKED: zwei Bruecken oder ein Bon, den das Tablet gerade neu schreibt,
    blockieren sich nicht, und kein Bon geht zweimal gleichzeitig raus.
    """
    limit = max(1, min(limit, CLAIM_LIMIT_MAX))
    rows = session.scalars(
        select(OutboxEvent)
        .where(
            OutboxEvent.tenant_id == tenant_id,
            OutboxEvent.event_type.in_(KITCHEN),
            OutboxEvent.status == PENDING,
            OutboxEvent.next_attempt_at <= now,
            # Ein Bon ohne Versuche mehr raeumt der Waechter ab.
            OutboxEvent.attempts < MAX_ATTEMPTS,
            # A bridge that does not print the reservation layout would print
            # the slip as an order (#863): it never gets one.
            *(() if reservation_slips else (~IS_RESERVATION_SLIP,)),
        )
        # Orders first: a backlog of reservation slips must not keep an order
        # unclaimed until the watchdog turns its card red.
        .order_by(IS_RESERVATION_SLIP, OutboxEvent.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    tickets = []
    tz, print_time = _local_times(session, tenant_id, now) if rows else (None, None)
    for event in rows:
        if is_slip_of_a_reservation(event) and not _booked(session, event, now):
            _take_back(event, now)
            continue
        newest = _newest_revision(session, event) or 0
        if _revision(event) < newest:
            _supersede(event, newest, now)
            continue
        event.attempts += 1
        # The answer to this pickup is still open: without one the bridge may
        # have printed it (`may_hold_a_slip`).
        event.last_error = None
        event.next_attempt_at = now + timedelta(seconds=LEASE_SECONDS)
        ready_at = event.payload.get("ready_at")
        tickets.append(
            {
                "id": str(event.id),
                "attempt": event.attempts,
                "ticket": _slip(event.payload),
                # Uhrzeiten schon in Ortszeit des Betriebs: die Bruecke kennt
                # keine Zeitzone (CLAUDE.md §8, Anzeige in Europe/Berlin).
                "ready_time": datetime.fromisoformat(ready_at)
                .astimezone(tz)
                .strftime("%H:%M")
                if ready_at
                else None,
                "print_time": print_time,
            }
        )
    # Every poll, also one with nothing to fetch: the bridge's sign of life.
    note_poll(session, tenant_id, now)
    session.commit()
    return tickets


def ack_ticket(
    session: Session,
    tenant_id: uuid.UUID,
    event_id: uuid.UUID,
    ok: bool,
    now: datetime,
    error: str | None = None,
) -> str:
    """Rueckmeldung der Bruecke. Liefert den Stand des Bons. Committet.

    Wiederholte Rueckmeldung (Netz weg nach dem Druck) aendert nichts mehr.
    """
    event = session.scalar(
        select(OutboxEvent)
        .where(
            OutboxEvent.id == event_id,
            OutboxEvent.tenant_id == tenant_id,
            OutboxEvent.event_type.in_(KITCHEN),
        )
        .with_for_update()
    )
    if event is None:
        raise NotFound("ticket_not_found")
    if event.status != PENDING:
        session.commit()
        return event.status
    if ok:
        mark_sent(event, now, count_attempt=False)
        _to_sent(session, event)
    else:
        reason = (error or "Druck fehlgeschlagen").strip() or "Druck fehlgeschlagen"
        final = mark_attempt_failed(event, reason, now, count_attempt=False)
        # A reservation's slip is no kitchen ticket: the tablet shows the table.
        if final and not is_slip_of_a_reservation(event):
            log(
                logger,
                logging.ERROR,
                "Alarm: Kuechenbon endgueltig fehlgeschlagen",
                event_id=str(event.id),
                attempts=event.attempts,
                last_error=event.last_error,
            )
        _to_red(session, event, reason)
    session.commit()
    return event.status


def sweep(session: Session, now: datetime) -> int:
    """Waechter, laeuft im Dispatcher-Prozess. Liefert, wie viele Karten rot wurden.

    Faellt die Bruecke aus, fragt niemand nach Bons, und ohne Waechter bliebe die
    Karte gruen, waehrend die Kueche nichts weiss.

    Sperrreihenfolge wie im Tablet: erst die Bestellung, dann der Bon. Sonst
    ueberspringt "Nochmal senden" den vom Waechter gesperrten Bon, legt einen
    zweiten an, und der Waechter faerbt die Karte gleich danach wieder rot.
    """
    cutoff = now - timedelta(seconds=PICKUP_TIMEOUT_SECONDS)
    stale = select(OutboxEvent.id).where(
        OutboxEvent.event_type.in_(KITCHEN),
        OutboxEvent.status == PENDING,
        OutboxEvent.next_attempt_at <= cutoff,
    )
    # Nur, was etwas zu tun gibt: eine Karte, die noch nicht rot ist, oder ein
    # Bon ohne Versuche mehr. Eine rote Karte wird nicht alle 5 s neu gesperrt.
    candidates = session.scalars(
        stale.join(
            Order,
            Order.id == cast(OutboxEvent.payload["order_id"].astext, PG_UUID),
        )
        .where(
            or_(Order.handover_state == PENDING, OutboxEvent.attempts >= MAX_ATTEMPTS)
        )
        .order_by(OutboxEvent.created_at)
    ).all()
    turned = 0
    for event_id in candidates:
        probe = session.get(OutboxEvent, event_id)
        if probe is None:
            continue
        order = _order(session, probe)
        # Nach der Sperre der Bestellung neu lesen: das Tablet kann den Bon
        # inzwischen neu faellig gemacht oder die Bruecke ihn gemeldet haben.
        event = session.scalar(
            stale.where(OutboxEvent.id == event_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
            .with_only_columns(OutboxEvent)
        )
        if event is None:
            session.commit()
            continue
        if event.attempts >= MAX_ATTEMPTS:
            newest = _newest_revision(session, event) or 0
            if _revision(event) < newest:
                _supersede(event, newest, now)
                session.commit()
                continue
            event.status = FAILED
            log(
                logger,
                logging.ERROR,
                "Alarm: Kuechenbon endgueltig fehlgeschlagen",
                event_id=str(event.id),
                attempts=event.attempts,
                last_error=event.last_error,
            )
        before = order.handover_state if order is not None else None
        reason = (
            "Druckbruecke hat nicht zurueckgemeldet"
            if event.attempts
            else "Druckbruecke hat den Bon nicht abgeholt"
        )
        _to_red(session, event, reason)
        if order is not None and before != order.handover_state:
            turned += 1
        session.commit()
    # After the cards: nothing about a reservation's slip may hold them up.
    _settle_reservation_slips(session, now)
    return turned
