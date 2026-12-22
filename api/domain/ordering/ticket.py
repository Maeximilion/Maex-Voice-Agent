"""Put a ticket for the kitchen into the outbox without an old state overtaking a new one.

Three paths send an order to the kitchen: `confirm` in primary operation,
"Passt" on the tablet (approval, T-4.7) and a correction after the kitchen
already has the ticket. The dispatcher delivers by `next_attempt_at`, not by
order: if the first ticket hangs in backoff and the correction is due at once,
the old state would arrive after the new one and the kitchen cooks the wrong
dish (design review T-4.7).

Therefore:
- A ticket nobody has tried to send yet (`pending`, `attempts = 0`) is
  overwritten instead of supplemented. The same event id means one ticket, and
  it carries the newest state.
- Otherwise a new event is created. Every ticket carries `revision` (number of
  corrections); the kitchen discards a revision that is smaller than one
  already printed (contract for T-4.6, docs/04 §confirm). Touching a ticket
  with attempts would be wrong: n8n may already have it and deduplicates via
  the id.
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.domain.ordering.confirm import order_event_payload
from api.domain.ordering.labels import ACTION_CORRECTED
from api.events import enqueue
from api.events.types import ORDER_CONFIRMED
from api.models import AuditLog, Order, OutboxEvent


def revision(session: Session, order: Order) -> int:
    """How often the team has corrected the items."""
    return session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.tenant_id == order.tenant_id,
            AuditLog.entity == "order",
            AuditLog.entity_id == order.id,
            AuditLog.action == ACTION_CORRECTED,
        )
    )


def send_ticket(
    session: Session, order: Order, correction_reason: str | None = None
) -> OutboxEvent:
    """Current state of the order to the kitchen. Does not commit.

    `correction_reason` only if the kitchen already had a ticket: then it prints
    "KORREKTUR". An order the team corrects before approval is a first ticket
    for the kitchen.
    """
    # SKIP LOCKED: a row the dispatcher is sending right now is on its way and
    # must not be rewritten any more - then a new event it is.
    unsent = session.scalars(
        select(OutboxEvent)
        .where(
            OutboxEvent.tenant_id == order.tenant_id,
            OutboxEvent.event_type == ORDER_CONFIRMED,
            OutboxEvent.status == "pending",
            OutboxEvent.attempts == 0,
            OutboxEvent.payload["order_id"].astext == str(order.id),
        )
        .order_by(OutboxEvent.created_at)
        .with_for_update(skip_locked=True)
    ).all()
    current = revision(session, order)
    if unsent:
        event = unsent[-1]
        # The kitchen has never seen this ticket: if it was a first ticket, it
        # stays one, even if a correction happened in the meantime.
        reason = correction_reason if event.payload.get("correction_reason") else None
        event.payload = order_event_payload(session, order, current, reason)
        event.next_attempt_at = func.now()
        return event
    return enqueue(
        session,
        tenant_id=order.tenant_id,
        event_type=ORDER_CONFIRMED,
        payload=order_event_payload(session, order, current, correction_reason),
    )
