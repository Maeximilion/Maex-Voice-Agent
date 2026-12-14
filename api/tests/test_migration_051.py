"""Migration 051: `calls.intent` takes `sales` (Maxi, 14.12.2026), up and down."""

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from api.tests.conftest import alembic_config as _config

TENANT = "INSERT INTO tenants (id, name) VALUES ('{id}', 'Testbetrieb')"
CALL = (
    "INSERT INTO calls (tenant_id, external_session_id, started_at, delete_after,"
    " intent) VALUES ('{tenant}', 'ext', now(), current_date, '{intent}')"
)
TENANT_ID = "00000000-0000-0000-0000-000000000051"


def _run(url: str, *statements: str) -> None:
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))
    finally:
        engine.dispose()


def _intents(url: str) -> list[str]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return list(conn.scalars(text("SELECT intent FROM calls ORDER BY intent")))
    finally:
        engine.dispose()


def test_before_the_upgrade_a_sales_call_is_refused(scratch_db_url):
    command.upgrade(_config(scratch_db_url), "050")
    _run(scratch_db_url, TENANT.format(id=TENANT_ID))
    with pytest.raises(IntegrityError):
        _run(scratch_db_url, CALL.format(tenant=TENANT_ID, intent="sales"))


def test_the_upgrade_takes_sales_and_the_downgrade_moves_it_to_unknown(
    scratch_db_url,
):
    command.upgrade(_config(scratch_db_url), "051")
    _run(
        scratch_db_url,
        TENANT.format(id=TENANT_ID),
        CALL.format(tenant=TENANT_ID, intent="sales"),
        CALL.format(tenant=TENANT_ID, intent="reservation"),
    )

    command.downgrade(_config(scratch_db_url), "050")

    assert _intents(scratch_db_url) == ["reservation", "unknown"]
    with pytest.raises(IntegrityError):
        _run(scratch_db_url, CALL.format(tenant=TENANT_ID, intent="sales"))
    command.upgrade(_config(scratch_db_url), "head")
    _run(scratch_db_url, CALL.format(tenant=TENANT_ID, intent="sales"))
