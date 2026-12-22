import logging
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from api.config import TOKEN_PLACEHOLDER, settings
from api.main import app

client = TestClient(app)
# The clock of the dispatcher heartbeat tests.
NOW = datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
# All a stranger learns from a 503 (#1322 A1).
DOWN = (503, {"status": "down"})


def causes(caplog) -> list[str]:
    """What the log says is wrong: the operator's only source of it."""
    return [
        r.extra["cause"]
        for r in caplog.records
        if r.levelno == logging.ERROR and r.getMessage().startswith("health: ")
    ]


def test_health_antwortet():
    r = client.get("/health")
    assert (r.status_code, r.json()) == (200, {"status": "ok"})


def test_tool_ohne_token_abgelehnt():
    r = client.post("/v1/tools/ping")
    body = r.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "invalid_input"


def test_tool_mit_token():
    r = client.post(
        "/v1/tools/ping",
        headers={"Authorization": f"Bearer {settings.agent_api_token}"},
    )
    body = r.json()
    assert body["ok"] is True
    assert body["data"]["pong"] is True
    assert "say" in body


@pytest.mark.parametrize("header", ["Bearer ", "Bearer", ""])
def test_an_empty_token_opens_nothing(monkeypatch, header):
    """`AGENT_API_TOKEN=` in the environment: the expected header would be
    "Bearer " with nothing behind it, which anyone can send."""
    monkeypatch.setattr(settings, "agent_api_token", "")
    r = client.post("/v1/tools/ping", headers={"Authorization": header})
    assert r.status_code == 401


def test_the_token_is_compared_in_full():
    """A prefix of the right token is not the token."""
    r = client.post(
        "/v1/tools/ping",
        headers={"Authorization": f"Bearer {settings.agent_api_token[:-1]}"},
    )
    assert r.status_code == 401


@pytest.mark.parametrize("env", ["prod", "production"])
@pytest.mark.parametrize(
    "token",
    [
        TOKEN_PLACEHOLDER,
        "short",
        " " * 32,
        " " * 12 + TOKEN_PLACEHOLDER,
        TOKEN_PLACEHOLDER + " " * 12,
        "k" * 16 + " " + "k" * 16,
    ],
)
def test_production_auth_rejects_an_invalid_token_even_if_settings_were_bypassed(
    monkeypatch, env, token
):
    """A later settings mutation must not reopen the shared authentication gate."""
    monkeypatch.setattr(settings, "env", env)
    monkeypatch.setattr(settings, "agent_api_token", token)
    r = client.post("/v1/tools/ping", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    assert r.json()["ok"] is False


@pytest.mark.parametrize("env", ["prod", "production"])
def test_production_auth_accepts_the_complete_valid_token(
    monkeypatch, env, heartbeat_health
):
    # /health in production reads the dispatcher's last pass too.
    heartbeat_health(timedelta(0))
    token = "k" * 32
    monkeypatch.setattr(settings, "env", env)
    monkeypatch.setattr(settings, "agent_api_token", token)
    assert (
        client.post(
            "/v1/tools/ping", headers={"Authorization": f"Bearer {token}"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/v1/tools/ping", headers={"Authorization": f"Bearer {token[:-1]}"}
        ).status_code
        == 401
    )
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_the_api_description_is_served_in_development_only(path):
    """The schema lists every path, the kitchen bridge included. The suite runs
    with ENV=test, so the routes must be gone here as they are in production."""
    assert settings.env != "dev"
    assert client.get(path).status_code == 404


def test_health_is_down_without_its_database(caplog):
    """The uptime check and the container's healthcheck read /health, and only
    it would see a dead customer database: a constant "ok" alarmed nobody
    (#1130 finding 19, docs/02 section 5)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from api.main import health_db

    dead = create_engine(
        "postgresql+psycopg://maex:maex@127.0.0.1:9/maex",
        connect_args={"connect_timeout": 1},
    )

    def no_database():
        with Session(dead) as session:
            yield session

    app.dependency_overrides[health_db] = no_database
    try:
        r = client.get("/health")
    finally:
        app.dependency_overrides.pop(health_db)
        dead.dispose()

    assert (r.status_code, r.json()) == DOWN
    assert causes(caplog) == ["database_down"]


def test_health_asks_the_database_once_in_a_few_seconds(monkeypatch):
    """#1158 A1: /health is public, so each anonymous request cost a database
    round trip. The probe's answer holds `HEALTH_PROBE_SECONDS`, then the next
    request asks again; what /health says is unchanged."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import Session

    import api.main as main
    from api.config import settings as config

    probes = []
    own = create_engine(config.database_url)
    event.listen(own, "before_cursor_execute", lambda *args: probes.append(1))
    clock = [1000.0]
    monkeypatch.setattr(main, "monotonic", lambda: clock[0])

    def own_database():
        with Session(own) as session:
            yield session

    app.dependency_overrides[main.health_db] = own_database
    try:
        first, second = client.get("/health"), client.get("/health")
        clock[0] += main.HEALTH_PROBE_SECONDS
        third = client.get("/health")
    finally:
        app.dependency_overrides.pop(main.health_db)
        own.dispose()

    assert [r.status_code for r in (first, second, third)] == [200, 200, 200]
    assert first.json() == second.json() == {"status": "ok"}
    assert len(probes) == 2


def test_a_running_probe_leaves_the_others_the_last_answer(monkeypatch):
    """#1158 A1: while one probe runs (a stalled database holds it up to 2 s),
    the other requests answer with the last result, a "down" too, instead of
    each waiting on a probe of its own; once it is free the next one asks."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import Session

    import api.main as main
    from api.config import settings as config

    probes = []
    own = create_engine(config.database_url)
    event.listen(own, "before_cursor_execute", lambda *args: probes.append(1))
    monkeypatch.setattr(main, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(main, "_health_seen", [(own, 0.0, False)])

    def own_database():
        with Session(own) as session:
            yield session

    app.dependency_overrides[main.health_db] = own_database
    main._health_probing.acquire()
    try:
        held = client.get("/health")
        main._health_probing.release()
        fresh = client.get("/health")
    finally:
        if main._health_probing.locked():
            main._health_probing.release()
        app.dependency_overrides.pop(main.health_db)
        own.dispose()

    assert (held.status_code, held.json()) == DOWN
    assert fresh.status_code == 200
    assert len(probes) == 1


def test_with_no_answer_yet_a_request_never_waits_on_a_running_probe(monkeypatch):
    """Deep review of #1158: queueing behind the lock with no result to answer
    with made the n-th request at a start with the database down wait n probes."""
    import api.main as main

    monkeypatch.setattr(main, "_health_seen", [])
    main._health_probing.acquire()
    try:
        r = client.get("/health")
    finally:
        main._health_probing.release()

    assert r.status_code == 200
    assert main._health_seen == []


@pytest.fixture
def heartbeat_health(migrated_db_url, monkeypatch):
    """/health on a migrated database, with the probe cache emptied, the API
    started an hour ago and the clock at NOW. Yields a setter for the
    monitor's last pass (None: never)."""
    from sqlalchemy import create_engine, delete
    from sqlalchemy.orm import Session

    import api.main as main
    from api.jobs import monitor
    from api.models import JobHeartbeat

    now = NOW
    engine = create_engine(migrated_db_url)
    monkeypatch.setattr(main, "_health_seen", [])
    monkeypatch.setattr(main, "_started", now - timedelta(hours=1))
    monkeypatch.setattr(main, "utcnow", lambda: now)

    def own_database():
        with Session(engine) as session:
            yield session

    def last_pass(ago: timedelta | None) -> None:
        with Session(engine) as session:
            session.execute(delete(JobHeartbeat))
            if ago is not None:
                monitor.note_pass(session, now - ago)
            session.commit()

    app.dependency_overrides[main.health_db] = own_database
    try:
        yield last_pass
    finally:
        app.dependency_overrides.pop(main.health_db)
        engine.dispose()


@pytest.mark.parametrize("ago", [None, 16, 60 * 24])
def test_health_is_down_while_the_dispatcher_is_silent(
    heartbeat_health, monkeypatch, caplog, ago
):
    """Repo audit of 13.12.2026, infra-1: a dispatcher that crash-loops or hangs
    takes the operator's alarms with it, so /health is the only one left to
    tell. No monitor pass for three intervals is a 503."""
    heartbeat_health(None if ago is None else timedelta(minutes=ago))
    monkeypatch.setattr(settings, "env", "prod")
    r = client.get("/health")
    assert (r.status_code, r.json()) == DOWN
    assert causes(caplog) == ["dispatcher_silent"]


def test_health_is_up_with_a_recent_monitor_pass(heartbeat_health, monkeypatch):
    heartbeat_health(timedelta(minutes=14))
    monkeypatch.setattr(settings, "env", "prod")
    r = client.get("/health")
    assert (r.status_code, r.json()) == (200, {"status": "ok"})


def test_a_fresh_api_gives_the_dispatcher_its_first_pass(heartbeat_health, monkeypatch):
    """After `up` the API answers before the dispatcher's first pass, and an old
    pass from before a stop says nothing: the clock starts with the API."""
    import api.main as main

    heartbeat_health(timedelta(days=2))
    monkeypatch.setattr(settings, "env", "prod")
    monkeypatch.setattr(main, "_started", NOW - timedelta(minutes=14))
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("env", ["dev", "test"])
def test_dev_and_test_run_without_a_dispatcher(heartbeat_health, monkeypatch, env):
    heartbeat_health(None)
    monkeypatch.setattr(settings, "env", env)
    assert client.get("/health").status_code == 200


def test_a_heartbeat_that_cannot_be_read_is_no_dead_database(
    heartbeat_health, migrated_db_url, monkeypatch, caplog
):
    """#1273: the database answers, only the heartbeat table is missing (a late
    migration, a restore from before 049). `database_down` would send the
    operator to pause the AI and restore a backup."""
    from sqlalchemy import create_engine, text

    engine = create_engine(migrated_db_url)
    with engine.begin() as connection:
        connection.execute(text("drop table job_heartbeats"))
    engine.dispose()
    monkeypatch.setattr(settings, "env", "prod")

    r = client.get("/health")

    assert (r.status_code, r.json()) == DOWN
    assert causes(caplog) == ["schema_behind"]


def test_a_heartbeat_read_that_fails_otherwise_stays_database_down(
    heartbeat_health, monkeypatch, caplog
):
    """#1273: only an undefined table or column means the schema is behind; a
    timeout or a lost connection after a good `select 1` is no migration."""
    from sqlalchemy.exc import OperationalError

    from api.jobs import monitor

    def timeout(*_args):
        raise OperationalError("select", {}, Exception("statement timeout"))

    monkeypatch.setattr(settings, "env", "prod")
    monkeypatch.setattr(monitor, "silent", timeout)

    r = client.get("/health")

    assert (r.status_code, r.json()) == DOWN
    assert causes(caplog) == ["database_down"]


def test_a_heartbeat_read_refused_by_a_grant_stays_database_down(
    heartbeat_health, monkeypatch, caplog
):
    """#1287 review: a missing grant (42501) is SQLSTATE class 42 as well, but
    no migration helps it: only 42P01 and 42703 say the schema is behind."""
    from sqlalchemy.exc import ProgrammingError

    from api.jobs import monitor

    class Refused(Exception):
        sqlstate = "42501"

    def refused(*_args):
        raise ProgrammingError("select", {}, Refused("permission denied"))

    monkeypatch.setattr(settings, "env", "prod")
    monkeypatch.setattr(monitor, "silent", refused)

    r = client.get("/health")

    assert (r.status_code, r.json()) == DOWN
    assert causes(caplog) == ["database_down"]
