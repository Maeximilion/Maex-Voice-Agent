"""Menu (docs/03 stage 2, import format docs/14).

Prices, options and allergens come only from here (CLAUDE.md §2 rule 1). The
card number is the business key per tenant: it is the most robust way through
a bad line.

The child tables (options, allergens, aliases) carry no tenant_id of their
own: they hang on exactly one dish and reach the tenant through its row, as
docs/03 specifies per table. order_items (orders.py) is different: the item
has two parents and must keep both in the same tenant.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from api.models.base import Base, TenantScoped, Timestamps, UUIDPrimaryKey
from api.models.tenants import _in

ALIAS_SOURCES = ("manual", "call", "import")
# The 14 major allergens of the LMIV (Annex II) with the code letters common
# in Germany. No I, J, K, Q: the gaps are intentional, not an oversight.
# A gluten, B crustaceans, C eggs, D fish, E peanuts, F soy, G milk,
# H tree nuts, L celery, M mustard, N sesame, O sulphites, P lupins,
# R molluscs.
ALLERGEN_CODES = ("A", "B", "C", "D", "E", "F", "G", "H", "L", "M", "N", "O", "P", "R")


class MenuItem(UUIDPrimaryKey, TenantScoped, Timestamps, Base):
    __tablename__ = "menu_items"
    __table_args__ = (
        UniqueConstraint("tenant_id", "number", name="uq_menu_items_tenant_number"),
        # Target of the composite foreign key from order_items: an item may only
        # point to a dish of the same tenant.
        UniqueConstraint("id", "tenant_id", name="uq_menu_items_id_tenant"),
        CheckConstraint("price_cents >= 0", name="ck_menu_items_price_cents"),
        # Trigram search for search_menu (docs/04): "Fruehlingsrolle" finds
        # "Frühlingsrollen (4 Stück)" even with typos from the speech recognition.
        Index(
            "ix_menu_items_name_trgm",
            "name",
            postgresql_using="gin",
            postgresql_ops={"name": "gin_trgm_ops"},
        ),
    )

    # Text, not a number: "23a" occurs (docs/14).
    number: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(Text, nullable=False)
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    # Switch "Gericht aus" (docs/06 §3): sold out until this point in time.
    sold_out_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    description: Mapped[str | None] = mapped_column(Text)
    # Article number exactly as in the till ("35B"); `number` is lowercase for the
    # search. Hand-entry slip and till handover need this spelling (T-4.11).
    pos_code: Mapped[str | None] = mapped_column(Text)


class ItemOption(UUIDPrimaryKey, Timestamps, Base):
    """Variant or extra with a price difference. The difference may be negative."""

    __tablename__ = "item_options"
    __table_args__ = (
        UniqueConstraint(
            "menu_item_id",
            "group_name",
            "option_name",
            name="uq_item_options_item_group_option",
        ),
    )

    menu_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("menu_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    group_name: Mapped[str] = mapped_column(Text, nullable=False)
    option_name: Mapped[str] = mapped_column(Text, nullable=False)
    price_delta_cents: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    # Why the option costs more (migration 003, T-4.10). The agent says only
    # this sentence, never a reason of its own.
    price_reason: Mapped[str | None] = mapped_column(Text)


class ItemAllergen(Timestamps, Base):
    """One maintained allergen value. No row means "no information", never "free of it"."""

    __tablename__ = "item_allergens"
    __table_args__ = (_in("allergen_code", ALLERGEN_CODES, "ck_item_allergens_code"),)

    menu_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("menu_items.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # LMIV code letter, only from ALLERGEN_CODES.
    allergen_code: Mapped[str] = mapped_column(Text, primary_key=True)
    # Mandatory: an allergen value without a name behind it is no information.
    confirmed_by: Mapped[str] = mapped_column(Text, nullable=False)
    confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ItemAlias(UUIDPrimaryKey, Timestamps, Base):
    """Customer language for the menu. Stored normalized (docs/14), hence unique per dish.

    The same alias may hang on two dishes - the importer then warns, and
    search_menu asks back instead of guessing (CLAUDE.md §2 rule 2).
    """

    __tablename__ = "item_aliases"
    __table_args__ = (
        _in("source", ALIAS_SOURCES, "ck_item_aliases_source"),
        UniqueConstraint("menu_item_id", "alias", name="uq_item_aliases_item_alias"),
        CheckConstraint("hits >= 0", name="ck_item_aliases_hits"),
        Index(
            "ix_item_aliases_alias_trgm",
            "alias",
            postgresql_using="gin",
            postgresql_ops={"alias": "gin_trgm_ops"},
        ),
    )

    menu_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("menu_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    alias: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    hits: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
