"""The dispatcher's sign of life for /health (repo audit of 13.12.2026, infra-1).

The operator's alarms run inside the dispatcher process (api/jobs/cold_path.py).
A dispatcher that crash-loops, for a push token the start refuses, or hangs,
took them with it while /health stayed 200. `job_heartbeats` keeps when a job
of that process last finished a pass, one row per job; the monitor writes
its row every pass and /health answers 503 when it is old (api/jobs/monitor.py,
api/main.py).

A new table only; the upgrade changes no row. No personal data, no tenant.
Nothing is backfilled: /health counts from the API's start until the first
pass. The downgrade drops the table; the next pass of the old code writes
nothing, and the old /health does not read it. On a database a restaurant
signs in to, take a backup first with
`bash scripts/backup.sh --label before_migration_049` (CLAUDE.md §8, docs/13
§4).

Revision: 049
Revises: 048
Created: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "049"
down_revision: str | None = "048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "job_heartbeats",
        sa.Column("job", sa.Text(), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("job"),
    )


def downgrade() -> None:
    op.drop_table("job_heartbeats")
