"""transfer_to_team: extension, availability, loop protection (docs/04 §transfer_to_team).

On a complaint, a request for a human or a cancellation the agent hands over
immediately (docs/05 §4). The target is always the extension from
service_config, never a main number — that does not occur in the code at all.
The handover runs at most once per call: only the state on
calls.transfer_reason makes it true, a second call (model loop, platform
retry) merely reads the reason already set, without writing to audit_log a
second time. If nobody is reachable, no handover takes place: the agent
creates a callback instead (create_callback), and this call must occupy
neither the state nor the audit, otherwise a call counts as "transferred"
although the team never got it (Codex review PR #98, P2).
"""

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.core.errors import NotFound
from api.core.time import utcnow
from api.domain.status.hours import all_services, load_hours, open_window_at
from api.models import AuditLog, Call, ServiceConfig, Tenant
from api.schemas.transfer import TransferResult, TransferToTeamRequest

ACTOR_AGENT = "agent"
ACTION_TRANSFERRED = "call.transferred"
SAY_CALL_UNKNOWN = "Bei mir gibt es gerade eine technische Störung. Ich verbinde Sie mit dem Restaurant."


def transfer_to_team(
    session: Session, req: TransferToTeamRequest, now: datetime | None = None
) -> TransferResult:
    now = now or utcnow()
    tenant = session.get(Tenant, req.tenant_id)
    config = session.get(ServiceConfig, req.tenant_id)
    if tenant is None or config is None:
        raise NotFound("Mandant unbekannt oder ohne service_config")

    # Row lock until the end of the transaction, as in domain/confirm.py: two
    # simultaneous calls of the same call may set the state only once.
    call = session.execute(
        select(Call).where(Call.id == req.call_id).with_for_update(),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()
    if call is None or call.tenant_id != req.tenant_id:
        raise NotFound("Anruf unbekannt", say=SAY_CALL_UNKNOWN)

    available = _team_reachable(session, req.tenant_id, tenant.timezone, now)

    # Only an actual handover occupies the state and the audit. If nobody is
    # reachable, this call has no consequences: the agent creates a callback
    # instead, and a later real handover in the same call must still be possible.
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
    session.commit()
    return TransferResult(transfer_to=config.team_phone, available=available)


def _team_reachable(
    session: Session, tenant_id: uuid.UUID, timezone: str, now: datetime
) -> bool:
    """Assumed reachable as long as any service is currently open.

    A real line ping to the extension is only possible with the telephony adapter
    (T-1.11, after D1). Until then the opening hours are the only fact in the DB
    that says anything about presence. Assumption of 17.09.2026, see
    docs/01_STATUS.md — to be replaced as soon as the adapter delivers a real answer.
    """
    zone = ZoneInfo(timezone)
    data = load_hours(session, tenant_id, now.astimezone(zone).date())
    return any(
        open_window_at(data, now, service, zone) is not None
        for service in all_services()
    )
