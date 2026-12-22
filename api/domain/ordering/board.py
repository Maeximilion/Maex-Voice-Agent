"""Column "Neue Bestellungen" of the operations view (docs/06 §3, T-4.7).

An order is in the column as long as the team has something to do:
- confirmed (`confirmed`) on the current business day and not yet ticked off
  with "Passt", or
- still waiting for approval (`confirmed`, no `handover_state`), without a day
  boundary: the kitchen has nothing until someone taps "Passt", or
- red: handover to the kitchen failed (`handover_state = failed`), even
  after "Passt" and beyond 05:00 - until it succeeds (docs/06 §3). Otherwise
  the kitchen has no ticket and nobody notices (CLAUDE.md §2 rule 5).

Red cards first, then the oldest: whoever has waited longest comes first.

"Passt" (`approve_order`) sets `approved`. Outside `primary` the order waits
until then without a ticket (domain/ordering/confirm.py) - then "Passt" is
the release to the kitchen. Corrections are in `correction.py`.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Text, and_, case, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import Session

from api.core.errors import Conflict, NotFound
from api.core.time import business_day, business_day_bounds_utc
from api.domain.ordering.labels import (
    ACTION_CORRECTED,
    current_labels_many,
    labels_for_rows,
)
from api.domain.ordering.ticket import send_ticket
from api.models import AuditLog, Order, OrderItem

CONFIRMED = "confirmed"
APPROVED = "approved"
FAILED = "failed"
ACTOR_TABLET = "gui:tablet"
ACTION_APPROVED = "order.approved"
ACTION_RESENT = "order.resent"


@dataclass(frozen=True)
class BoardLine:
    number: str
    name: str
    quantity: int
    # Chosen options in words ("Erdnuss"), the group is not on the ticket.
    options: list[str]
    note: str | None


@dataclass(frozen=True)
class BoardOrder:
    order_id: uuid.UUID
    created_at: datetime
    status: str
    type: str
    pickup_code: str | None
    customer_name: str
    phone: str
    total_cents: int
    ready_at: datetime | None
    # None: waiting for approval on the tablet · pending/sent: the kitchen has
    # or gets the ticket · failed: kitchen not reached.
    handover_state: str | None
    # Reason of the most recent correction on the tablet, otherwise None.
    corrected: str | None
    lines: list[BoardLine]


def _window(tz_name: str, now: datetime | None) -> tuple[datetime, datetime]:
    """Business day as for the pickup code: counted by the time of creation."""
    return business_day_bounds_utc(business_day(now, tz_name), tz_name)


def _filters(tenant_id: uuid.UUID, start: datetime, end: datetime) -> tuple:
    return (
        Order.tenant_id == tenant_id,
        Order.deleted_at.is_(None),
        or_(
            and_(
                Order.status == CONFIRMED,
                Order.created_at >= start,
                Order.created_at < end,
            ),
            # Without a day boundary: waiting for approval, the kitchen has nothing
            # yet. At 05:00 the only button that sends it would otherwise vanish
            # (Codex PR #140).
            and_(Order.status == CONFIRMED, Order.handover_state.is_(None)),
            # Without a day boundary: a missing ticket does not get better at 05:00.
            and_(
                Order.status.in_((CONFIRMED, APPROVED)),
                Order.handover_state == FAILED,
            ),
        ),
    )


def list_new(
    session: Session,
    tenant_id: uuid.UUID,
    tz_name: str,
    now: datetime | None = None,
) -> list[BoardOrder]:
    start, end = _window(tz_name, now)
    failed_first = case((Order.handover_state == FAILED, 0), else_=1)
    orders = session.scalars(
        select(Order)
        .where(*_filters(tenant_id, start, end))
        .order_by(failed_first, Order.created_at, Order.id)
    ).all()
    if not orders:
        return []
    ids = [o.id for o in orders]

    items: dict[uuid.UUID, list[OrderItem]] = {oid: [] for oid in ids}
    for row in session.scalars(
        select(OrderItem)
        .where(OrderItem.tenant_id == tenant_id, OrderItem.order_id.in_(ids))
        .order_by(OrderItem.order_id, OrderItem.created_at, OrderItem.id)
    ):
        items[row.order_id].append(row)

    labels = current_labels_many(session, ids)
    corrected = _last_correction_reasons(session, tenant_id, ids)
    for oid in ids:
        labels[oid] = labels_for_rows(session, oid, items[oid], labels.get(oid))
    return [
        BoardOrder(
            order_id=o.id,
            created_at=o.created_at,
            status=o.status,
            type=o.type,
            pickup_code=o.pickup_code,
            customer_name=o.customer_name,
            phone=o.phone,
            total_cents=o.total_cents,
            ready_at=o.ready_at,
            handover_state=o.handover_state,
            corrected=corrected.get(o.id),
            lines=[
                BoardLine(
                    number=number,
                    name=name,
                    quantity=row.quantity,
                    options=[opt["option"] for opt in row.options],
                    note=row.note,
                )
                for row, (number, name) in zip(items[o.id], labels[o.id], strict=True)
            ],
        )
        for o in orders
    ]


def _last_correction_reasons(
    session: Session, tenant_id: uuid.UUID, order_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    reasons: dict[uuid.UUID, str] = {}
    for entity_id, payload in session.execute(
        select(AuditLog.entity_id, AuditLog.payload)
        .where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.entity == "order",
            AuditLog.entity_id.in_(order_ids),
            AuditLog.action == ACTION_CORRECTED,
        )
        .order_by(AuditLog.id)
    ):
        reasons[entity_id] = payload["reason"]
    return reasons


def new_orders_change_token(
    session: Session,
    tenant_id: uuid.UUID,
    tz_name: str,
    now: datetime | None = None,
) -> str:
    """Fingerprint of the column for the event stream (gui/sse.py).

    Per order id, status, handover state, total and updated_at. The stream sees
    the first four even after a raw UPDATE in the database (finding Codex PR
    #111); updated_at catches a correction that leaves the total the same -
    `apply_correction` sets it explicitly for that.
    """
    start, end = _window(tz_name, now)
    row = func.concat_ws(
        ":",
        cast(Order.id, Text),
        Order.status,
        func.coalesce(Order.handover_state, ""),
        cast(Order.total_cents, Text),
        cast(Order.updated_at, Text),
    )
    count, digest = session.execute(
        select(
            func.count(Order.id),
            func.md5(
                func.coalesce(
                    func.string_agg(row, aggregate_order_by(literal(","), row)), ""
                )
            ),
        ).where(*_filters(tenant_id, start, end))
    ).one()
    return f"{count}:{digest}"


def _locked(session: Session, tenant_id: uuid.UUID, order_id: uuid.UUID) -> Order:
    order = session.execute(
        select(Order)
        .where(
            Order.id == order_id,
            Order.tenant_id == tenant_id,
            Order.deleted_at.is_(None),
        )
        .with_for_update(),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()
    if order is None:
        raise NotFound(f"Bestellung {order_id} nicht gefunden")
    return order


def approve_order(
    session: Session,
    tenant_id: uuid.UUID,
    order_id: uuid.UUID,
    actor: str = ACTOR_TABLET,
) -> Order:
    """ "Passt". Tapped twice or on two tablets: one entry, one ticket.

    If the order is still waiting for approval (no handover_state), it now goes
    to the kitchen. If the kitchen already has the ticket (primary), it is only
    ticked off. "Passt" does not tick off a red card: it needs "Nochmal senden".
    """
    order = _locked(session, tenant_id, order_id)
    if order.status == APPROVED:
        session.commit()
        return order
    if order.status != CONFIRMED:
        raise Conflict(f"Bestellung {order.id} ist {order.status}")
    if order.handover_state == FAILED:
        raise Conflict(f"Bestellung {order.id}: Kueche nicht erreicht")

    released = order.handover_state is None
    order.status = APPROVED
    if released:
        send_ticket(session, order)
        order.handover_state = "pending"
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor=actor,
            action=ACTION_APPROVED,
            entity="order",
            entity_id=order.id,
            payload={"call_id": str(order.call_id), "released": released},
        )
    )
    session.commit()
    return order


def resend_order(
    session: Session,
    tenant_id: uuid.UUID,
    order_id: uuid.UUID,
    actor: str = ACTOR_TABLET,
) -> Order:
    """ "Nochmal senden" on a red card (docs/06 §3). Only for `failed`."""
    order = _locked(session, tenant_id, order_id)
    if order.handover_state != FAILED or order.status not in (CONFIRMED, APPROVED):
        # Another tablet was faster or the page is stale: nothing to do.
        session.commit()
        return order
    send_ticket(session, order)
    order.handover_state = "pending"
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor=actor,
            action=ACTION_RESENT,
            entity="order",
            entity_id=order.id,
            payload={"call_id": str(order.call_id)},
        )
    )
    session.commit()
    return order
