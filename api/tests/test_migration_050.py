"""Migration 050: the indexes for per-call lookups (#1266 item 13), up and
down, down and up again, the lookups read them, and a live writer never
deadlocks with the migration (deep review of item 4)."""

import threading
import uuid

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

from api.models import AuditLog, Call, Customer, Order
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


def _revision(engine) -> str:
    with engine.connect() as conn:
        return conn.scalar(text("SELECT version_num FROM alembic_version"))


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


def _upgrade_in_background(
    scratch_db_url,
) -> tuple[threading.Thread, list[OperationalError]]:
    errors: list[OperationalError] = []

    def run() -> None:
        try:
            command.upgrade(_config(scratch_db_url), "050")
        except OperationalError as exc:  # the lock timeout under test
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, errors


def test_a_live_writer_makes_the_upgrade_give_up_not_wait(engine, scratch_db_url):
    """A call's draft holds `orders` (its INSERT is flushed) and writes its
    audit row next. The migration must not hold `audit_log` while it waits
    for `orders`, or the two deadlock and Postgres aborts one of them: the
    guest's draft, or the migration. It gives up after its lock timeout
    with no table held, and a later run finishes the rest."""
    writer = engine.connect()
    writer.begin()
    writer.execute(text("LOCK TABLE orders IN ROW EXCLUSIVE MODE"))
    thread, errors = _upgrade_in_background(scratch_db_url)
    try:
        thread.join(timeout=15)
        waiting = thread.is_alive()
        if not waiting:
            # The draft's next step: its audit row goes in without waiting.
            writer.execute(text("SET LOCAL lock_timeout = '2s'"))
            writer.execute(
                text(
                    "INSERT INTO audit_log (tenant_id, actor, action, entity)"
                    " VALUES (gen_random_uuid(), 'agent', 'order.draft_created',"
                    " 'order')"
                )
            )
    finally:
        writer.rollback()
        writer.close()
        thread.join(timeout=30)
    assert not waiting, "the upgrade kept waiting for orders"
    assert errors, "the upgrade built the orders index past a live writer"
    assert _revision(engine) == "049"
    # The index built before the wait is committed, not held.
    assert "ix_audit_log_entity_id" in _indexes(engine, "audit_log")
    assert "ix_orders_call_id" not in _indexes(engine, "orders")

    command.upgrade(_config(scratch_db_url), "050")
    assert _revision(engine) == "050"
    for table, (name, columns) in EXPECTED.items():
        assert _indexes(engine, table)[name] == columns


def _plan(conn, statement) -> str:
    # `render_postcompile` spells out the IN list of the labels lookup.
    compiled = statement.compile(
        dialect=postgresql.psycopg.dialect(),
        compile_kwargs={"render_postcompile": True},
    )
    rows = conn.exec_driver_sql(f"EXPLAIN {compiled}", compiled.params)
    return "\n".join(row[0] for row in rows)


TENANT = uuid.UUID(int=1)
CALL = uuid.UUID(int=2)

# The shapes of the lookups the indexes are for, as the domain writes them.
LOOKUPS = [
    pytest.param(
        # ordering/labels.py current_labels_many: no tenant
        select(AuditLog.entity_id, AuditLog.payload).where(
            AuditLog.entity == "order",
            AuditLog.entity_id.in_([CALL, TENANT]),
            AuditLog.action.in_(["order.draft_created", "order.corrected"]),
        ),
        "ix_audit_log_entity_id",
        id="labels",
    ),
    pytest.param(
        # delivery/address.py: the customer of this call, no tenant
        select(Customer)
        .join(Order, Order.customer_id == Customer.id)
        .where(Order.call_id == CALL, Customer.phone == "+4972215551234"),
        "ix_orders_call_id",
        id="address",
    ),
    pytest.param(
        # calls/start.py: the open call of a platform session
        select(Call).where(
            Call.tenant_id == TENANT,
            Call.external_session_id == "session-1",
            Call.ended_at.is_(None),
        ),
        "ix_calls_tenant_external_session",
        id="start",
    ),
]


@pytest.mark.parametrize(("lookup", "index"), LOOKUPS)
def test_the_lookups_can_read_the_index(engine, scratch_db_url, lookup, index):
    command.upgrade(_config(scratch_db_url), "050")
    with engine.connect() as conn:
        # An empty table makes a scan the cheapest plan; forbid it to see that
        # the planner has the index for the lookup's shape.
        conn.execute(text("SET enable_seqscan = off"))
        plan = _plan(conn, lookup)
    assert index in plan
