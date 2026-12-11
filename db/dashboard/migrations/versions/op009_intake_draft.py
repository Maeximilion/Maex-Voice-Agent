"""The review draft of a menu intake (#572 PR 3).

The rows the operator reviews beside the sanitised pages: dishes, options and
aliases as typed or loaded from the extraction's CSV set, each price with
whether it was confirmed. Kept on the intake's row so a long review survives a
reload; cleared with the intake's files (removal, import, 14 days untouched).

The downgrade drops only the column; a draft in it is lost, the files stay.

Revision: op009
Revises: op008
Created: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "op009"
down_revision: str | None = "op008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("menu_intakes", sa.Column("draft", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("menu_intakes", "draft")
