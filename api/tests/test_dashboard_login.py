"""The operator login (#571, docs/23 §5): password plus a second factor, the
same answer to every wrong input, waits after failures, sessions, CSRF, the
proxy check and the break-glass command, against a scratch operator database."""

import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

from api.dashboard import access, cli, totp
from api.dashboard import app as web
from api.dashboard.config import DashboardSettings, settings
from api.dashboard.db import get_db
from api.dashboard.models import (
    OperatorAccount,
    OperatorAudit,
    OperatorLoginFailure,
    OperatorSession,
)
from api.domain.access.hashing import token_hash
from evals.scratch_db import create_scratch_db, drop_scratch_db

ROOT = Path(__file__).resolve().parents[2]
INI = ROOT / "db" / "dashboard" / "alembic.ini"
PASSWORD = "lange-geheime-phrase"
START = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
ORIGIN = "https://ops.example.com"
TABLES = {
    "operator_pushes",
    "operator_accounts",
    "operator_recovery_codes",
    "operator_sessions",
    "operator_devices",
    "operator_login_failures",
    "operator_audit",
    "operator_customers",
    "operator_passkeys",
    "operator_challenges",
}


def _config(url: str) -> Config:
    cfg = Config(str(INI))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


@pytest.fixture
def operator_url():
    url = create_scratch_db(prefix="maex_ops")
    try:
        yield url
    finally:
        drop_scratch_db(url)


@pytest.fixture
def sessions(operator_url):
    command.upgrade(_config(operator_url), "head")
    engine = create_engine(operator_url)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    engine.dispose()


class Clock:
    def __init__(self) -> None:
        self.at = START

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
def clock(monkeypatch):
    moving = Clock()
    monkeypatch.setattr(web, "now", moving)
    return moving


@pytest.fixture
def client(sessions, clock):
    def db():
        session = sessions()
        try:
            yield session
        finally:
            session.close()

    web.app.dependency_overrides[get_db] = db
    yield TestClient(web.app)
    web.app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def factors(sessions):
    with sessions() as db:
        return access.create_account(db, "Maxi", PASSWORD)


def _code(secret: str, at: datetime) -> str:
    return totp.code_at(secret, int(at.timestamp()) // totp.STEP_SECONDS)


def _wrong(secret: str, at: datetime) -> str:
    """A six-digit code none of the three accepted steps has."""
    step = int(at.timestamp()) // totp.STEP_SECONDS
    taken = {totp.code_at(secret, near) for near in (step - 1, step, step + 1)}
    return next(
        code for code in ("000000", "000001", "000002", "000003") if code not in taken
    )


def _sign_in(client, code: str, name: str = "maxi", password: str = PASSWORD):
    client.get("/login")
    return client.post(
        "/login",
        data={
            "name": name,
            "password": password,
            "code": code,
            "csrf_token": client.cookies.get("ops_csrf", ""),
        },
        follow_redirects=False,
    )


def _actions(sessions) -> list[str]:
    with sessions() as db:
        return list(db.scalars(select(OperatorAudit.action).order_by(OperatorAudit.id)))


def test_password_and_totp_open_the_dashboard(client, factors, clock, sessions):
    answer = _sign_in(client, _code(factors.totp_secret, clock.at), name=" Maxi ")
    assert answer.status_code == 303 and answer.headers["location"] == "/"
    assert "HttpOnly" in answer.headers["set-cookie"]
    page = client.get("/")
    assert page.status_code == 200
    assert '<span class="muted">maxi</span>' in page.text
    assert "10 recovery codes left" in page.text
    assert "No customer yet." in page.text
    assert _actions(sessions)[-1] == "operator.signed_in"


@pytest.mark.parametrize(
    "name, password, code",
    [
        ("nobody", PASSWORD, "right"),
        ("maxi", "falsches-passwort", "right"),
        ("maxi", PASSWORD, "wrong"),
        ("maxi", PASSWORD, ""),
        ("maxi", PASSWORD, "aaaa-bbbb-cccc-dddd"),
    ],
)
def test_every_wrong_input_gets_the_same_answer(
    client, factors, clock, name, password, code
):
    if code == "right":
        code = _code(factors.totp_secret, clock.at)
    elif code == "wrong":
        code = _wrong(factors.totp_secret, clock.at)
    answer = _sign_in(client, code, name=name, password=password)
    assert answer.status_code == 401
    assert str(web.FAILED) in answer.text
    assert "ops_session" not in answer.cookies
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"


@pytest.mark.parametrize(
    "secret",
    [
        # 000000 is the code of the step before START (Codex on #619).
        "AAAAAAAAAAAAAAAAAAAAAAAAAAABA5XX",
        # 000000 is the code of START itself.
        "AAAAAAAAAAAAAAAAAAAAAAAAAAAAF4PD",
    ],
)
def test_a_wrong_code_is_wrong_for_every_secret_and_000000_can_be_right(
    client, sessions, clock, monkeypatch, secret
):
    monkeypatch.setattr(totp, "new_secret", lambda: secret)
    with sessions() as db:
        access.create_account(db, "maxi", PASSWORD)
    assert _wrong(secret, clock.at) != "000000"
    assert _sign_in(client, _wrong(secret, clock.at)).status_code == 401
    assert _sign_in(client, "000000").status_code == 303


def test_a_right_password_with_a_wrong_factor_is_audited_as_such(
    client, factors, sessions
):
    _sign_in(client, "abcdef")
    _sign_in(client, "123456", password="falsch-falsch-falsch")
    _sign_in(client, "123456", name="nobody")
    with sessions() as db:
        rows = db.scalars(
            select(OperatorAudit).where(
                OperatorAudit.action == "operator.sign_in_failed"
            )
        ).all()
    # The unknown name leaves nothing in the audit.
    assert [row.detail["reason"] for row in rows] == ["factor", "password"]
    assert all(row.detail["account"] == "maxi" for row in rows)


def test_a_totp_code_opens_once(client, factors, clock):
    code = _code(factors.totp_secret, clock.at)
    assert _sign_in(client, code).status_code == 303
    client.cookies.clear()
    assert _sign_in(client, code).status_code == 401
    # The next step's code still opens.
    clock.at += timedelta(seconds=totp.STEP_SECONDS)
    assert _sign_in(client, _code(factors.totp_secret, clock.at)).status_code == 303


def test_a_recovery_code_opens_once_and_is_audited(client, factors, sessions):
    first = factors.recovery_codes[0]
    assert _sign_in(client, first.upper().replace("-", " ")).status_code == 303
    assert "9 recovery codes left" in client.get("/").text
    assert "operator.recovery_code_used" in _actions(sessions)
    client.cookies.clear()
    assert _sign_in(client, first).status_code == 401


def test_few_recovery_codes_left_are_shown_as_a_warning(client, factors):
    for used in factors.recovery_codes[:7]:
        client.cookies.clear()
        assert _sign_in(client, used).status_code == 303
    page = client.get("/").text
    assert "3 recovery codes left" in page and 'role="alert"' in page


def test_every_third_failure_brings_a_wait_even_for_the_right_input(
    client, factors, clock
):
    for _ in range(3):
        wrong = _wrong(factors.totp_secret, clock.at)
        assert _sign_in(client, wrong).status_code == 401
    right = _code(factors.totp_secret, clock.at)
    answer = _sign_in(client, right)
    assert answer.status_code == 401
    assert web.wait_message(1) in answer.text
    clock.at += timedelta(minutes=1, seconds=1)
    assert _sign_in(client, _code(factors.totp_secret, clock.at)).status_code == 303


def test_an_address_waits_on_its_own_and_is_forgotten_after_a_day(
    client, sessions, clock
):
    # Unknown names have no account count: only the address brings the wait.
    for name in ("anna", "bert", "carl"):
        assert _sign_in(client, "000001", name=name).status_code == 401
    assert web.wait_message(1) in _sign_in(client, "000001", name="dora").text
    with sessions() as db:
        db.add(
            OperatorLoginFailure(
                address="198.51.100.7", failures=2, last_failed_at=clock.at
            )
        )
        db.commit()
    clock.at += timedelta(days=1, minutes=1)
    _sign_in(client, "000001", name="emil")
    with sessions() as db:
        left = {
            row.address: row.failures
            for row in db.scalars(select(OperatorLoginFailure))
        }
    # The old address and the old names are gone; these start again from one.
    assert left == {"testclient": 1, f"name:{token_hash('emil')}": 1}


def test_ended_sessions_go_with_the_next_sign_in(client, factors, clock, sessions):
    _sign_in(client, _code(factors.totp_secret, clock.at))
    client.cookies.clear()
    clock.at += timedelta(minutes=31)
    _sign_in(client, _code(factors.totp_secret, clock.at))
    with sessions() as db:
        rows = db.scalars(select(OperatorSession)).all()
    assert len(rows) == 1 and rows[0].created_at == clock.at


def test_a_browser_that_signed_in_before_gets_past_the_account_wait(
    sessions, factors, clock
):
    with TestClient(web.app) as known, TestClient(web.app) as guesser:

        def db():
            session = sessions()
            try:
                yield session
            finally:
                session.close()

        web.app.dependency_overrides[get_db] = db
        try:
            assert (
                _sign_in(known, _code(factors.totp_secret, clock.at)).status_code == 303
            )
            known.post(
                "/logout",
                data={"csrf_token": known.cookies.get("ops_csrf", "")},
                follow_redirects=False,
            )
            for _ in range(3):
                _sign_in(guesser, "000001", password="falsch-falsch-falsch")
            assert web.wait_message(1) in _sign_in(guesser, "000001").text
            clock.at += timedelta(seconds=totp.STEP_SECONDS)
            # The device cookie of the earlier sign-in counts on its own.
            answer = _sign_in(known, _code(factors.totp_secret, clock.at))
            assert answer.status_code == 303
        finally:
            web.app.dependency_overrides.pop(get_db, None)


def test_the_session_ends_after_30_idle_minutes(client, factors, clock):
    _sign_in(client, _code(factors.totp_secret, clock.at))
    clock.at += timedelta(minutes=29)
    assert client.get("/").status_code == 200
    clock.at += timedelta(minutes=29)
    assert client.get("/").status_code == 200
    clock.at += timedelta(minutes=30)
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_the_session_ends_after_12_hours_however_busy(client, factors, clock):
    _sign_in(client, _code(factors.totp_secret, clock.at))
    for _ in range(12 * 3 - 1):
        clock.at += timedelta(minutes=20)
        assert client.get("/").status_code == 200
    clock.at += timedelta(minutes=20)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_a_new_sign_in_ends_the_session_the_browser_brought(client, factors, clock):
    _sign_in(client, _code(factors.totp_secret, clock.at))
    old = client.cookies.get("ops_session")
    clock.at += timedelta(seconds=totp.STEP_SECONDS)
    _sign_in(client, _code(factors.totp_secret, clock.at))
    assert client.cookies.get("ops_session") != old
    client.cookies.set("ops_session", old)
    assert client.get("/", follow_redirects=False).status_code == 303


def test_sign_out_ends_the_session(client, factors, clock, sessions):
    _sign_in(client, _code(factors.totp_secret, clock.at))
    token = client.cookies.get("ops_session")
    answer = client.post(
        "/logout",
        data={"csrf_token": client.cookies.get("ops_csrf", "")},
        follow_redirects=False,
    )
    assert answer.headers["location"] == "/login"
    client.cookies.set("ops_session", token)
    assert client.get("/", follow_redirects=False).status_code == 303
    assert _actions(sessions)[-1] == "operator.signed_out"


def test_a_post_without_the_page_token_or_from_another_site_is_refused(
    client, factors, clock
):
    client.get("/login")
    fields = {
        "name": "maxi",
        "password": PASSWORD,
        "code": _code(factors.totp_secret, clock.at),
    }
    assert client.post("/login", data=fields).status_code == 403
    token = client.cookies.get("ops_csrf", "")
    other = client.post(
        "/login",
        data={**fields, "csrf_token": token},
        headers={"Origin": "https://evil.example.com"},
    )
    assert other.status_code == 403
    assert client.post("/logout", data={"csrf_token": token}).status_code == 401


# What answers without a session: the sign-in and the health check, no more.
PUBLIC = {
    ("GET", "/health"),
    ("GET", "/login"),
    ("POST", "/login"),
    ("POST", "/login/passkey/options"),
    # The language switch changes nothing but the display language.
    ("POST", "/language"),
}


def _routes() -> list[tuple[str, str]]:
    found = set()
    for route in web.app.routes:
        if isinstance(route, APIRoute):
            path = re.sub(r"\{[^}]+\}", "x", route.path)
            found |= {(method, path) for method in route.methods or ()}
    return sorted(found)


def test_every_route_of_the_dashboard_refuses_without_a_session(client, factors):
    """#827 F10: the plan's gate asks for every route refused without a
    session, also a route added later. The list of public routes is fixed
    here: a new route is either behind the session or named above."""
    routes = _routes()
    assert set(routes) >= PUBLIC
    for cookies in ({}, {"ops_session": "forged"}):
        client.cookies.clear()
        client.cookies.update(cookies)
        for method, path in routes:
            if (method, path) in PUBLIC:
                continue
            answer = client.request(method, path, follow_redirects=False)
            if method == "GET" and answer.status_code == 303:
                assert answer.headers["location"] == "/login", path
            else:
                assert answer.status_code == 401, (method, path)
            assert "maxi" not in answer.text, path


def test_outside_dev_and_test_only_the_proxy_gets_in(
    client, factors, clock, monkeypatch, sessions
):
    secret = "p" * 40
    monkeypatch.setattr(settings, "env", "prod")
    monkeypatch.setattr(settings, "operator_proxy_secret", secret)
    assert client.get("/health").status_code == 200
    assert client.get("/login").status_code == 403
    wrong = {"X-Maex-Proxy-Secret": "q" * 40}
    assert client.get("/login", headers=wrong).status_code == 403
    proxy = {"X-Maex-Proxy-Secret": secret, "X-Forwarded-For": "1.2.3.4, 5.6.7.8"}
    # Over https, or the client would not send the Secure cookies back.
    browser = TestClient(web.app, base_url="https://testserver")
    page = browser.get("/login", headers=proxy)
    assert page.status_code == 200
    assert "__Host-ops_csrf" in page.headers["set-cookie"]
    assert "Secure" in page.headers["set-cookie"]
    answer = browser.post(
        "/login",
        data={
            "name": "maxi",
            "password": PASSWORD,
            "code": _code(factors.totp_secret, clock.at),
            "csrf_token": browser.cookies.get("__Host-ops_csrf", ""),
        },
        headers=proxy,
        follow_redirects=False,
    )
    assert answer.status_code == 303
    assert "__Host-ops_session" in answer.headers["set-cookie"]
    assert browser.get("/", headers=proxy).status_code == 200
    with sessions() as db:
        row = db.scalars(
            select(OperatorAudit).where(OperatorAudit.action == "operator.signed_in")
        ).one()
    # The last entry, the one Caddy added: the client cannot choose it.
    assert row.detail["address"] == "5.6.7.8"


# The push server of the operator stack and its user's token (#827 F3).
# The push server and the intake volume, which production needs as well.
PUSH = {
    "operator_push_url": "http://maex-ops-push-1/",
    "operator_push_token": "tk_" + "a" * 29,
    "operator_intake_dir": "/intakes",
}


def test_production_settings_need_a_strong_proxy_secret():
    for weak in ("", "short", "change_me_long_random", " " * 40):
        with pytest.raises(ValueError, match="OPERATOR_PROXY_SECRET"):
            DashboardSettings(
                env="prod", operator_proxy_secret=weak, operator_origin=ORIGIN
            )
    DashboardSettings(
        env="prod", operator_proxy_secret="x" * 40, operator_origin=ORIGIN, **PUSH
    )
    DashboardSettings(env="dev", operator_proxy_secret="")


def test_production_settings_need_the_origin_of_the_dashboard():
    """A passkey is bound to it, so it is never a default and never read from a
    request (docs/23 §5)."""
    secret = {"env": "prod", "operator_proxy_secret": "x" * 40}
    with pytest.raises(ValueError, match="OPERATOR_ORIGIN is missing"):
        DashboardSettings(**secret)
    for wrong in (
        "",
        "ops.example.com",
        "http://ops.example.com",
        "https://ops.example.com/",
        "https://ops.example.com/login",
        "https://OPS.example.com",
        "https://user@ops.example.com",
        "https://ops.example.com:port",
        "https://",
        # A browser writes the origin without the default port, and the passkey
        # library compares it as it is (#816).
        "https://ops.example.com:443",
    ):
        with pytest.raises(ValueError, match="OPERATOR_ORIGIN"):
            DashboardSettings(**secret, operator_origin=wrong)
    there = DashboardSettings(
        **secret, operator_origin="https://ops.example.com:8443", **PUSH
    )
    assert there.relying_party_id == "ops.example.com"
    # Dev and test run over plain HTTP on localhost.
    assert DashboardSettings(env="dev").relying_party_id == "localhost"
    with pytest.raises(ValueError, match="OPERATOR_ORIGIN"):
        DashboardSettings(env="dev", operator_origin="ftp://localhost")
    with pytest.raises(ValueError, match="OPERATOR_ORIGIN"):
        DashboardSettings(env="dev", operator_origin="http://localhost:80")


def test_production_settings_need_the_push_server_and_its_token():
    """Without them the pushes would only wait in the database, and a takeover
    that adds a passkey would reach no phone (#827 F3)."""
    ready = {
        "env": "prod",
        "operator_proxy_secret": "x" * 40,
        "operator_origin": ORIGIN,
    }
    for wrong in (
        {},
        {**PUSH, "operator_push_url": ""},
        {**PUSH, "operator_push_token": ""},
        {**PUSH, "operator_push_token": "tk_short"},
        {**PUSH, "operator_push_token": "tk_" + "a" * 14 + " " + "a" * 14},
    ):
        with pytest.raises(ValueError, match="OPERATOR_PUSH"):
            DashboardSettings(**ready, **wrong)
    DashboardSettings(**ready, **PUSH)
    # Dev and test start without one; the pushes then wait.
    DashboardSettings(env="test")


def test_production_settings_need_an_absolute_intake_folder():
    """Relative or empty, the intake volume would be wherever the dashboard
    starts, and the pruner would sweep that folder (#572)."""
    ready = {
        "env": "prod",
        "operator_proxy_secret": "x" * 40,
        "operator_origin": ORIGIN,
        **PUSH,
    }
    for wrong in ("", "intakes", "./intakes", " /intakes"):
        with pytest.raises(ValueError, match="OPERATOR_INTAKE_DIR"):
            DashboardSettings(**{**ready, "operator_intake_dir": wrong})
    assert DashboardSettings(**ready).operator_intake_dir == "/intakes"
    assert DashboardSettings(env="dev").operator_intake_dir == "intakes"


def test_the_dashboard_never_builds_the_customer_settings():
    """The operator stack has no AGENT_API_TOKEN; importing api.config there
    would stop the start (docs/23 §5)."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", "/tmp"),
        "ENV": "prod",
        "OPERATOR_PROXY_SECRET": "z" * 40,
        "OPERATOR_ORIGIN": ORIGIN,
        "OPERATOR_PUSH_URL": PUSH["operator_push_url"],
        "OPERATOR_PUSH_TOKEN": PUSH["operator_push_token"],
        "OPERATOR_INTAKE_DIR": PUSH["operator_intake_dir"],
    }
    probe = (
        "import sys, api.dashboard.app, api.dashboard.cli;"
        "assert 'api.config' not in sys.modules, 'api.config imported';"
        "assert 'api.db' not in sys.modules, 'api.db imported'"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-2000:]


def test_cli_add_prints_the_factors_once_and_reset_replaces_them(
    sessions, monkeypatch, capsys, clock
):
    monkeypatch.setattr(cli, "SessionLocal", sessions)
    monkeypatch.setattr(cli, "getpass", lambda _prompt: PASSWORD)
    assert cli.main(["add", "maxi"]) == 0
    first = capsys.readouterr().out
    assert "otpauth://totp/Maex%20Operator:maxi?secret=" in first
    codes = [line.strip() for line in first.splitlines() if line.count("-") == 3]
    assert len(codes) == 10
    with sessions() as db:
        old_secret = db.scalars(select(OperatorAccount.totp_secret)).one()
    with TestClient(web.app) as browser:

        def db():
            session = sessions()
            try:
                yield session
            finally:
                session.close()

        web.app.dependency_overrides[get_db] = db
        try:
            assert _sign_in(browser, codes[0]).status_code == 303
            assert cli.main(["reset", "maxi"]) == 0
            second = capsys.readouterr().out
            # The reset ended the session and every old code.
            assert browser.get("/", follow_redirects=False).status_code == 303
            assert _sign_in(browser, codes[1]).status_code == 401
            with sessions() as session:
                secret = session.scalars(select(OperatorAccount.totp_secret)).one()
            assert secret != old_secret and secret in second
            clock.at += timedelta(seconds=totp.STEP_SECONDS)
            assert _sign_in(browser, _code(secret, clock.at)).status_code == 303
        finally:
            web.app.dependency_overrides.pop(get_db, None)
    assert _actions(sessions)[:3] == [
        "operator.account_created",
        "operator.recovery_code_used",
        "operator.signed_in",
    ]
    assert "operator.factors_reset" in _actions(sessions)


def test_cli_refuses_a_weak_password_a_taken_name_and_an_unknown_one(
    sessions, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "SessionLocal", sessions)
    for weak, says in (
        ("kurz", "12 to 128 characters"),
        ("x" * 129, "12 to 128 characters"),
        ("restaurant123", "too easy to guess"),
        ("abababababab", "too easy to guess"),
    ):
        monkeypatch.setattr(cli, "getpass", lambda _prompt, weak=weak: weak)
        assert cli.main(["add", "maxi"]) == 1
        assert says in capsys.readouterr().err
    monkeypatch.setattr(cli, "getpass", lambda _prompt: PASSWORD)
    assert cli.main(["add", "Maxi Muster"]) == 1
    assert "2 to 40 characters" in capsys.readouterr().err
    assert cli.main(["add", "maxi"]) == 0
    assert cli.main(["add", "MAXI"]) == 1
    assert "exists already" in capsys.readouterr().err
    assert cli.main(["reset", "nobody"]) == 1
    assert "No account named nobody" in capsys.readouterr().err
    answers = iter([PASSWORD, PASSWORD + "x"])
    monkeypatch.setattr(cli, "getpass", lambda _prompt: next(answers))
    assert cli.main(["reset", "maxi"]) == 1
    assert "differ" in capsys.readouterr().err


def test_the_operator_migration_goes_up_and_down(operator_url):
    cfg = _config(operator_url)
    command.upgrade(cfg, "head")
    engine = create_engine(operator_url)
    try:
        assert set(inspect(engine).get_table_names()) >= TABLES
        command.downgrade(cfg, "base")
        assert not TABLES & set(inspect(engine).get_table_names())
        command.upgrade(cfg, "head")
        assert set(inspect(engine).get_table_names()) >= TABLES
    finally:
        engine.dispose()


def test_the_models_match_the_migration(sessions, operator_url):
    """Alembic's own comparison: nothing in api/dashboard/models.py that the
    migration does not create, and the other way round."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from api.dashboard.models import Base

    engine = create_engine(operator_url)
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn, opts={"compare_type": True})
            assert compare_metadata(context, Base.metadata) == []
    finally:
        engine.dispose()


# --- #688: the wait and the audit tell nothing ---------------------------------


def _refusal(sessions, name, address, at, code="000001"):
    with sessions() as db:
        try:
            access.sign_in(db, name, PASSWORD + "x", code, address, at)
        except access.SignInRefused as refused:
            return refused.wait_minutes
    raise AssertionError("signed in")


@pytest.mark.parametrize("name", ["maxi", "nobody"])
def test_a_known_and_an_unknown_name_wait_alike(sessions, factors, clock, name):
    """#688: after three failures from one address, a known name waited on a
    second address while an unknown one did not, and the answer told them
    apart."""
    for _ in range(3):
        _refusal(sessions, name, "192.0.2.1", clock.at)
    assert _refusal(sessions, name, "192.0.2.2", clock.at) == 1


def test_one_form_sent_twice_is_audited_as_a_repeat(client, factors, clock, sessions):
    """#688: the second post of the code that had just signed in was audited
    as `factor`, which the runbook reads as a known password."""
    code = _code(factors.totp_secret, clock.at)
    assert _sign_in(client, code).status_code == 303
    client.cookies.clear()
    assert _sign_in(client, code).status_code == 401
    with sessions() as db:
        reasons = [
            row.detail["reason"]
            for row in db.scalars(
                select(OperatorAudit).where(
                    OperatorAudit.action == "operator.sign_in_failed"
                )
            )
        ]
    assert reasons == ["repeat"]


def test_a_wrong_code_after_a_sign_in_is_still_a_factor_failure(
    client, factors, clock, sessions
):
    assert _sign_in(client, _code(factors.totp_secret, clock.at)).status_code == 303
    client.cookies.clear()
    assert _sign_in(client, _wrong(factors.totp_secret, clock.at)).status_code == 401
    with sessions() as db:
        reasons = [
            row.detail["reason"]
            for row in db.scalars(
                select(OperatorAudit).where(
                    OperatorAudit.action == "operator.sign_in_failed"
                )
            )
        ]
    assert reasons == ["factor"]


def _failures(sessions) -> list[tuple[str, str]]:
    with sessions() as db:
        return [
            (row.detail["reason"], row.detail["address"])
            for row in db.scalars(
                select(OperatorAudit)
                .where(OperatorAudit.action == "operator.sign_in_failed")
                .order_by(OperatorAudit.id)
            )
        ]


def _replay(sessions, code: str, address: str, at: datetime) -> None:
    with sessions() as db, pytest.raises(access.SignInRefused):
        access.sign_in(db, "maxi", PASSWORD, code, address, at)


def test_the_code_just_used_sent_from_another_address_is_a_factor_alarm(
    sessions, factors, clock
):
    """Review #207: someone who knows the password and saw the code, racing
    the operator from elsewhere, was audited `repeat`, the label the runbook
    reads as a double tap, no alarm."""
    code = _code(factors.totp_secret, clock.at)
    with sessions() as db:
        assert access.sign_in(db, "maxi", PASSWORD, code, "198.51.100.7", clock.at)
    _replay(sessions, code, "203.0.113.9", clock.at)
    _replay(sessions, code, "198.51.100.7", clock.at)
    assert _failures(sessions) == [
        ("factor", "203.0.113.9"),
        ("repeat", "198.51.100.7"),
    ]


def test_a_recovery_sign_in_elsewhere_leaves_the_double_tap_a_repeat(
    sessions, factors, clock
):
    """Only the sign-in that used the code counts, not a later one with a
    recovery code, which leaves the TOTP step as it was."""
    code = _code(factors.totp_secret, clock.at)
    with sessions() as db:
        assert access.sign_in(db, "maxi", PASSWORD, code, "198.51.100.7", clock.at)
    with sessions() as db:
        assert access.sign_in(
            db, "maxi", PASSWORD, factors.recovery_codes[0], "203.0.113.9", clock.at
        )
    _replay(sessions, code, "198.51.100.7", clock.at)
    _replay(sessions, code, "203.0.113.9", clock.at)
    assert _failures(sessions) == [
        ("repeat", "198.51.100.7"),
        ("factor", "203.0.113.9"),
    ]


def test_a_code_used_from_another_address_is_no_repeat_of_an_earlier_sign_in(
    sessions, factors, clock
):
    """The address must be the one of the sign-in that used the code: an
    earlier sign-in of this address with another code makes no repeat."""
    with sessions() as db:
        first = _code(factors.totp_secret, clock.at)
        assert access.sign_in(db, "maxi", PASSWORD, first, "198.51.100.7", clock.at)
    later = clock.at + timedelta(seconds=totp.STEP_SECONDS)
    code = _code(factors.totp_secret, later)
    with sessions() as db:
        assert access.sign_in(db, "maxi", PASSWORD, code, "203.0.113.9", later)
    _replay(sessions, code, "198.51.100.7", later)
    assert _failures(sessions) == [("factor", "198.51.100.7")]


def test_a_step_up_code_replayed_at_the_sign_in_is_no_repeat(sessions, factors, clock):
    """A TOTP step-up also moves the account's step, so the code of the last
    TOTP sign-in is not always the one just used: a step-up code seen and
    sent to the sign-in, even from the sign-in's address, is no double tap."""
    address = "198.51.100.7"
    with sessions() as db:
        signed = access.sign_in(
            db,
            "maxi",
            PASSWORD,
            _code(factors.totp_secret, clock.at),
            address,
            clock.at,
        )
    later = clock.at + timedelta(seconds=totp.STEP_SECONDS)
    code = _code(factors.totp_secret, later)
    with sessions() as db:
        operator = access.resolve(db, signed.token, later)
        assert operator is not None
        access.step_up(db, operator, code, address, later)
    _replay(sessions, code, address, later)
    assert _failures(sessions) == [("factor", address)]


@pytest.mark.parametrize(
    ("signed_from", "replayed_from", "reason"),
    [
        ("2001:db8::7", "2001:db8::7", "repeat"),
        # Compared as sent, never widened: the safe side is the alarm.
        ("198.51.100.7", "::ffff:198.51.100.7", "factor"),
        # Another host of the same /64, which the counters take as one (#888 S11).
        ("2001:db8::7", "2001:db8::8", "factor"),
        # No address known on either post says nothing about the device.
        ("", "", "factor"),
    ],
)
def test_the_repeat_address_is_compared_exactly_and_never_empty(
    sessions, factors, clock, signed_from, replayed_from, reason
):
    code = _code(factors.totp_secret, clock.at)
    with sessions() as db:
        assert access.sign_in(db, "maxi", PASSWORD, code, signed_from, clock.at)
    _replay(sessions, code, replayed_from, clock.at)
    assert _failures(sessions) == [(reason, replayed_from)]


def test_the_code_sent_again_after_the_window_is_a_factor_failure(
    sessions, factors, clock
):
    code = _code(factors.totp_secret, clock.at)
    with sessions() as db:
        assert access.sign_in(db, "maxi", PASSWORD, code, "198.51.100.7", clock.at)
    late = clock.at + access.REPEAT_WINDOW + timedelta(seconds=1)
    _replay(sessions, code, "198.51.100.7", late)
    assert _failures(sessions) == [("factor", "198.51.100.7")]


def test_an_oversized_unknown_name_is_refused_like_any_other(client, clock):
    """Codex PR #731: a name of kilobytes broke the index of its counter."""
    import secrets

    name = secrets.token_hex(4000)
    assert _sign_in(client, "000001", name=name).status_code == 401


def test_the_dashboard_keeps_the_client_address_as_caddy_sent_it(monkeypatch):
    """The audit names the client itself (the check of docs/13 §8 reads it) and a
    double tap is compared as sent; only the counters take an IPv6 client by its
    /64 (#888 S11, review of #946)."""
    from starlette.requests import Request

    monkeypatch.setattr(settings, "env", "prod")
    forwarded = [(b"x-forwarded-for", b"10.0.0.1, 2001:db8:0:7:1::5")]
    request = Request({"type": "http", "headers": forwarded, "client": ("10.9.0.2", 1)})
    assert web.client_address(request) == "2001:db8:0:7:1::5"


def test_made_up_names_from_one_64_meet_one_address_wait(sessions, clock):
    """#888 S11: each /128 of a /64 was an address of its own, so a spray of
    made-up names never met the per-address wait."""
    with sessions() as db:
        for host in (1, 2, 3):
            with pytest.raises(access.SignInRefused) as refused:
                access.sign_in(
                    db,
                    f"nobody{host}",
                    PASSWORD,
                    "000000",
                    f"2001:db8::{host}",
                    clock.at,
                )
            assert not refused.value.wait_minutes
        with pytest.raises(access.SignInRefused) as refused:
            access.sign_in(db, "nobody4", PASSWORD, "000000", "2001:db8::4", clock.at)
    assert refused.value.wait_minutes == 1


def _spray(db, at: datetime, first: int, count: int, block: str = "2001:db8:1"):
    """Made-up names, each from a /64 of its own in one /48 (#962); the waits
    the posts met."""
    waits = []
    for n in range(first, first + count):
        with pytest.raises(access.SignInRefused) as refused:
            access.sign_in(
                db, f"nobody{n}", PASSWORD, "000000", f"{block}:{n:x}::1", at
            )
        waits.append(refused.value.wait_minutes)
    return waits


def test_made_up_names_from_one_48_meet_one_block_wait(sessions, clock):
    """#962: every /64 of a /48 had a fresh count, so a spray from 65,536 of
    them never met a wait. The block counts too, with a wait every
    BLOCK_WAIT_EVERY failures; another /48 and an IPv4 client are not held."""
    every = access.BLOCK_WAIT_EVERY
    with sessions() as db:
        assert _spray(db, clock.at, 0, every) == [None] * every
        assert _spray(db, clock.at, every, 1) == [1]
        assert _spray(db, clock.at, every, 1, block="2001:db8:2") == [None]
        with pytest.raises(access.SignInRefused) as refused:
            access.sign_in(db, "nobody", PASSWORD, "000000", "192.0.2.7", clock.at)
        assert refused.value.wait_minutes is None


def test_a_spray_from_one_48_is_bounded_in_hash_runs(sessions, clock, monkeypatch):
    """#962 done criterion: a sustained spray of made-up names from one /48,
    200 posts a minute for 20 minutes, reaches the hash only at the block's
    pace: BLOCK_WAIT_EVERY runs, then waits of 1, 2, 3, 4, 5, 5 minutes."""
    runs = []

    def counted(secret, stored):
        runs.append(stored)
        return False

    monkeypatch.setattr(access, "verify_secret", counted)
    with sessions() as db:
        for minute in range(20):
            _spray(db, START + timedelta(minutes=minute), minute * 200, 200)
    assert len(runs) == 6 * access.BLOCK_WAIT_EVERY


def test_the_operator_signs_in_during_a_block_wait(sessions, clock, factors):
    """#962: the operator's own browser, known by its device cookie, counts on
    that device alone, so a spray that holds its /48 does not keep it out."""
    home = "2001:db8:1:ffff::1"
    with sessions() as db:
        first = access.sign_in(
            db, "maxi", PASSWORD, _code(factors.totp_secret, START), home, START
        )
        later = START + timedelta(seconds=90)
        _spray(db, later, 0, access.BLOCK_WAIT_EVERY + 1)
        with pytest.raises(access.SignInRefused) as refused:
            access.sign_in(db, "maxi", PASSWORD, "000000", home, later)
        assert refused.value.wait_minutes == 1
        signed = access.sign_in(
            db,
            "maxi",
            PASSWORD,
            _code(factors.totp_secret, later),
            home,
            later,
            device_token=first.device_token,
        )
    assert signed.token


def test_a_right_sign_in_takes_the_block_count_back(sessions, clock, factors):
    """#962: as with the address, a sign-in that succeeds forgets the failures
    of its /48, or the operator's own typos would add up there all day."""
    with sessions() as db:
        _spray(db, START, 0, access.BLOCK_WAIT_EVERY - 1)
        access.sign_in(
            db,
            "maxi",
            PASSWORD,
            _code(factors.totp_secret, START),
            "2001:db8:1:ffff::1",
            START,
        )
        assert db.get(OperatorLoginFailure, "2001:db8:1::/48") is None


def test_the_failures_of_addresses_are_pruned_by_an_index(operator_url):
    """#888 S11: every attempt prunes the table by `last_failed_at`; without an
    index that is a scan of every sprayed name and address."""
    cfg = _config(operator_url)
    command.upgrade(cfg, "head")
    engine = create_engine(operator_url)

    def indexed() -> bool:
        found = inspect(engine).get_indexes("operator_login_failures")
        return any(index["column_names"] == ["last_failed_at"] for index in found)

    try:
        assert indexed()
        command.downgrade(cfg, "op006")
        assert not indexed()
        command.upgrade(cfg, "head")
        assert indexed()
    finally:
        engine.dispose()


@pytest.mark.parametrize("path", ["//[", "http://[", "/\t/[", "//evil.example"])
def test_a_step_up_leads_back_home_from_a_malformed_address(path):
    """`urlparse` raises on an open bracket in the host: a 500 (#1322 G1)."""
    assert web._local(path) == web.HOME
    assert web._local("/customers/alpha") == "/customers/alpha"
