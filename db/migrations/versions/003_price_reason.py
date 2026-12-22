"""Reason for the surcharge of an option (T-4.10, decision D8).

If the guest asks why "Nudeln statt Reis" costs more, the agent says only what
is stored here - never an explanation of its own (CLAUDE.md §2 rule 1). Empty
means: the price is on the menu like that, the agent says no more. Comes from
the optional column `price_reason` in `item_options.csv` (docs/14).

Revision: 003
Revises: 002
Created: 2026-09-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "003"
down_revision: str | None = "002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("item_options", sa.Column("price_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("item_options", "price_reason")
