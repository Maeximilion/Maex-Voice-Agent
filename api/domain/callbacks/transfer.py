"""transfer_to_team: Durchwahl, Erreichbarkeit, Schleifenschutz (docs/04 §transfer_to_team).

Bei Beschwerde, Mensch-Wunsch oder Storno gibt der Agent sofort ab (docs/05 §4).
Ziel ist immer die Durchwahl aus service_config, nie eine Hauptnummer — die kommt
im Code gar nicht vor. Der Übergang läuft je Anruf höchstens einmal: erst der
Zustand auf calls.transfer_reason macht ihn wahr, ein zweiter Aufruf (Modell-Loop,
Plattform-Retry) liest nur den bereits gesetzten Grund, ohne ein zweites Mal ins
audit_log zu schreiben. Ist niemand erreichbar, findet kein Übergang statt: der
Agent legt stattdessen einen Rückruf an (create_callback), und dieser Aufruf darf
weder den Zustand noch das Audit belegen, sonst zählt ein Anruf als "transferred",
obwohl das Team ihn nie bekommen hat (Codex-Review PR #98, P2).
"""

import uuid
from datetime import datetime, timedelta
from typing import cast, get_args
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from api.core.errors import SAY_ON_FAILURE, NotFound
from api.core.logging import error_text, get_logger
from api.core.time import utcnow
from api.domain.callbacks.create import (
    SUMMARY_MAX,
    _lock_call,
    booked,
    create_callback,
)
from api.domain.callbacks.create import (
    SUMMARY_NOTE_TO_CLEAR as SUMMARY_NOTE_TO_CLEAR,
)
from api.domain.customers.contact import note_contact
from api.domain.customers.phone import number_or_none
from api.domain.menu.wishes import speaks_of_health
from api.domain.status.hours import load_hours, open_window_at
from api.domain.status.staff_changes import team_phone_at
from api.models import (
    AuditLog,
    Call,
    Callback,
    Order,
    OrderItem,
    Reservation,
    ServiceConfig,
    Tenant,
)
from api.models.tenants import SERVICES
from api.schemas.callbacks import CallbackReason, CallbackTask, CreateCallbackRequest
from api.schemas.transfer import TransferResult, TransferToTeamRequest

logger = get_logger("api.domain.callbacks.transfer")

ACTOR_AGENT = "agent"
# Postgres: a statement cancelled, here by the statement timeout.
QUERY_CANCELED = "57014"
ACTOR_TELEPHONY = "telephony"
ACTION_TRANSFERRED = "call.transferred"
# A call the line reports is at most this old: the dialplan's backstop of an
# hour on our leg, then up to two team legs of 30 s. The line's ids repeat
# after a restart of the telephone system; an older row of the same id is
# another call.
MISSED_WINDOW = timedelta(hours=2)
# For the team, like the summaries of `agent/loop.py`: what happened, and the
# guest's concern as far as the transfer named it (the reason is the card's
# label).
SUMMARY_MISSED = "Ans Team weitergeleitet, dort hat niemand abgenommen."
# Mode shadow with the recording question, or our own leg held for the model
# (#1182): the caller hung up before the line handed the call on, and the team
# never rang (#252 no. 9).
SUMMARY_HUNG_UP = "Aufgelegt, bevor das Team klingelte."
# The dialplan's `h` (#888 round 3): the caller hung up after the line handed
# the call on and before a team leg answered, once the team rang
# `voice_left_min_ring_seconds` (5 s, #1062).
SUMMARY_LEFT = "Ans Team weitergeleitet, der Gast hat aufgelegt, bevor jemand abnahm."
SUMMARY_BY_REASON = {
    "cancellation": "Kunde wollte etwas stornieren.",
    None: "Anliegen nicht bekannt.",
}
_CALLBACK_REASONS = frozenset(get_args(CallbackReason))


def transfer_to_team(
    session: Session, req: TransferToTeamRequest, now: datetime | None = None
) -> TransferResult:
    now = now or utcnow()
    tenant = session.get(Tenant, req.tenant_id)
    # Fresh: the team number may have changed since this session read it.
    config = session.get(ServiceConfig, req.tenant_id, populate_existing=True)
    if tenant is None or config is None:
        raise NotFound("Mandant unbekannt oder ohne service_config")

    # Zeilensperre bis Transaktionsende, wie in domain/confirm.py: zwei
    # gleichzeitige Aufrufe desselben Anrufs duerfen den Zustand nur einmal setzen.
    call = session.execute(
        select(Call).where(Call.id == req.call_id).with_for_update(key_share=True),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()
    if call is None or call.tenant_id != req.tenant_id:
        raise NotFound("Anruf unbekannt", say=SAY_ON_FAILURE)

    available = _team_reachable(session, req.tenant_id, tenant.timezone, now)

    # Nur ein tatsächlicher Übergang belegt den Zustand und das Audit. Ist niemand
    # erreichbar, ist dieser Aufruf folgenlos: der Agent legt stattdessen einen
    # Rückruf an, und ein späterer echter Übergang im selben Anruf muss noch möglich sein.
    if available and call.transfer_reason is None:
        call.transfer_reason = req.reason
        session.add(
            AuditLog(
                tenant_id=req.tenant_id,
                actor=ACTOR_AGENT,
                action=ACTION_TRANSFERRED,
                entity="call",
                entity_id=call.id,
                payload={"reason": req.reason},
            )
        )
        if req.reason == "complaint" and (number := number_or_none(call.caller_id)):
            note_contact(session, req.tenant_id, call.id, number, now)
    session.commit()
    return TransferResult(transfer_to=team_phone_at(config, now), available=available)


def team_missed(
    session: Session,
    tenant_id: uuid.UUID,
    external_session_id: str,
    *,
    phone: str | None = None,
    summary: str | None = None,
    now: datetime | None = None,
    rang: bool = True,
    kitchen_note: bool = False,
    left: bool = False,
) -> CallbackTask | None:
    """Nobody answered the team leg of a call: a callback card, the team's only
    notice of the call then (docs/20 §5, T-10.8). None when there is none to
    write: the call is unknown, or there is no number to call back. `rang`
    False: there was no team leg, the caller hung up before the line handed
    the call on (mode `shadow` with the recording question, #252 no. 9).
    `left`: the caller hung up after the line handed the call on and before a
    team leg answered, once the team rang long enough (the dialplan's `h`, #888
    round 3, #1062); the card says so instead of that nobody answered.
    `kitchen_note`: the guest spoke of an allergy in the call; the card leads
    its text with the marker the core's cards carry, once (#956).

    `external_session_id` is the id the line gave the call; our leg and its log
    may be closed already. `phone` is a number the guest named in the call,
    which only the line's process still knows; else the caller id, else the
    number of an open card of the call. `summary` is the card the core wrote
    for the handover, which only that process knows too (its reason, an
    allergen question beyond the database, L17); else the card says the
    reason: the outage path writes no card of its own. Either way
    `create_callback` adds the bookings of the call that stand, from the
    database: the team must not book a table twice (#743, #764). The call's
    outcome becomes "callback",
    also when its log is still being written (`end_call` keeps it); an "error"
    stays, logged before or after. A team leg that rang with no number left
    for a card makes the outcome "abandoned": the call reached nobody (#655);
    so does a card writer that holds the call's key past the statement
    timeout, until its card lands (#1287)."""
    now = now or utcnow()
    call_id = session.scalar(
        select(Call.id)
        .where(
            Call.tenant_id == tenant_id,
            Call.external_session_id == external_session_id,
            Call.started_at >= now - MISSED_WINDOW,
        )
        .order_by(Call.started_at.desc())
        .limit(1)
    )
    # The call's card may be in writing: the core wrote it under a number only
    # the gone process knew, or the line wrote it with the caller id. Its
    # writer holds this key until it commits: wait for it, or the call counts
    # as lost beside its card (#1273). The key before the call's row, which
    # the writer updates under the key (`_lock_call`, #1287).
    written = call_id is not None and _waited_for_the_card(session, tenant_id, call_id)
    call = (
        None
        if call_id is None
        else session.execute(
            select(Call).where(Call.id == call_id).with_for_update(key_share=True),
            execution_options={"populate_existing": True},
        ).scalar_one()
    )
    # Without a number named, an open card of the call still counts
    # (`create_callback` returns it, one open card per call). A wait that ran
    # out writes no card: it would wait again. The writer's card, once it
    # lands, lifts the call (`create_callback`).
    number = (
        None
        if call is None or not written
        else number_or_none(phone)
        or number_or_none(call.caller_id)
        or _open_card_phone(session, call)
    )
    if call is None or number is None:
        if call is not None and rang and call.outcome != "error":
            # The team was rung, nobody took the call and nobody can call
            # back: lost. Left as "transferred" it would count as handed over.
            call.outcome = "abandoned"
        session.commit()
        return None

    reason = call.transfer_reason
    # Whatever the log of our leg derived, before this or after it (`end_call`
    # keeps it): the card is what became of the call. An error stays, the
    # outage is counted by it.
    if call.outcome != "error":
        call.outcome = "callback"
    return create_callback(
        session,
        CreateCallbackRequest(
            call_id=call.id,
            tenant_id=tenant_id,
            phone=number,
            reason=_card_reason(reason),
            summary=" ".join(
                part
                for part in (
                    _what_happened(rang=rang, left=left),
                    _marked(
                        summary or _without_the_cores_card(session, call),
                        kitchen_note=kitchen_note or _health_noted(session, call),
                    ),
                )
                if part
            )[:SUMMARY_MAX],
        ),
        now=now,
        actor=ACTOR_TELEPHONY,
    )


def _waited_for_the_card(
    session: Session, tenant_id: uuid.UUID, call_id: uuid.UUID
) -> bool:
    """Take the call's card key; False when the wait ran out (statement
    timeout). A savepoint: that must not leave the call "transferred". Any
    other failure (a deadlock, a lost connection) is raised."""
    try:
        with session.begin_nested():
            _lock_call(session, tenant_id, call_id)
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) != QUERY_CANCELED:
            raise
        logger.warning(
            "team_missed: the card of the call is still being written",
            extra={"extra": {"error": error_text(exc)}},
        )
        return False
    return True


def _what_happened(*, rang: bool, left: bool) -> str:
    if not rang:
        return SUMMARY_HUNG_UP
    return SUMMARY_LEFT if left else SUMMARY_MISSED


def _marked(card: str | None, *, kitchen_note: bool) -> str | None:
    """`card` led by the kitchen marker, unless it leads with it already: the
    core's card does once the guest spoke of an allergy (#940). Only in front:
    the cuts behind it (`SUMMARY_MAX`, the bookings) keep the start, and a
    marker inside an order line at the end of a long card may be cut."""
    marker = f"{SUMMARY_NOTE_TO_CLEAR}."
    if not kitchen_note or (card and card.startswith(marker)):
        return card
    return f"{marker} {card or ''}".strip()


def _health_noted(session: Session, call: Call) -> bool:
    """Does a row of the call carry a note about the guest's health, read as
    the core reads one (`wishes.speaks_of_health`)? The safety net makes the
    core write such a note on every draft of a guest who spoke of it, so the
    marker holds also where the line's memory has none: `voice` restarted in
    the call, or the report reached a process that never saw it (#969). Any
    row of the call, a draft, a cancelled or a deleted one too: there is a note to clear
    with the guest either way. Only the core writes the notes of a call's
    rows; the team's corrections keep or drop one and type none
    (`ordering/correction.py`), and a table the team enters belongs to no call
    (D30). The note itself never reaches the card (L13). Best effort: a read
    that fails costs the marker, never the card (rule 5).
    shortcut: an allergy said before any draft leaves no row, so no marker;
    a per-call flag on `calls` would cover it, at the price of a migration."""
    try:
        with session.begin_nested():
            notes = _call_notes(session, call)
    except SQLAlchemyError as exc:
        logger.error(
            "the health notes of a call could not be read for its card",
            extra={"extra": {"call_id": str(call.id), "error": type(exc).__name__}},
        )
        return False
    return any(note and speaks_of_health(note) for note in notes)


def _call_notes(session: Session, call: Call) -> list[str | None]:
    """The notes of the call's orders, their lines and its tables."""
    lines = session.execute(
        select(Order.note, OrderItem.note)
        .outerjoin(OrderItem, OrderItem.order_id == Order.id)
        .where(Order.tenant_id == call.tenant_id, Order.call_id == call.id)
    )
    tables = session.scalars(
        select(Reservation.note).where(
            Reservation.tenant_id == call.tenant_id, Reservation.call_id == call.id
        )
    )
    return [note for row in lines for note in row] + list(tables)


def _without_the_cores_card(session: Session, call: Call) -> str | None:
    """The card's text when the core wrote none: the sentence of the reason
    where there is one. `create_callback` adds what of the call stands
    booked; a booking says more than "Anliegen nicht bekannt" and takes its
    place."""
    if call.transfer_reason is None and booked(session, call.tenant_id, call.id):
        return None
    return SUMMARY_BY_REASON.get(call.transfer_reason)


def _card_reason(reason: str | None) -> CallbackReason:
    """The transfer's reason where it is one for a callback too. A cancellation
    is not (docs/03), as in `agent/loop.py`; none at all is a transfer the core
    gave no reason for (paused, shadow, the outage path)."""
    if reason in _CALLBACK_REASONS:
        return cast(CallbackReason, reason)
    if reason == "outage":  # its card as before #769, the text names the fault
        return "not_understood"
    return "human_requested" if reason == "cancellation" else "out_of_scope"


def _open_card_phone(session: Session, call: Call) -> str | None:
    return session.scalars(
        select(Callback.phone)
        .where(
            Callback.call_id == call.id,
            Callback.status == "open",
            Callback.deleted_at.is_(None),
        )
        .limit(1)
    ).first()


def _team_reachable(
    session: Session, tenant_id: uuid.UUID, timezone: str, now: datetime
) -> bool:
    """Angenommen erreichbar, solange irgendein Service gerade offen hat.

    Ein echter Leitungs-Ping auf die Durchwahl ist erst mit dem Telefonie-Adapter
    (T-1.11, nach D1) möglich. Bis dahin ist die Öffnungszeit der einzige Fakt in
    der DB, der etwas über Anwesenheit aussagt. Assumption vom 17.09.2026, siehe
    docs/01_STATUS.md — zu ersetzen, sobald der Adapter eine echte Antwort liefert.

    On the phone line the dial result now has the last word inside the opening
    hours: the team is rung, and a leg nobody answers becomes a callback card
    (`team_missed`, T-10.8). Outside them the agent's handover rings nobody
    and the agent writes the card itself (Maxi, 20.10.2026); the outage
    paths of the line ring the team at any hour. The text phone and the evals have no
    line and keep this guess alone.
    """
    zone = ZoneInfo(timezone)
    data = load_hours(session, tenant_id, now.astimezone(zone).date())
    return any(
        open_window_at(data, now, service, zone) is not None for service in SERVICES
    )
