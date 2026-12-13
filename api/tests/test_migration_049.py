"""Migration 049: `job_heartbeats`, the dispatcher's sign of life for /health
(repo audit of 13.12.2026, infra-1), up and down."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from api.tests.conftest import alembic_config as _config

TABLE = "job_heartbeats"


def _tables(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_upgrade_makes_one_row_per_job(scratch_db_url):
    command.upgrade(_config(scratch_db_url), "049")
    engine = create_engine(scratch_db_url)
    insert = text(f"INSERT INTO {TABLE} (job, seen_at) VALUES ('monitor', now())")
    try:
        with engine.begin() as conn:
            conn.execute(insert)
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(insert)
    finally:
        engine.dispose()


def test_downgrade_removes_only_this_table(scratch_db_url):
    command.upgrade(_config(scratch_db_url), "049")
    assert TABLE in _tables(scratch_db_url)
    command.downgrade(_config(scratch_db_url), "048")
    tables = _tables(scratch_db_url)
    assert TABLE not in tables
    assert "eval_runs" in tables
    command.upgrade(_config(scratch_db_url), "head")
    assert TABLE in _tables(scratch_db_url)
