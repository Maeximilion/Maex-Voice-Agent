"""Menu intakes: uploaded pictures and PDFs of a customer's menu (#572 PR 1, docs/23 §9).

An intake is one customer's batch of files on the operator stack's private
volume; its rows only name the random ids the files are stored under, their
type and size. Pages and refusals are the sanitiser's result files next to the
copies, not rows. `deleted_at` marks an intake whose files are gone: removed by
the operator, or after 14 days without a touch.

The downgrade drops both tables; the files on the volume stay until someone
removes the folder (the code before this migration never reads it).

Revision: op008
Revises: op007
Created: 2026-12-07
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "op008"
down_revision: str | None = "op007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _at(name: str, nullable: bool = False) -> sa.Column[Any]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=None if nullable else sa.func.now(),
    )


def upgrade() -> None:
    op.create_table(
        "menu_intakes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "customer_key",
            sa.Text(),
            sa.ForeignKey("operator_customers.key", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("created_by", sa.Text(), nullable=False),
        _at("created_at"),
        _at("touched_at"),
        _at("deleted_at", nullable=True),
    )
    op.create_table(
        "menu_intake_files",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "intake_id",
            sa.Uuid(),
            sa.ForeignKey("menu_intakes.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        _at("added_at"),
        sa.CheckConstraint(
            "kind IN ('jpeg', 'png', 'pdf')", name="ck_menu_intake_files_kind"
        ),
        sa.CheckConstraint(
            "size_bytes > 0 AND size_bytes <= 20971520",
            name="ck_menu_intake_files_size",
        ),
    )


def downgrade() -> None:
    op.drop_table("menu_intake_files")
    op.drop_table("menu_intakes")
