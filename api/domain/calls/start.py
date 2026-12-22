"""start_call: call log begins (docs/03 §calls, docs/04 §Endpunkte).

Without this row no tool call has a valid call_id (CLAUDE.md §8: "Every
transaction carries a `call_id`"). A platform retry must not create a second
call: the same external_session_id on a call that is still open returns the
existing call_id instead of writing a second row.
"""

import uuid
from datetime import date, datetime

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from api.core.errors import InvalidInput, NotFound
from api.core.time import utcnow
from api.domain.customers.phone import normalize_phone
from api.models import Call, Tenant
from api.schemas.calls import CallStarted, StartCallRequest

# docs/03 §Löschfristen: "calls ohne personenbezogene Felder | 24 Monate".
RETENTION_MONTHS = 24


def start_call(
    session: Session, req: StartCallRequest, now: datetime | None = None
) -> CallStarted:
    now = now or utcnow()
    if session.get(Tenant, req.tenant_id) is None:
        raise NotFound("Mandant unbekannt")

    external_session_id = req.external_session_id.strip()
    if not external_session_id:
        raise InvalidInput("external_session_id: darf nicht leer sein")

    # Check and create run one after the other per session, as in
    # domain/callbacks/create.py: without the lock two simultaneous platform
    # retries both find no open call and both create one, with two different
    # call_ids (Codex review PR #99, P1).
    _lock_session(session, req.tenant_id, external_session_id)

    existing = session.scalars(
        select(Call).where(
            Call.tenant_id == req.tenant_id,
            Call.external_session_id == external_session_id,
            Call.ended_at.is_(None),
        )
    ).first()
    if existing is not None:
        return CallStarted(call_id=existing.id)

    call = Call(
        tenant_id=req.tenant_id,
        external_session_id=external_session_id,
        caller_id=_caller_id(req.caller_id),
        started_at=now,
        delete_after=_delete_after(now),
    )
    session.add(call)
    session.commit()
    return CallStarted(call_id=call.id)


def _lock_session(
    session: Session, tenant_id: uuid.UUID, external_session_id: str
) -> None:
    """Advisory lock instead of a row lock: the call row in question does not
    exist yet at the first start (same pattern as domain/callbacks/create.py
    `_lock_call`). Holds until the end of the transaction."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key)::bigint)"),
        {"key": f"calls:start:{tenant_id}:{external_session_id}"},
    )


def _caller_id(raw: str | None) -> str | None:
    """A suppressed number stays NULL. If the platform identifier is not a valid
    number, it is taken over unchanged instead of rejecting the call — a call
    must never be lost (CLAUDE.md §2 rule 5) just because the log would be incomplete."""
    if raw is None:
        return None
    try:
        return normalize_phone(raw)
    except InvalidInput:
        return raw


def _delete_after(started_at: datetime) -> date:
    """24 months from the start of the call. The day is clamped to the target
    month, e.g. 31 January plus 24 months gives 31 January (no leap problem), 31
    December plus 26 months would be clamped to 28/29 February."""
    day = started_at.date()
    month_index = day.month - 1 + RETENTION_MONTHS
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(day.day, _days_in_month(year, month)))


def _days_in_month(year: int, month: int) -> int:
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return (next_month - date(year, month, 1)).days
