"""confirm: the only transition from draft to confirmed (docs/04 §confirm).

Generic across both kinds of record; the order lives in
`domain/ordering/confirm.py` (pickup code, handover per mode).
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.core.errors import Conflict, NotFound
from api.domain.ordering.confirm import confirm_order
from api.events import enqueue
from api.events.types import RESERVATION_CONFIRMED
from api.models import AuditLog, Call, Reservation, Tenant
from api.schemas.confirm import Confirmation, ConfirmRequest

ACTOR_AGENT = "agent"
SAY_STOERUNG = "Bei mir gibt es gerade eine technische Störung. Ich verbinde Sie mit dem Restaurant."
SAY_CANCELLED = (
    "Diese Reservierung wurde bereits storniert. Ich verbinde Sie mit dem Restaurant."
)

# The record is confirmed after the first confirm; every further call reads
# the same state. That is why the state machine carries the idempotency, not the
# idempotency_key: it only goes into the log (docs/04 §Gemeinsame Regeln).
CONFIRMED = Confirmation(status="confirmed", handover="queued", pickup_code=None)


def confirm(session: Session, req: ConfirmRequest) -> Confirmation:
    tenant = session.get(Tenant, req.tenant_id)
    if tenant is None:
        raise NotFound("Mandant unbekannt")

    call = session.get(Call, req.call_id)
    if call is None or call.tenant_id != req.tenant_id:
        raise NotFound("Anruf unbekannt", say=SAY_STOERUNG)

    if req.entity == "reservation":
        return _confirm_reservation(session, req)
    return confirm_order(session, req)


def _confirm_reservation(session: Session, req: ConfirmRequest) -> Confirmation:
    # Row lock until the end of the transaction: two simultaneous calls on the
    # same draft must not write to the outbox twice.
    reservation = session.execute(
        select(Reservation).where(Reservation.id == req.entity_id).with_for_update(),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()

    # The call must be the same as for the draft: the "yes" belongs to the guest who
    # is on the line right now (CLAUDE.md §2 rule 3). Otherwise one call confirms
    # another guest's table, and audit row and outbox payload name two different
    # calls.
    if (
        reservation is None
        or reservation.tenant_id != req.tenant_id
        or reservation.call_id != req.call_id
        or reservation.deleted_at is not None
    ):
        raise NotFound("Reservierung unbekannt", say=SAY_STOERUNG)

    if reservation.status == "cancelled":
        raise Conflict("Reservierung ist storniert", say=SAY_CANCELLED)

    if reservation.status == "confirmed":
        # Nothing to write; commit only releases the lock.
        session.commit()
        return CONFIRMED

    reservation.status = "confirmed"
    session.add(
        AuditLog(
            tenant_id=req.tenant_id,
            actor=ACTOR_AGENT,
            action="reservation.confirmed",
            entity="reservation",
            entity_id=reservation.id,
            payload={
                "call_id": str(req.call_id),
                "idempotency_key": req.idempotency_key,
            },
        )
    )
    enqueue(
        session,
        tenant_id=req.tenant_id,
        event_type=RESERVATION_CONFIRMED,
        # Complete, so the delivery in the cold path gets by without a second query.
        payload={
            "reservation_id": str(reservation.id),
            "call_id": str(reservation.call_id),
            "guest_name": reservation.guest_name,
            "phone": reservation.phone,
            "party_size": reservation.party_size,
            "reserved_for": reservation.reserved_for.isoformat(),
            "note": reservation.note,
        },
    )
    session.commit()
    return CONFIRMED
