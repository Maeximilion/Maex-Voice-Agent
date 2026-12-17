"""Invented rows for the fixture seeders `bedientest_data.py` (operating test) and
`demo/tablet_demo_data.py` (public tablet demo), made by the same domain steps a call
or the tablet ends with, so the seeded state is one that operation can leave.

Only helpers both seeders use live here; what one seeder alone needs stays in it.
"""

import uuid
from datetime import datetime, time, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.domain.callbacks.create import create_callback
from api.domain.confirm import confirm, confirm_tablet
from api.domain.menu.importer import apply, parse
from api.domain.ordering import draft_order
from api.domain.reservations.manual import create_tablet_reservation
from api.models import Call, Capacity, MenuItem, OpeningHours
from api.models.tenants import SERVICES
from api.schemas.callbacks import CallbackReason, CreateCallbackRequest
from api.schemas.confirm import ConfirmRequest
from api.schemas.orders import DraftOrderRequest
from api.schemas.reservations import TabletReservationRequest

SLOT_MINUTES = 30


def open_every_day(
    session: Session, tenant_id: uuid.UUID, opens: time, closes: time, max_guests: int
) -> None:
    """One span from `opens` to `closes` on every day for every service, in place of
    the tenant's hours and capacity. Not committed."""
    for model in (OpeningHours, Capacity):
        session.query(model).filter(model.tenant_id == tenant_id).delete()
    session.add_all(
        [
            OpeningHours(
                tenant_id=tenant_id,
                weekday=d,
                opens_at=opens,
                closes_at=closes,
                service=s,
            )
            for d in range(7)
            for s in SERVICES
        ]
        + [
            Capacity(
                tenant_id=tenant_id,
                weekday=d,
                slot_start=opens,
                slot_end=closes,
                max_guests=max_guests,
                slot_minutes=SLOT_MINUTES,
            )
            for d in range(7)
        ]
    )


def import_menu(session: Session, tenant_id: uuid.UUID, files: dict[str, str]) -> None:
    plan = parse(files)
    if not plan.ok:
        raise SystemExit(f"menu does not parse: {plan.errors}")
    apply(session, tenant_id, plan)


def add_call(
    session: Session, tenant_id: uuid.UUID, at: datetime, **columns: Any
) -> uuid.UUID:
    """A call row that started at `at`, kept for 30 days. Flushed, not committed."""
    call = Call(
        tenant_id=tenant_id,
        started_at=at,
        delete_after=at.date() + timedelta(days=30),
        **columns,
    )
    session.add(call)
    session.flush()
    return call.id


def confirmed_pickup(
    session: Session,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    who: str,
    phone: str,
    lines: list[dict[str, Any]],
    keys: tuple[str, str],
    now: datetime | None = None,
) -> tuple[uuid.UUID, str]:
    """A confirmed pickup, made by the same two domain steps a call ends with.
    `keys`: the idempotency keys of the draft and of the confirmation. Returns the
    order id and its pickup code."""
    draft = draft_order(
        session,
        DraftOrderRequest.model_validate(
            {
                "call_id": call_id,
                "tenant_id": tenant_id,
                "idempotency_key": keys[0],
                "type": "pickup",
                "customer": {"name": who, "phone": phone},
                "items": [
                    {
                        "menu_item_id": session.scalars(
                            select(MenuItem.id).where(
                                MenuItem.tenant_id == tenant_id,
                                MenuItem.number == line["number"],
                            )
                        ).one(),
                        "quantity": line.get("quantity", 1),
                        "options": line.get("options", []),
                        "note": line.get("note"),
                    }
                    for line in lines
                ],
            }
        ),
        now=now,
    )
    done = confirm(
        session,
        ConfirmRequest(
            call_id=call_id,
            tenant_id=tenant_id,
            entity="order",
            entity_id=draft.order_id,
            idempotency_key=keys[1],
        ),
        now=now,
    )
    return draft.order_id, done.pickup_code or ""


def open_callback(
    session: Session,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    phone: str,
    reason: CallbackReason,
    summary: str,
) -> uuid.UUID:
    task = create_callback(
        session,
        CreateCallbackRequest(
            call_id=call_id,
            tenant_id=tenant_id,
            phone=phone,
            reason=reason,
            summary=summary,
        ),
    )
    return task.callback_id


def on_slot(at: datetime) -> datetime:
    """`at` moved up to the next slot boundary (unchanged on one)."""
    return (at + timedelta(minutes=-at.minute % SLOT_MINUTES)).replace(
        second=0, microsecond=0
    )


def confirmed_table(
    session: Session, request: TabletReservationRequest, now: datetime
) -> uuid.UUID:
    """A reservation the team typed on the tablet, confirmed there."""
    draft = create_tablet_reservation(session, request, now=now)
    confirm_tablet(session, request.tenant_id, draft.reservation_id, now=now)
    return draft.reservation_id
