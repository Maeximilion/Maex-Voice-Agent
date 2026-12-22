"""Orders (docs/03 stage 2). confirm is the only path from draft to confirmed.

Amounts in cents, calculated by code, never by the model (CLAUDE.md §2 rule 1).
The database additionally enforces that the total is right - an arithmetic
error in the code should fail at the table, not end up on the ticket.

`customer_id` is a field without a foreign key until migration 004: `customers`
only exists from stage 3. `address_id` comes with 004 (docs/03
§Migrationsreihenfolge).
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from api.models.base import Base, SoftDelete, TenantScoped, Timestamps, UUIDPrimaryKey
from api.models.tenants import _in

ORDER_TYPES = ("pickup", "delivery")
ORDER_STATUSES = ("draft", "confirmed", "approved", "handed_over", "cancelled")
HANDOVER_STATES = ("pending", "sent", "failed")


class Order(UUIDPrimaryKey, TenantScoped, Timestamps, SoftDelete, Base):
    __tablename__ = "orders"
    __table_args__ = (
        _in("type", ORDER_TYPES, "ck_orders_type"),
        _in("status", ORDER_STATUSES, "ck_orders_status"),
        _in("handover_state", HANDOVER_STATES, "ck_orders_handover_state"),
        CheckConstraint(
            "items_total_cents >= 0 AND delivery_fee_cents >= 0",
            name="ck_orders_amounts",
        ),
        CheckConstraint(
            "total_cents = items_total_cents + delivery_fee_cents",
            name="ck_orders_total",
        ),
        # The column "Neue Bestellungen" and the daily report read per tenant by time.
        Index("ix_orders_tenant_created", "tenant_id", "created_at"),
        # Target of the composite foreign key from order_items.
        UniqueConstraint("id", "tenant_id", name="uq_orders_id_tenant"),
    )

    call_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("calls.id", ondelete="RESTRICT"), nullable=False
    )
    type: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="draft")
    customer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    phone: Mapped[str] = mapped_column(Text, nullable=False)
    customer_name: Mapped[str] = mapped_column(Text, nullable=False)
    items_total_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    delivery_fee_cents: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    total_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    # Promised time. In a draft it may still be missing.
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # Pickup code ("A17") that confirm returns (docs/04 confirm) and that the team
    # reads at the counter (docs/06 §3). Only set from confirm onwards.
    pickup_code: Mapped[str | None] = mapped_column(Text)
    # Handover to kitchen/till. A draft is not handed over, hence empty.
    handover_state: Mapped[str | None] = mapped_column(Text)


class OrderItem(UUIDPrimaryKey, TenantScoped, Timestamps, Base):
    """One item. Without a menu_item_id there is no item (CLAUDE.md §2 rule 2).

    Two parents, one tenant: order and dish are each referenced via (id,
    tenant_id), otherwise the database checks both keys separately and accepts a
    dish of tenant B in an order of tenant A (finding Codex PR #114).
    """

    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_order_items_quantity"),
        CheckConstraint("unit_price_cents >= 0", name="ck_order_items_unit_price"),
        ForeignKeyConstraint(
            ["order_id", "tenant_id"],
            ["orders.id", "orders.tenant_id"],
            ondelete="CASCADE",
            name="fk_order_items_order_tenant",
        ),
        ForeignKeyConstraint(
            ["menu_item_id", "tenant_id"],
            ["menu_items.id", "menu_items.tenant_id"],
            ondelete="RESTRICT",
            name="fk_order_items_menu_item_tenant",
        ),
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    menu_item_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    # Price at the time of ordering, frozen: a later price change on the menu
    # does not change a confirmed order.
    unit_price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    # Chosen options with price difference, e.g. [{"group": "Fleisch",
    # "option": "Huhn", "price_delta_cents": 0}].
    options: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    note: Mapped[str | None] = mapped_column(Text)
