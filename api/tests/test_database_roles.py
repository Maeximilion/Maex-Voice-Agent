"""The application does not run as a Postgres superuser on the server (#252).

Two halves that need no shell: the API refuses to start as a superuser outside
dev and test, and the Compose files keep the owner's credentials out of the
containers that run the application. The role itself is set up by
`scripts/db_role.sh` (test_scripts_db_role.py).
"""

import logging
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from api.config import settings
from api.core.database_role import refuse_a_superuser_role
from api.dashboard import app as dashboard
from api.dashboard.config import settings as dashboard_settings
from api.main import app
from api.tests.test_compose_ports import BASE, PROD, _load, _services
from api.tests.test_deploy_exposure import OWN_CODE

OWNER_ONLY = ("POSTGRES_PASSWORD", "OWNER_DATABASE_URL", "BACKUP_DATABASE_URL")


@pytest.fixture
def superuser():
    """The connection the suite itself uses; it creates databases, so it is one."""
    engine = create_engine(settings.database_url, poolclass=NullPool)
    with engine.connect() as conn:
        if not conn.scalar(text("select current_setting('is_superuser')::bool")):
            pytest.skip("DATABASE_URL of this run is no superuser")
    yield engine
    engine.dispose()


@pytest.fixture
def plain_role(superuser):
    """A role that can log in and nothing more, as scripts/db_role.sh leaves it."""
    name = f"plain_{uuid.uuid4().hex[:10]}"
    with superuser.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(f"create role \"{name}\" login password 'plain-secret'"))
    url = make_url(settings.database_url).set(username=name, password="plain-secret")
    engine = create_engine(url, poolclass=NullPool)
    yield engine
    engine.dispose()
    with superuser.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(f'drop role "{name}"'))


def test_a_superuser_is_refused_on_the_server(superuser):
    with pytest.raises(RuntimeError, match="superuser") as refused:
        refuse_a_superuser_role("prod", superuser)

    # The message ends up in a log and names the way out.
    assert "scripts/db_role.sh" in str(refused.value)


@pytest.mark.parametrize("env", ["produktion", "staging", ""])
def test_every_env_but_dev_and_test_counts_as_the_server(superuser, env):
    with pytest.raises(RuntimeError):
        refuse_a_superuser_role(env, superuser)


@pytest.mark.parametrize("env", ["dev", "test"])
def test_the_workbench_keeps_its_single_user(superuser, env):
    refuse_a_superuser_role(env, superuser)


def test_a_role_of_its_own_starts(plain_role):
    refuse_a_superuser_role("prod", plain_role)


def test_a_superuser_that_only_puts_on_a_plain_role_is_refused(plain_role):
    """`options=-c role=...` in the URL: the session starts as the plain role and
    can go back to the superuser it logged in as (Codex, PR #281)."""
    disguised = create_engine(
        settings.database_url,
        poolclass=NullPool,
        connect_args={"options": f"-c role={plain_role.url.username}"},
    )
    try:
        with disguised.connect() as conn:
            assert conn.scalar(text("select current_user")) == plain_role.url.username

        with pytest.raises(RuntimeError, match="superuser"):
            refuse_a_superuser_role("prod", disguised)
    finally:
        disguised.dispose()


def test_a_database_that_does_not_answer_does_not_stop_the_start(caplog):
    nowhere = make_url(settings.database_url).set(port=1)
    engine = create_engine(
        nowhere, poolclass=NullPool, connect_args={"connect_timeout": 2}
    )

    with caplog.at_level(logging.WARNING, logger="api.core.database_role"):
        refuse_a_superuser_role("prod", engine)

    assert "could not be checked" in caplog.text


def _late(url):
    """An engine whose database does not answer at its first connection, then
    does: the start of a process whose database comes up after it."""
    tries = []

    def connect():
        tries.append(1)
        if len(tries) == 1:
            raise psycopg.OperationalError("the database is not up yet")
        return psycopg.connect(url.set(drivername="postgresql").render_as_string(False))

    return create_engine("postgresql+psycopg://", poolclass=NullPool, creator=connect)


def test_a_superuser_is_refused_once_the_database_answers(superuser, caplog):
    """#888 C3: before, the warning at start was the end of the check, and the
    process then ran as a superuser."""
    engine = _late(superuser.url)
    with caplog.at_level(logging.WARNING, logger="api.core.database_role"):
        refuse_a_superuser_role("prod", engine)
    assert "could not be checked" in caplog.text

    # Every connection is refused, not only the first one.
    for _ in range(2):
        with pytest.raises(RuntimeError, match="superuser"), engine.connect():
            pass
    engine.dispose()


def test_a_role_of_its_own_runs_once_the_database_answers(plain_role):
    engine = _late(plain_role.url)
    refuse_a_superuser_role("prod", engine)

    for _ in range(2):
        with engine.connect() as conn:
            assert conn.scalar(text("select 1")) == 1
    engine.dispose()


def test_the_api_runs_the_check_when_it_starts(monkeypatch, superuser):
    monkeypatch.setattr(settings, "env", "prod")

    with pytest.raises(RuntimeError, match="superuser"), TestClient(app):
        pass


def test_health_is_down_on_a_superuser_once_the_database_answers(
    monkeypatch, superuser
):
    """#1158 A2: /health has a pool of its own. A database that is down at the
    start and up afterwards left /health at 200 on a superuser's connection
    while every request of the tablet was refused."""
    from sqlalchemy.orm import sessionmaker

    import api.main as main

    requests, probes = _late(superuser.url), _late(superuser.url)
    monkeypatch.setattr(settings, "env", "prod")
    monkeypatch.setattr(main, "engine", requests)
    monkeypatch.setattr(main, "_health_sessions", sessionmaker(bind=probes))
    # Every request probes: the second answer must come from a second refused
    # connection, not from the cached first one (#1158 A1).
    monkeypatch.setattr(main, "HEALTH_PROBE_SECONDS", 0)
    try:
        with TestClient(app) as client:
            answers = [client.get("/health") for _ in range(2)]
    finally:
        requests.dispose()
        probes.dispose()

    assert [r.status_code for r in answers] == [503, 503]
    assert answers[-1].json()["status"] == "database_down"


def test_the_api_starts_as_before_on_the_workbench():
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


def test_the_owners_credentials_stay_out_of_the_applications_containers():
    """`env_file: .env` would hand a container every line of .env. The owner's
    password in the environment of the application would make its own role
    pointless: whoever reads the environment has the superuser."""
    base = _services(_load(BASE))
    production = _services(_load(PROD))
    for service in OWN_CODE:
        for file in (base, production):
            config = file.get(service, {})
            assert "env_file" not in config, f"{service} gets all of .env"
            for name in OWNER_ONLY:
                assert name not in (config.get("environment") or {}), service


def test_the_dashboard_refuses_a_superuser_at_its_start(monkeypatch, superuser):
    """#827 F5: the operator's tables hold every OPS_TOKEN and the TOTP secrets."""
    monkeypatch.setattr(dashboard_settings, "env", "prod")
    monkeypatch.setattr(dashboard, "engine", superuser)

    with (
        pytest.raises(RuntimeError, match=r"^OPERATOR_DATABASE_URL connects as"),
        TestClient(dashboard.app),
    ):
        pass


def test_the_dashboard_starts_with_a_role_of_its_own(monkeypatch, plain_role):
    monkeypatch.setattr(dashboard_settings, "env", "prod")
    monkeypatch.setattr(dashboard, "engine", plain_role)

    with TestClient(dashboard.app) as client:
        assert client.get("/health").status_code == 200
