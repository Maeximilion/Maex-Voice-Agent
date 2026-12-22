"""Throwaway databases on the server from DATABASE_URL: for tests and eval runs.

Neither may ever touch the development or production data. One database of
its own per run, freshly migrated, deleted afterwards. Formerly in
`api/tests/conftest.py`; here, so that `evals/runner.py` takes the same path
without importing from the test package.
"""

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from api.config import settings

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "db" / "alembic.ini"


def alembic_config(url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def create_scratch_db(prefix: str = "maex_test", template: str | None = None) -> str:
    """New empty database, or a copy of `template` (URL of a migrated DB).

    The copy via TEMPLATE takes milliseconds, Alembic from 001 on almost half a
    second; that was around 90 % of the test time (CI analysis 03.10.2026).
    """
    base_url = make_url(settings.database_url)
    name = f"{prefix}_{uuid.uuid4().hex[:8]}"
    copy = f' TEMPLATE "{make_url(template).database}"' if template else ""
    admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"{copy}'))
    admin.dispose()
    # str(URL) masks the password as "***", hence render explicitly.
    return base_url.set(database=name).render_as_string(hide_password=False)


def migrate(url: str) -> None:
    command.upgrade(alembic_config(url), "head")


def drop_scratch_db(url: str) -> None:
    scratch = make_url(url)
    admin = create_engine(make_url(settings.database_url), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE "{scratch.database}" WITH (FORCE)'))
    admin.dispose()
