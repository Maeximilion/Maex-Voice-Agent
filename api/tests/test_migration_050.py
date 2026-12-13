"""Migration 050: the indexes for per-call lookups (#1266 item 13), up and
down, twice up does no harm, and the lookups read them."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

from api.tests.conftest import alembic_config as _config

EXPECTED = {
    "audit_log": ("ix_audit_log_entity_id", ["entity_id"]),
    "orders": ("ix_orders_call_id", ["call_id"]),
    "calls": ("ix_calls_tenant_external_session", ["tenant_id", "external_session_id"]),
}
# Indexes the tables had before 050; the downgrade must leave them.
KEPT = {
    "audit_log": "ix_audit_log_tenant_at",
    "orders": "ix_orders_tenant_created",
    "calls": "ix_calls_tenant_started",
}


@pytest.fixture
def engine(scratch_db_url):
    command.upgrade(_config(scratch_db_url), "049")
    engine = create_engine(scratch_db_url)
    yield engine
    engine.dispose()


def _indexes(engine, table: str) -> dict[str, list[str]]:
    found = inspect(engine).get_indexes(table)
    return {index["name"]: index["column_names"] for index in found}


def test_up_adds_the_indexes_and_down_drops_them(engine, scratch_db_url):
    for table, (name, _) in EXPECTED.items():
        assert name not in _indexes(engine, table)

    command.upgrade(_config(scratch_db_url), "050")
    for table, (name, columns) in EXPECTED.items():
        assert _indexes(engine, table)[name] == columns

    command.downgrade(_config(scratch_db_url), "049")
    for table, (name, _) in EXPECTED.items():
        indexes = _indexes(engine, table)
        assert name not in indexes
        assert KEPT[table] in indexes


def test_down_and_up_again_gives_the_same_indexes(engine, scratch_db_url):
    command.upgrade(_config(scratch_db_url), "050")
    command.downgrade(_config(scratch_db_url), "049")
    command.upgrade(_config(scratch_db_url), "050")
    for table, (name, columns) in EXPECTED.items():
        assert _indexes(engine, table)[name] == columns


@pytest.mark.parametrize(
    ("query", "index"),
    [
        (
            "SELECT payload FROM audit_log WHERE entity = 'order'"
            " AND entity_id = '00000000-0000-0000-0000-000000000001'",
            "ix_audit_log_entity_id",
        ),
        (
            "SELECT id FROM orders"
            " WHERE call_id = '00000000-0000-0000-0000-000000000001'",
            "ix_orders_call_id",
        ),
        (
            "SELECT id FROM calls"
            " WHERE tenant_id = '00000000-0000-0000-0000-000000000001'"
            " AND external_session_id = 'session-1'",
            "ix_calls_tenant_external_session",
        ),
    ],
)
def test_the_lookups_can_read_the_index(engine, scratch_db_url, query, index):
    command.upgrade(_config(scratch_db_url), "050")
    with engine.connect() as conn:
        # An empty table makes a scan the cheapest plan; forbid it to see that
        # the planner has the index for the lookup's shape.
        conn.execute(text("SET enable_seqscan = off"))
        plan = "\n".join(conn.execute(text(f"EXPLAIN {query}")).scalars())
    assert index in plan
