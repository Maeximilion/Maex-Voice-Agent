import pytest
from fastapi.testclient import TestClient

from api.config import TOKEN_PLACEHOLDER, settings
from api.main import app

client = TestClient(app)


def test_health_antwortet():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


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
def test_production_auth_accepts_the_complete_valid_token(monkeypatch, env):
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


def test_health_is_down_without_its_database():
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

    assert r.status_code == 503
    assert r.json()["status"] == "database_down"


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
    assert first.json() == second.json() == {"status": "ok", "env": config.env}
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

    assert (held.status_code, held.json()["status"]) == (503, "database_down")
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
