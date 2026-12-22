"""Article number of the till in its original spelling (T-4.11).

`menu_items.number` is stored lowercase for the search ("35b"), the till
needs its own spelling ("35B"). Hand-entry slip and till handover print
`pos_code`, never `number` (docs/14 §Quelle Kasse). Empty for dishes that do
not come from the till.

Revision: 004
Revises: 003
Created: 2026-09-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "004"
down_revision: str | None = "003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("menu_items", sa.Column("pos_code", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("menu_items", "pos_code")
