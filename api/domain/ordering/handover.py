"""Kitchen ticket via the print bridge: claim, acknowledgement, watchdog (T-4.6, docs/04 §Kuechenbon).

The server is in the data centre, the ticket printer in the restaurant. The
server cannot reach the printer, but the print bridge in the restaurant can
reach the server: it fetches due tickets (`claim_tickets`), prints and reports
back (`ack_ticket`). No hole in the restaurant's firewall, and if the bridge
fails, the tickets wait in the outbox instead of getting lost.

Rules:
- Claiming counts as an attempt and leases the ticket for `LEASE_SECONDS`. If
  no acknowledgement comes, it is due again afterwards. The bridge recognizes
  a ticket that was already printed and does not print it twice.
- A ticket for which a higher revision already exists is no longer delivered:
  the kitchen should never cook an outdated state (docs/04 §confirm, contract
  b). It counts as done, `last_error` says why.
- `handover_state` follows only the ticket with the newest revision (contract c).
- The card turns red as soon as the kitchen does not have the ticket: on the
  first print error or when a due ticket was not claimed for
  `PICKUP_TIMEOUT_SECONDS` (bridge off, network gone). The team sees it at
  once, not only after the last backoff. The ticket stays due: if the bridge
  comes back, it prints it, and the card becomes normal again (CLAUDE.md §2
  rule 5).
- On the switch to red: alarm in the log and `order.handover_failed` for n8n.
"""

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, cast, or_, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session

from api.core.errors import NotFound
from api.core.logging import get_logger, log
from api.events import enqueue
from api.events.outbox import MAX_ATTEMPTS, mark_attempt_failed, mark_sent
from api.events.types import KITCHEN, ORDER_HANDOVER_FAILED
from api.models import AuditLog, Order, OutboxEvent, Tenant

logger = get_logger("api.domain.ordering.handover")

# This is how long the bridge may take for print and acknowledgement.
LEASE_SECONDS = 60
# This is how long a due ticket may lie unclaimed before the card turns red.
PICKUP_TIMEOUT_SECONDS = 60
CLAIM_LIMIT_MAX = 10

PENDING = "pending"
SENT = "sent"
FAILED = "failed"

ACTOR = "system"
ACTION_HANDOVER_SENT = "order.handover_sent"
ACTION_HANDOVER_FAILED = "order.handover_failed"


def _revision(event: OutboxEvent) -> int:
    return int(event.payload.get("revision") or 0)


def _order_id(event: OutboxEvent) -> uuid.UUID:
    return uuid.UUID(event.payload["order_id"])


def _newest_revision(session: Session, event: OutboxEvent) -> int:
    """Highest revision among all tickets of this order."""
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


def _is_current(session: Session, event: OutboxEvent) -> bool:
    return _revision(event) >= (_newest_revision(session, event) or 0)


def _order(session: Session, event: OutboxEvent) -> Order | None:
    return session.scalar(
        select(Order)
        .where(Order.id == _order_id(event), Order.tenant_id == event.tenant_id)
        .with_for_update()
        # After waiting for the lock, the state of the database, not the old one.
        .execution_options(populate_existing=True)
    )


def _to_red(session: Session, event: OutboxEvent, reason: str) -> None:
    """Card red if this ticket is the current one and the kitchen does not have it yet.

    Lock the order first, then check the revision: a correction that is just
    committing holds the same lock. Read beforehand, a ticket would count as
    current that the correction has just superseded (Codex PR #143).
    """
    order = _order(session, event)
    if order is None or not _is_current(session, event):
        return
    # Only from `pending`: `sent` was already achieved by another ticket of the
    # same revision ("Nochmal senden"), `failed` is already reported.
    if order.handover_state != PENDING:
        return
    order.handover_state = FAILED
    _audit(session, event, order, ACTION_HANDOVER_FAILED, reason)
    # Alarm: the kitchen lacks the ticket, a human has to step in (docs/02 §Ausfall).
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
    # Order as in `_to_red`: lock before the revision check.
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
    """Every change of the card is in audit_log (docs/02 §7), without personal data."""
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
    """Superseded ticket: done, without print and without alarm."""
    mark_sent(event, now, count_attempt=False)
    event.last_error = f"nicht gedruckt: ueberholt von Revision {newest}"


def _local_times(session: Session, tenant_id: uuid.UUID, now: datetime) -> tuple:
    """Time zone of the tenant: the ticket shows Europe/Berlin, wherever the bridge runs."""
    tz = ZoneInfo(session.scalar(select(Tenant.timezone).where(Tenant.id == tenant_id)))
    return tz, now.astimezone(tz).strftime("%H:%M")


def claim_tickets(
    session: Session, tenant_id: uuid.UUID, now: datetime, limit: int = 5
) -> list[dict[str, Any]]:
    """Due tickets for the print bridge, oldest first. Commits.

    SKIP LOCKED: two bridges, or a ticket the tablet is rewriting right now, do
    not block each other, and no ticket goes out twice at the same time.
    """
    limit = max(1, min(limit, CLAIM_LIMIT_MAX))
    rows = session.scalars(
        select(OutboxEvent)
        .where(
            OutboxEvent.tenant_id == tenant_id,
            OutboxEvent.event_type.in_(KITCHEN),
            OutboxEvent.status == PENDING,
            OutboxEvent.next_attempt_at <= now,
            # The watchdog clears away a ticket that has no attempts left.
            OutboxEvent.attempts < MAX_ATTEMPTS,
        )
        .order_by(OutboxEvent.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    tickets = []
    tz, print_time = _local_times(session, tenant_id, now) if rows else (None, None)
    for event in rows:
        newest = _newest_revision(session, event) or 0
        if _revision(event) < newest:
            _supersede(event, newest, now)
            continue
        event.attempts += 1
        event.next_attempt_at = now + timedelta(seconds=LEASE_SECONDS)
        ready_at = event.payload.get("ready_at")
        tickets.append(
            {
                "id": str(event.id),
                "attempt": event.attempts,
                "ticket": event.payload,
                # Times already in the tenant's local time: the bridge knows
                # no time zone (CLAUDE.md §8, display in Europe/Berlin).
                "ready_time": datetime.fromisoformat(ready_at)
                .astimezone(tz)
                .strftime("%H:%M")
                if ready_at
                else None,
                "print_time": print_time,
            }
        )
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
    """Acknowledgement from the bridge. Returns the state of the ticket. Commits.

    A repeated acknowledgement (network gone after the print) changes nothing any more.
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
        if final:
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
    """Watchdog, runs in the dispatcher process. Returns how many cards turned red.

    If the bridge fails, nobody asks for tickets, and without the watchdog the
    card would stay green while the kitchen knows nothing.

    Lock order as on the tablet: first the order, then the ticket. Otherwise
    "Nochmal senden" skips the ticket locked by the watchdog, creates a second
    one, and the watchdog turns the card red again right afterwards.
    """
    cutoff = now - timedelta(seconds=PICKUP_TIMEOUT_SECONDS)
    stale = select(OutboxEvent.id).where(
        OutboxEvent.event_type.in_(KITCHEN),
        OutboxEvent.status == PENDING,
        OutboxEvent.next_attempt_at <= cutoff,
    )
    # Only what gives something to do: a card that is not red yet, or a ticket
    # with no attempts left. A red card is not locked anew every 5 s.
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
        # Re-read after locking the order: the tablet may have made the ticket
        # due again in the meantime, or the bridge may have reported it.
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
    return turned
