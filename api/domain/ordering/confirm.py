"""confirm for orders: draft -> confirmed, pickup code, handover per mode (docs/04 §confirm).

As with reservations the state carries the idempotency, not the key: a second
call reads `confirmed` and answers the same, without a second event.

Where the order goes afterwards depends on the mode (docs/02 §Modus): only in
primary operation does it go to the kitchen immediately (`order.confirmed`
into the outbox, `handover_state` pending). In every other mode it needs the
approval on the tablet (T-4.7); until then no event is created, and the
answer says `awaiting_approval`. The decision hangs on the row, not on the
mode of now: a later mode change does not alter the answer to a replay.
"""

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from api.core.errors import Conflict, NotFound
from api.core.time import business_day, business_day_bounds_utc
from api.domain.ordering.draft import draft_labels
from api.events import enqueue
from api.events.types import ORDER_CONFIRMED
from api.models import AuditLog, Order, OrderItem, ServiceConfig, Tenant
from api.schemas.confirm import Confirmation, ConfirmRequest

ACTOR_AGENT = "agent"
ACTION_CONFIRMED = "order.confirmed"
# Only here does an AI order go to the kitchen without approval (docs/02).
DIRECT_MODE = "primary"
# Letter before the number: not to be confused with a card number at the counter
# ("A17" is the pickup code, "Nummer 17" a dish). Format as in the mockup.
PICKUP_PREFIX = "A"

SAY_STOERUNG = "Bei mir gibt es gerade eine technische Störung. Ich verbinde Sie mit dem Restaurant."
SAY_CANCELLED = (
    "Diese Bestellung wurde bereits storniert. Ich verbinde Sie mit dem Restaurant."
)
ALREADY_CONFIRMED = ("confirmed", "approved", "handed_over")


def confirm_order(session: Session, req: ConfirmRequest) -> Confirmation:
    # Row lock until the end of the transaction: two simultaneous calls on the
    # same order assign no second code and no second event.
    order = session.execute(
        select(Order).where(Order.id == req.entity_id).with_for_update(),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()

    # The same call as for the draft: the yes belongs to the guest on the line
    # (CLAUDE.md §2 rule 3).
    if (
        order is None
        or order.tenant_id != req.tenant_id
        or order.call_id != req.call_id
        or order.deleted_at is not None
    ):
        raise NotFound("Bestellung unbekannt", say=SAY_STOERUNG)

    if order.status == "cancelled":
        raise Conflict("Bestellung ist storniert", say=SAY_CANCELLED)

    if order.status in ALREADY_CONFIRMED:
        # Nothing to write; commit only releases the lock.
        session.commit()
        return _answer(order)

    # Shared lock on the configuration: a running emergency stop (pause_ai
    # locks the row FOR UPDATE) is waited for, afterwards its mode applies.
    # A plain read would still see primary and send to the kitchen although
    # the AI is being paused at the same moment (Codex PR #125, P1).
    # FOR SHARE instead of FOR UPDATE: simultaneous confirmations do not wait
    # for each other, only for changes to the mode.
    config = session.execute(
        select(ServiceConfig)
        .where(ServiceConfig.tenant_id == req.tenant_id)
        .with_for_update(read=True),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()
    tenant = session.get(Tenant, req.tenant_id)
    if config is None or tenant is None:
        raise NotFound("Mandant ohne service_config", say=SAY_STOERUNG)

    direct = config.call_mode == DIRECT_MODE
    order.status = "confirmed"
    order.pickup_code = _next_pickup_code(session, order, tenant.timezone)
    order.handover_state = "pending" if direct else None

    session.add(
        AuditLog(
            tenant_id=req.tenant_id,
            actor=ACTOR_AGENT,
            action=ACTION_CONFIRMED,
            entity="order",
            entity_id=order.id,
            payload={
                "call_id": str(req.call_id),
                "idempotency_key": req.idempotency_key,
                "pickup_code": order.pickup_code,
                "call_mode": config.call_mode,
            },
        )
    )
    if direct:
        enqueue(
            session,
            tenant_id=req.tenant_id,
            event_type=ORDER_CONFIRMED,
            payload=order_event_payload(session, order),
        )
    session.commit()
    return _answer(order)


def _answer(order: Order) -> Confirmation:
    return Confirmation(
        status="confirmed",
        handover="queued" if order.handover_state is not None else "awaiting_approval",
        pickup_code=order.pickup_code,
    )


def _next_pickup_code(session: Session, order: Order, tz_name: str) -> str:
    """Running number per tenant and business day: A1, A2, ...

    The day comes from the creation time of the order, not from the clock: this
    way assignment and count run over the same window, even if a draft is
    created shortly before 05:00 and confirmed after it. The lock per tenant and
    day makes two simultaneous confirmations count one after the other,
    otherwise both would get the same code.
    """
    day = business_day(order.created_at, tz_name)
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key)::bigint)"),
        {"key": f"pickup_code:{order.tenant_id}:{day.isoformat()}"},
    )
    start, end = business_day_bounds_utc(day, tz_name)
    issued = session.scalar(
        select(func.count())
        .select_from(Order)
        .where(
            Order.tenant_id == order.tenant_id,
            Order.pickup_code.is_not(None),
            Order.created_at >= start,
            Order.created_at < end,
        )
    )
    return f"{PICKUP_PREFIX}{issued + 1}"


def order_event_payload(
    session: Session,
    order: Order,
    revision: int = 0,
    correction_reason: str | None = None,
) -> dict:
    """Complete, so the cold path prints the ticket without a second query.

    Number and name come from the snapshot of the draft, not from the menu of
    now: the ticket shows what was read out to the guest. After a correction on
    the tablet it is the corrected state (domain/ordering/labels.py).

    `revision` counts the corrections: 0 is the first ticket, every higher number
    replaces the previous one (docs/04 §confirm). `correction_reason` is only
    present if the kitchen already had a ticket (domain/ordering/ticket.py). The
    approval on the tablet (T-4.7) sends the same content as confirm in primary
    operation.
    """
    rows = session.scalars(
        select(OrderItem)
        .where(OrderItem.order_id == order.id)
        .order_by(OrderItem.created_at)
    ).all()
    labels = draft_labels(session, order.id)
    return {
        "order_id": str(order.id),
        "call_id": str(order.call_id),
        "type": order.type,
        "pickup_code": order.pickup_code,
        "customer_name": order.customer_name,
        "phone": order.phone,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "revision": revision,
        "correction_reason": correction_reason,
        "items_total_cents": order.items_total_cents,
        "delivery_fee_cents": order.delivery_fee_cents,
        "total_cents": order.total_cents,
        "items": [
            {
                "number": number,
                "name": name,
                "quantity": row.quantity,
                "unit_price_cents": row.unit_price_cents,
                "options": row.options,
                "note": row.note,
            }
            for row, (number, name) in zip(rows, labels, strict=True)
        ],
    }
