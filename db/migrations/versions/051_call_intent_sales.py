"""A call can be a sales call (Maxi, 14.12.2026).

The agent turns a sales caller away with a fixed sentence and ends the call
(`api/agent/loop.py` `DECLINE_CALL`). The call list says why: `calls.intent`
takes `sales`. The upgrade only widens `ck_calls_intent`; no row changes.

The downgrade moves sales calls to `unknown` and narrows the check again; no
call is lost. On a database a restaurant uses, take a backup first with
`bash scripts/backup.sh --label before_migration_051` (CLAUDE.md §8, docs/13 §4).

Revision: 051
Revises: 050
Created: 2026-12-14
"""

from collections.abc import Sequence

from alembic import op

revision: str = "051"
down_revision: str | None = "050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK = "ck_calls_intent"
BEFORE = ("reservation", "pickup", "delivery", "info", "complaint", "unknown")
AFTER = (*BEFORE, "sales")


def _check(values: tuple[str, ...]) -> None:
    op.drop_constraint(CHECK, "calls", type_="check")
    quoted = ", ".join(f"'{v}'" for v in values)
    op.create_check_constraint(CHECK, "calls", f"intent IN ({quoted})")


def upgrade() -> None:
    _check(AFTER)


def downgrade() -> None:
    op.execute("UPDATE calls SET intent = 'unknown' WHERE intent = 'sales'")
    _check(BEFORE)
