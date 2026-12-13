"""Indexes for the per-call lookups (repo audit of 13.12.2026, #1266 item 13).

Three lookups of the call path and the tablet read rows by a column no index
covered, so each one scanned its table, and these tables only grow:

- `audit_log.entity_id`: the order labels (`api/domain/ordering/labels.py`),
  the board's confirm time and register mark (`ordering/board.py`), the
  correction count (`calls/figures.py`) and the team phone cards
  (`status/staff_changes.py`). The labels lookup names no tenant, so the
  index is on `entity_id` alone; a UUID picks a handful of rows either way.
- `orders.call_id`: the callback card (`callbacks/create.py`), the call's
  notes on transfer (`callbacks/transfer.py`) and the customer of this call
  (`delivery/address.py`, again without a tenant), so `call_id` alone too,
  as `ix_reservations_call_id` (migration 044) for reservations.
- `calls (tenant_id, external_session_id)`: the call start
  (`calls/start.py`), the missed transfer (`callbacks/transfer.py`) and the
  recording consent (`calls/recordings.py`); each filters both.

Plain indexes, not CONCURRENTLY, as 044: each build holds a write lock on its
table while it runs, which takes moments at the workbench's size. The upgrade
changes no row and the downgrade only drops the indexes; on a database a
restaurant signs in to, take a backup first with
`bash scripts/backup.sh --label before_migration_050` (CLAUDE.md §8, docs/13
§4).

Revision: 050
Revises: 049
Created: 2026-12-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "050"
down_revision: str | None = "049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEXES = (
    ("ix_audit_log_entity_id", "audit_log", ["entity_id"]),
    ("ix_orders_call_id", "orders", ["call_id"]),
    ("ix_calls_tenant_external_session", "calls", ["tenant_id", "external_session_id"]),
)


def upgrade() -> None:
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns)


def downgrade() -> None:
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
