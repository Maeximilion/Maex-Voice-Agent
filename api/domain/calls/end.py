"""end_call: call log closes (docs/03 §calls, docs/04 §Endpunkte).

State idempotency as in domain/confirm.py: a second /end for the same call
(platform retry) only reads the outcome already written instead of
overwriting it — otherwise a late-arriving "error" could displace a correct
"completed".
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.core.errors import NotFound
from api.core.time import utcnow
from api.models import Call
from api.schemas.calls import CallEnded, EndCallRequest


def end_call(
    session: Session, req: EndCallRequest, now: datetime | None = None
) -> CallEnded:
    now = now or utcnow()
    # Row lock until the end of the transaction, as in domain/confirm.py: two
    # simultaneous /end calls (platform retry) may write the outcome only once.
    call = session.execute(
        select(Call).where(Call.id == req.call_id).with_for_update(),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()
    if call is None or call.tenant_id != req.tenant_id:
        raise NotFound("Anruf unbekannt")

    if call.ended_at is not None:
        session.commit()
        return CallEnded(
            call_id=call.id,
            duration_seconds=call.duration_seconds or 0,
            outcome=call.outcome,
        )

    call.ended_at = now
    call.duration_seconds = max(0, round((now - call.started_at).total_seconds()))
    call.outcome = req.outcome
    call.intent = req.intent
    call.cost_cents = req.cost_cents
    call.model = req.model
    session.commit()
    return CallEnded(
        call_id=call.id, duration_seconds=call.duration_seconds, outcome=call.outcome
    )
