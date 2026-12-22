"""draft_order: create a draft, return total and readback (T-4.5, docs/04).

The only place where a total comes into being. Prices and options come from
the menu, never from the request (CLAUDE.md §2 rule 1): the agent only sends
`menu_item_id`, quantity and the names of the chosen options. Only `confirm`
makes the draft valid.

Delivery comes with T-6.5 (zone, flat fee, minimum order value); until then
the tool only accepts pickups.
"""

import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.core.errors import Conflict, InvalidInput, NotFound, ServiceUnavailable
from api.core.time import utcnow
from api.domain.customers.phone import normalize_phone
from api.domain.ordering.labels import ACTION_DRAFT_CREATED, current_labels
from api.domain.ordering.pricing import Line, items_total_cents
from api.domain.ordering.readback import SpokenLine, readback
from api.domain.ordering.validation import (
    pickup_open_at,
    require_pickup_open,
    validated_lines,
)
from api.domain.status.service import PICKUP
from api.models import AuditLog, Call, Order, OrderItem, ServiceConfig, Tenant
from api.schemas.orders import DraftOrderRequest, OrderDraft

ACTOR_AGENT = "agent"
# The promised time is after the pickup service closes. The agent does not
# tell the guest itself; the team sees the warning on the draft.
WARNING_READY_AFTER_CLOSE = "ready_after_close"

SAY_CALL_UNKNOWN = "Bei mir gibt es gerade eine technische Störung. Ich verbinde Sie mit dem Restaurant."
SAY_NO_DELIVERY = (
    "Lieferungen kann ich gerade noch nicht aufnehmen. Möchten Sie abholen?"
)


def draft_order(
    session: Session, req: DraftOrderRequest, now: datetime | None = None
) -> OrderDraft:
    now = now or utcnow()
    tenant = session.get(Tenant, req.tenant_id)
    config = session.get(ServiceConfig, req.tenant_id)
    if tenant is None or config is None:
        raise NotFound("Mandant unbekannt")
    zone = ZoneInfo(tenant.timezone)

    # Same key → same answer, no second record (docs/04 §1).
    existing = _by_key(session, req.idempotency_key)
    if existing is not None:
        return _replay(session, existing, req.tenant_id, req.call_id)

    call = session.get(Call, req.call_id)
    if call is None or call.tenant_id != req.tenant_id:
        raise NotFound("Anruf unbekannt", say=SAY_CALL_UNKNOWN)
    if req.type != PICKUP:
        raise InvalidInput("type: Lieferung erst ab T-6.5", say=SAY_NO_DELIVERY)

    name = req.customer.name.strip()
    if not name:
        raise InvalidInput("customer.name: darf nicht leer sein")
    phone = normalize_phone(req.customer.phone)

    require_pickup_open(session, req.tenant_id, now, zone)
    lines = validated_lines(session, req.tenant_id, req.items, now)
    total = items_total_cents(lines)
    ready_at = _ready_at(now, config.pickup_wait_minutes)

    order = Order(
        tenant_id=req.tenant_id,
        call_id=req.call_id,
        type=req.type,
        status="draft",
        phone=phone,
        customer_name=name,
        items_total_cents=total,
        delivery_fee_cents=0,
        total_cents=total,
        ready_at=ready_at,
        idempotency_key=req.idempotency_key,
        # Fixed reference point for the readback, so a replay says the same number.
        created_at=now,
    )
    session.add(order)
    try:
        session.flush()
    except IntegrityError:
        # Two simultaneous calls with the same key: the second reads the first.
        session.rollback()
        existing = _by_key(session, req.idempotency_key)
        if existing is None:
            raise
        return _replay(session, existing, req.tenant_id, req.call_id)

    for position, line in enumerate(lines):
        session.add(
            OrderItem(
                tenant_id=req.tenant_id,
                order_id=order.id,
                menu_item_id=line.item.id,
                quantity=line.quantity,
                unit_price_cents=line.item.price_cents,
                options=line.options,
                note=line.note,
                # The table has no position column. The offset in
                # microseconds preserves the spoken order in which
                # replay, tablet and ticket read the items.
                created_at=now + timedelta(microseconds=position),
            )
        )
    warnings = _warnings(session, order, zone)
    labels = [[line.item.number, line.item.name] for line in lines]
    draft = _response(order, readback(order, _spoken(lines, labels)), warnings)
    session.add(
        AuditLog(
            tenant_id=req.tenant_id,
            actor=ACTOR_AGENT,
            action=ACTION_DRAFT_CREATED,
            entity="order",
            entity_id=order.id,
            payload={
                "call_id": str(req.call_id),
                "type": req.type,
                "positions": len(lines),
                "total_cents": total,
                # State of menu and opening hours at creation. The replay
                # reads it from here instead of recalculating, because both
                # may have changed since (Codex PR #124). Menu data only:
                # audit_log stays longer than the order; name, phone and
                # notes are in orders and order_items and go with them.
                "labels": labels,
                "warnings": warnings,
            },
        )
    )
    session.commit()
    return draft


def _ready_at(now: datetime, wait_minutes: int) -> datetime:
    """Rounded up to the full minute: the promise is never shorter than the wait time.

    Rounded down, a call at 18:00:45 with a wait time of 20 minutes announced "in
    etwa 19 Minuten" (Codex PR #124).
    """
    # In UTC like every stored time (CLAUDE.md §8): otherwise the answer and
    # the replay from the database serialize differently.
    ready = (now + timedelta(minutes=wait_minutes)).astimezone(UTC)
    floored = ready.replace(second=0, microsecond=0)
    return floored if floored == ready else floored + timedelta(minutes=1)


def _by_key(session: Session, key: str) -> Order | None:
    return session.scalar(select(Order).where(Order.idempotency_key == key))


def _replay(
    session: Session, existing: Order, tenant_id: uuid.UUID, call_id: uuid.UUID
) -> OrderDraft:
    # Another call of the same tenant never gets the answer under this key
    # either: it carries name, dishes and total (Codex PR #127, P1).
    if existing.tenant_id != tenant_id or existing.call_id != call_id:
        raise Conflict("Idempotenz-Schlüssel gehört zu einem anderen Vorgang")
    snapshot = _snapshot(session, existing.id)
    rows = session.scalars(
        select(OrderItem)
        .where(OrderItem.order_id == existing.id)
        .order_by(OrderItem.created_at)
    ).all()
    spoken = [
        SpokenLine(number, name, row.quantity, row.options, row.note)
        for row, (number, name) in zip(rows, snapshot["labels"], strict=True)
    ]
    return _response(existing, readback(existing, spoken), snapshot["warnings"])


def draft_labels(session: Session, order_id: uuid.UUID) -> list[list[str]]:
    """Number and name per item, as read out or as corrected on the tablet."""
    return _snapshot(session, order_id)["labels"]


def _snapshot(session: Session, order_id: uuid.UUID) -> dict:
    snapshot = session.scalar(
        select(AuditLog.payload).where(
            AuditLog.entity == "order",
            AuditLog.entity_id == order_id,
            AuditLog.action == ACTION_DRAFT_CREATED,
        )
    )
    if snapshot is None:
        # Draft and audit row are created in the same transaction; if the
        # row is missing, the state is broken and the call goes to the team.
        raise ServiceUnavailable("Entwurf ohne Audit-Zeile", say=SAY_CALL_UNKNOWN)
    # If the team changed items on the tablet (T-4.7), the names from creation
    # no longer match the rows; the warnings remain those of the call.
    return {**snapshot, "labels": current_labels(session, order_id)}


def _spoken(lines: list[Line], labels: list[list[str]]) -> list[SpokenLine]:
    return [
        SpokenLine(number, name, line.quantity, line.options, line.note)
        for line, (number, name) in zip(lines, labels, strict=True)
    ]


def _warnings(session: Session, order: Order, zone: ZoneInfo) -> list[str]:
    if order.ready_at is not None and not pickup_open_at(
        session, order.tenant_id, order.ready_at, zone
    ):
        return [WARNING_READY_AFTER_CLOSE]
    return []


def _response(order: Order, spoken: str, warnings: list[str]) -> OrderDraft:
    return OrderDraft(
        order_id=order.id,
        status=order.status,
        items_total_cents=order.items_total_cents,
        delivery_fee_cents=order.delivery_fee_cents,
        total_cents=order.total_cents,
        ready_at=order.ready_at,
        warnings=warnings,
        readback=spoken,
    )
