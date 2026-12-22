"""create_callback: create a callback task for the team (docs/04 §create_callback).

The callback is the way out of every dead end: the agent understood nothing,
the guest wants a human, it is about a complaint. The task ends up in the
database, the team sees it in the interface, n8n gets the event.
"""

import uuid
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from api.core.errors import InvalidInput, NotFound
from api.core.time import utcnow
from api.domain.customers.phone import normalize_phone
from api.events import enqueue
from api.events.types import CALLBACK_CREATED
from api.models import AuditLog, Call, Callback, Tenant
from api.schemas.callbacks import CallbackTask, CreateCallbackRequest

ACTOR_AGENT = "agent"
ACTION_CREATED = "callback.created"
SAY_CALL_UNKNOWN = "Bei mir gibt es gerade eine technische Störung. Ich verbinde Sie mit dem Restaurant."
SAY_NOTED = (
    "Ich habe Ihre Nummer notiert. Das Restaurant ruft Sie so bald wie möglich zurück."
)


def create_callback(
    session: Session, req: CreateCallbackRequest, now: datetime | None = None
) -> CallbackTask:
    now = now or utcnow()
    if session.get(Tenant, req.tenant_id) is None:
        raise NotFound("Mandant unbekannt")

    call = session.get(Call, req.call_id)
    if call is None or call.tenant_id != req.tenant_id:
        raise NotFound("Anruf unbekannt", say=SAY_CALL_UNKNOWN)

    summary = req.summary.strip()
    if not summary:
        raise InvalidInput("summary: darf nicht leer sein")
    phone = normalize_phone(req.phone)

    # One call, one open callback: if the agent triggers a second time after a
    # timeout, the team does not get a second slip. That is why the state carries
    # the idempotency and not a key (as in domain/confirm.py).
    _lock_call(session, req.tenant_id, req.call_id)
    open_task = _open_for_call(session, req)
    if open_task is not None:
        session.commit()
        return _task(open_task)

    callback = Callback(
        tenant_id=req.tenant_id,
        call_id=req.call_id,
        phone=phone,
        reason=req.reason,
        summary=summary,
        status="open",
        created_at=now,
    )
    session.add(callback)
    session.flush()

    session.add(
        AuditLog(
            tenant_id=req.tenant_id,
            actor=ACTOR_AGENT,
            action=ACTION_CREATED,
            entity="callback",
            entity_id=callback.id,
            payload={"call_id": str(req.call_id), "reason": req.reason},
        )
    )
    enqueue(
        session,
        tenant_id=req.tenant_id,
        event_type=CALLBACK_CREATED,
        # Complete, so n8n can report the callback without a second query.
        payload={
            "callback_id": str(callback.id),
            "call_id": str(req.call_id),
            "phone": phone,
            "reason": req.reason,
            "summary": summary,
        },
    )
    session.commit()
    return _task(callback)


def _lock_call(session: Session, tenant_id: uuid.UUID, call_id: uuid.UUID) -> None:
    """Check and create run one after the other per call.

    A lock on the *callback* row is not enough: for the first callback it does
    not exist yet, and two simultaneous calls both find nothing and both create
    one. The row of the call would be lockable (it exists), but the advisory lock
    says exactly what is meant — this call is being processed right now — without
    occupying a foreign row for it, and it is already established in the repo
    (domain/reservations/create.py).

    Contract of this lock, which every future write path on callbacks must
    honour:
    - whoever creates a callback holds this lock for the same call beforehand,
    - the database runs READ COMMITTED (api/db.py), otherwise the waiter does not
      see the foreign commit and creates a second one anyway.
    A partial unique index would be the harder bolt; it comes as soon as there is
    a second write path (see docs/01_STATUS.md, open points).
    """
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key)::bigint)"),
        {"key": f"callbacks:{tenant_id}:{call_id}"},
    )


def _open_for_call(session: Session, req: CreateCallbackRequest) -> Callback | None:
    """Open callback of the same call. The lock is already held, see _lock_call."""
    return session.execute(
        select(Callback)
        .where(
            Callback.call_id == req.call_id,
            Callback.tenant_id == req.tenant_id,
            Callback.status == "open",
            Callback.deleted_at.is_(None),
        )
        .order_by(Callback.created_at)
        .limit(1),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()


def _task(c: Callback) -> CallbackTask:
    return CallbackTask(
        callback_id=c.id,
        status=c.status,
        phone=c.phone,
        reason=c.reason,
        summary=c.summary,
        say=SAY_NOTED,
    )
