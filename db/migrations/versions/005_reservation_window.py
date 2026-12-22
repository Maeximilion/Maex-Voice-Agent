"""Reservation start relative to opening (T-1.14, D12).

Earliest start `reservation_lead_minutes` after opening, latest
`reservation_last_start_minutes` before closing, per service window. Applies
only to reservations, not to pickup or delivery (assumption D12). The defaults
are Maxi's values (27.09.2026): lunch 11-14 bookable 11:30-13:30 on a 30-min grid.

Revision: 005
Revises: 004
Created: 2026-09-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "005"
down_revision: str | None = "004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (("reservation_lead_minutes", "15"), ("reservation_last_start_minutes", "30"))


def upgrade() -> None:
    for name, default in COLUMNS:
        op.add_column(
            "service_config",
            sa.Column(name, sa.Integer(), nullable=False, server_default=default),
        )
        op.create_check_constraint(
            f"ck_service_config_{name}", "service_config", f"{name} >= 0"
        )


def downgrade() -> None:
    for name, _ in reversed(COLUMNS):
        op.drop_constraint(f"ck_service_config_{name}", "service_config")
        op.drop_column("service_config", name)
