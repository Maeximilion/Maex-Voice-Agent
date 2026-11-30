"""A model server of our own that sleeps when idle is woken at a call's start (#1105).

llama-server unloads its model after `--sleep-idle-seconds`; the first request
of the next call loads it for about 10 s, runs into the turn deadline of 10 s
and the call goes to the team. One small request in the background, while the
greeting plays, takes that load off the caller's first turn. Whatever becomes
of it, the call goes on as without it (CLAUDE.md §2 rule 5).
"""

import contextlib
import json
import logging
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import update

from api.agent import warm_up as warm_up_module
from api.agent.llm import ChatCompletionsLLM, LLMError, Usage
from api.agent.warm_up import ModelWarmUp, warm_up_from_settings
from api.config import Settings, settings
from api.models import ServiceConfig
from api.telephony import app as voice_app
from api.telephony.adapters.fake import FakeTelephony
from api.telephony.handler import SAY_OUTAGE
from api.tests.test_compose_ports import BASE, _load
from api.tests.test_telephony import (  # noqa: F401 - fixtures
    TEAM_PHONE,
    handler_for,
    session,
    set_mode,
    tenant,
    the_call,
)
from api.tests.test_telephony_voice import (  # noqa: F401 - fixtures
    its_database,
    startable,
)

AFTER = 540
GREETING_START = "Guten Tag, hier ist der KI-Assistent"


def answer(content: str = '{"say": "Gern."}', status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        json={
            "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 1},
        },
    )


class Server:
    """The model server: keeps each request, and holds it until it is let go."""

    def __init__(self, *, loading: bool = False, status: int = 200) -> None:
        self.requests: list[dict] = []
        self.timeouts: list[dict] = []
        self.threads: list[str] = []
        self.status = status
        self.error: Exception | None = None
        self.closed = 0
        self.asked = threading.Event()
        self.loaded = threading.Event()
        if not loading:
            self.loaded.set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        self.timeouts.append(request.extensions["timeout"])
        self.threads.append(threading.current_thread().name)
        self.asked.set()
        assert self.loaded.wait(10)
        if self.error is not None:
            raise self.error
        return answer(status=self.status)

    def client(self) -> ChatCompletionsLLM:
        server = self

        class Client(ChatCompletionsLLM):
            def close(self) -> None:
                server.closed += 1
                super().close()

        return Client(
            "http://model.test/v1",
            "test-model",
            transport=httpx.MockTransport(self),
        )


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def idle() -> None:
    """Waits until no warm-up runs any more."""
    end = time.monotonic() + 5
    while any(t.name == warm_up_module.THREAD_NAME for t in threading.enumerate()):
        assert time.monotonic() < end, "the warm-up never ended"
        time.sleep(0.005)


@pytest.fixture
def server():
    server = Server()
    yield server
    server.loaded.set()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def warm_up(server, clock):
    warm_up = ModelWarmUp(server.client, AFTER, clock=clock)
    yield warm_up
    server.loaded.set()
    idle()


# -- the request ----------------------------------------------------------------


def test_the_request_is_the_smallest_that_loads_the_model(server):
    """One token back, no system prompt, no menu, nothing of a caller."""
    server.client().warm_up(timeout=30.0)

    assert server.requests == [
        {
            "model": "test-model",
            "messages": [{"role": "user", "content": "Hallo"}],
            "max_tokens": 1,
            "temperature": 0,
        }
    ]
    assert set(server.timeouts[0].values()) == {30.0}


def test_the_request_is_no_part_of_a_calls_usage(server):
    client = server.client()

    client.warm_up(timeout=30.0)

    assert client.usage == Usage(model="test-model")


@pytest.mark.parametrize(
    "fault",
    [
        {"status": 503},
        {"error": httpx.ConnectError("refused")},
        {"error": httpx.ReadTimeout("too slow")},
    ],
)
def test_a_server_that_does_not_answer_is_a_model_error(server, fault):
    for name, value in fault.items():
        setattr(server, name, value)

    with pytest.raises(LLMError):
        server.client().warm_up(timeout=30.0)


# -- when it is sent ------------------------------------------------------------


def test_it_runs_beside_its_caller(server, warm_up):
    server.loaded.clear()

    warm_up.start()  # returns while the model loads

    assert server.asked.wait(5)
    assert server.threads == [warm_up_module.THREAD_NAME]
    assert server.closed == 0


def test_its_thread_never_holds_up_the_end_of_the_process(server, warm_up):
    server.loaded.clear()
    warm_up.start()
    assert server.asked.wait(5)

    [thread] = [
        t for t in threading.enumerate() if t.name == warm_up_module.THREAD_NAME
    ]

    assert thread.daemon


def test_several_calls_at_once_send_one(server, warm_up):
    server.loaded.clear()

    callers = [threading.Thread(target=warm_up.start) for _ in range(8)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join()
    server.loaded.set()
    idle()

    assert len(server.requests) == 1
    assert server.closed == 1


@pytest.mark.parametrize(
    ("seconds", "requests"), [(0, 1), (AFTER - 1, 1), (AFTER, 2), (AFTER * 9, 2)]
)
def test_a_model_warmed_up_within_the_last_minutes_is_left_alone(
    server, clock, warm_up, seconds, requests
):
    warm_up.start()
    idle()
    clock.now += seconds

    warm_up.start()
    idle()

    assert len(server.requests) == requests


@pytest.mark.parametrize(
    "said", ['{"say": "Gern."}', "no JSON at all"], ids=["turn", "outside the contract"]
)
def test_a_model_that_answered_a_call_is_left_alone(clock, said):
    """Also an answer the core cannot use: the model was loaded to give it."""
    sent: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return answer(said)

    warm_up = ModelWarmUp(
        lambda: ChatCompletionsLLM(
            "http://model.test/v1", "m", transport=httpx.MockTransport(respond)
        ),
        AFTER,
        clock=clock,
    )
    with contextlib.suppress(LLMError):
        warm_up.client().next_turn("system", {}, "Hallo")
    clock.now += AFTER - 1

    warm_up.start()
    idle()

    assert len(sent) == 1  # the call's own


@pytest.mark.parametrize(
    "fault", [{"status": 500}, {"error": httpx.ReadTimeout("slow")}]
)
def test_a_request_of_a_call_that_failed_proves_no_loaded_model(server, warm_up, fault):
    for name, value in fault.items():
        setattr(server, name, value)
    with pytest.raises(LLMError):
        warm_up.client().next_turn("system", {}, "Hallo")

    warm_up.start()
    idle()

    assert len(server.requests) == 2


def test_the_first_turn_sends_its_own_request_beside_a_running_one(server, warm_up):
    """It does not wait for the warm-up: the one slot of the server puts it
    behind the load anyway, and a warm-up that hangs must not hold it up."""
    server.loaded.clear()
    warm_up.start()
    assert server.asked.wait(5)
    said: list[str | None] = []

    def turn() -> None:
        said.append(warm_up.client().next_turn("system", {}, "Hallo", timeout=5).say)

    caller = threading.Thread(target=turn)
    caller.start()
    end = time.monotonic() + 5
    while len(server.requests) < 2:
        assert time.monotonic() < end, "the turn waits for the warm-up"
        time.sleep(0.005)
    assert not server.loaded.is_set()

    server.loaded.set()
    caller.join(5)
    assert said == ["Gern."]


# -- what becomes of it ----------------------------------------------------------


@pytest.mark.parametrize(
    "fault",
    [
        {"status": 503},
        {"error": httpx.ConnectError("refused")},
        {"error": RuntimeError("anything else")},
    ],
)
def test_a_failure_is_logged_once_and_the_next_call_tries_again(
    server, warm_up, caplog, fault
):
    for name, value in fault.items():
        setattr(server, name, value)
    with caplog.at_level(logging.INFO):
        warm_up.start()
        idle()

    [record] = [r for r in caplog.records if r.name == warm_up_module.__name__]
    assert record.levelno == logging.WARNING
    assert "warm-up failed" in record.getMessage()
    assert server.closed == 1

    server.status, server.error = 200, None
    warm_up.start()
    idle()
    assert len(server.requests) == 2


def test_a_client_that_cannot_be_built_is_a_failure_like_any_other(caplog):
    def broken() -> ChatCompletionsLLM:
        raise LLMError("LLM_BASE_URL and LLM_MODEL must be set to use a model")

    warm_up = ModelWarmUp(broken, AFTER)

    warm_up.start()
    idle()

    assert "warm-up failed" in caplog.text


def test_a_process_out_of_threads_takes_the_call_without_it(
    server, warm_up, monkeypatch, caplog
):
    def no_thread(self) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", no_thread)
        warm_up.start()

    assert "warm-up failed" in caplog.text
    warm_up.start()
    idle()
    assert len(server.requests) == 1


# -- whether there is one at all ----------------------------------------------------


@pytest.fixture
def own_server(monkeypatch):
    for name, value in {
        "llm_base_url": "http://host.docker.internal:8080/v1",
        "llm_model": "qwen3.6-35b-a3b",
        "llm_api_key": "",
        "llm_warm_up_after_seconds": AFTER,
    }.items():
        monkeypatch.setattr(settings, name, value)
    return monkeypatch


def test_it_is_off_until_the_setting_says_otherwise(own_server):
    assert Settings.model_fields["llm_warm_up_after_seconds"].default == 0
    assert warm_up_from_settings() is not None

    own_server.setattr(settings, "llm_warm_up_after_seconds", 0)

    assert warm_up_from_settings() is None


@pytest.mark.parametrize(
    ("name", "value"),
    [("llm_model", "claude-haiku-4-5"), ("llm_api_key", "a-key-of-a-hosted-model")],
)
def test_a_hosted_model_gets_no_request_outside_a_callers_turn(
    own_server, caplog, name, value
):
    """The setting may be left on when `.env` moves to a hosted model: a request
    there costs money and leaves the house (rule 6, docs/09)."""
    own_server.setattr(settings, name, value)

    with caplog.at_level(logging.WARNING):
        assert warm_up_from_settings() is None

    assert "no model warm-up" in caplog.text
    assert "a-key-of-a-hosted-model" not in caplog.text


def test_the_setting_reaches_the_service(own_server):
    """Named in `docker-compose.yml`, or the container never sees it."""
    environment = _load(BASE)["services"]["voice"]["environment"]
    assert "LLM_WARM_UP_AFTER_SECONDS" in environment


@pytest.mark.parametrize("value", ["-1", "1.5", "nan", "ja"])
def test_the_setting_is_whole_seconds(value, monkeypatch):
    monkeypatch.setenv("LLM_WARM_UP_AFTER_SECONDS", value)
    with pytest.raises(ValueError, match=r"(?i)llm_warm_up_after_seconds"):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("after", [0, AFTER])
def test_the_service_hands_it_to_the_line(
    its_database,  # noqa: F811
    after,
):
    """And every call's client reports its answers to it, so a call that
    follows another sends none."""
    its_database.setattr(settings, "llm_api_key", "")
    its_database.setattr(settings, "llm_warm_up_after_seconds", after)
    made: list[dict] = []

    def handler(port, **given):
        made.append(given)
        return SimpleNamespace(team_phone=lambda: TEAM_PHONE)

    its_database.setattr(voice_app, "CallHandler", handler)

    voice_app.voice_from_settings()

    [given] = made
    client = given["llm_factory"](None)
    client.close()
    if after:
        assert given["warm_up"].__func__ is ModelWarmUp.start
        assert client.on_answer == given["warm_up"].__self__.answered
    else:
        assert given["warm_up"] is None
        assert client.on_answer is None


# -- the call -----------------------------------------------------------------------


class Line(FakeTelephony):
    """What the line was told, next to what the model server was asked."""

    def __init__(self, server: Server) -> None:
        super().__init__()
        self.server = server
        self.asked_before_the_greeting: bool | None = None

    def say(self, session_id: str, text: str, interruptible: bool = False) -> None:
        if self.asked_before_the_greeting is None:
            # The thread is on its way, its request may still be a moment off.
            self.asked_before_the_greeting = self.server.asked.wait(2)
        super().say(session_id, text, interruptible)


def started(handler, port, sid: str = "s-1") -> str:
    port.open(sid, caller_id="+497215551234")
    handler.on_call_started(sid)
    return sid


def test_a_call_is_greeted_and_answered_while_the_model_still_loads(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
):
    server.loaded.clear()
    port = Line(server)
    handler = handler_for(session, tenant, port, warm_up=warm_up.start)

    sid = started(handler, port)

    assert port.asked_before_the_greeting
    assert port.says(sid)[0].startswith(GREETING_START)
    handler.on_user_turn(sid, "Ich haette gern einen Tisch morgen um 19 Uhr.")
    assert len(port.says(sid)) == 2 and not port.transfers(sid)
    # No statement of it, and none of the call's, is left open behind it.
    handler.on_call_ended(sid, caller_hung_up=True)
    assert not server.loaded.is_set()
    call = the_call(session, sid)
    assert call.outcome == "abandoned" and call.model is None
    assert call.cost_cents is None


def test_the_request_holds_no_database_session(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
):
    server.loaded.clear()
    opened: list[int] = []

    def sessions():
        opened.append(1)
        return session

    port = Line(server)
    handler = handler_for(
        session, tenant, port, warm_up=warm_up.start, session_factory=sessions
    )
    started(handler, port)

    assert server.asked.is_set() and opened == [1]


@pytest.mark.parametrize("fault", ["status", "error"])
def test_a_warm_up_that_fails_changes_nothing_on_the_call(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    fault,
):
    if fault == "status":
        server.status = 500
    else:
        server.error = httpx.ConnectError("refused")
    port = Line(server)
    handler = handler_for(session, tenant, port, warm_up=warm_up.start)

    sid = started(handler, port)
    idle()
    handler.on_user_turn(sid, "Ich haette gern einen Tisch morgen um 19 Uhr.")

    assert SAY_OUTAGE not in port.says(sid)
    assert not port.transfers(sid) and not port.hangups(sid)


def test_the_next_call_sends_none_once_the_model_has_answered(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
):
    port = Line(server)
    handler = handler_for(session, tenant, port, warm_up=warm_up.start)
    started(handler, port)
    idle()
    handler.on_call_ended("s-1", caller_hung_up=True)

    started(handler, port, "s-2")
    idle()

    assert len(server.requests) == 1


@pytest.mark.parametrize("mode", ["paused", "shadow"])
@pytest.mark.parametrize("recording", [False, True])
def test_a_call_the_team_takes_wakes_no_model(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    monkeypatch,
    mode,
    recording,
):
    monkeypatch.setattr(settings, "recording_enabled", recording)
    set_mode(session, tenant.id, mode)
    port = FakeTelephony()
    handler = handler_for(session, tenant, port, warm_up=warm_up.start)

    started(handler, port)
    idle()

    assert server.requests == []


def test_a_call_above_the_limit_wakes_no_model(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    clock,
    warm_up,
):
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant.id)
        .values(max_concurrent_calls=1)
    )
    session.commit()
    port = FakeTelephony()
    handler = handler_for(session, tenant, port, warm_up=warm_up.start)
    started(handler, port)
    idle()
    clock.now += AFTER  # a warm-up would be due again

    above = started(handler, port, "s-2")
    idle()

    assert port.transfers(above) == [TEAM_PHONE]
    assert len(server.requests) == 1


def test_a_caller_who_hung_up_before_the_call_was_open_wakes_no_model(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
):
    class Gone(FakeTelephony):
        def caller_id(self, session_id):
            handler.on_call_ended(session_id, caller_hung_up=True)
            return super().caller_id(session_id)

    port = Gone()
    handler = handler_for(session, tenant, port, warm_up=warm_up.start)

    started(handler, port)
    idle()

    assert server.requests == []


def test_a_call_whose_row_cannot_be_written_wakes_no_model(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
):
    class Broken(FakeTelephony):
        def caller_id(self, session_id):
            raise RuntimeError("the line broke")

    port = Broken()
    handler = handler_for(session, tenant, port, warm_up=warm_up.start)

    sid = started(handler, port)
    idle()

    assert port.transfers(sid) and server.requests == []


def test_the_recording_question_wakes_the_model_too(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    monkeypatch,
):
    monkeypatch.setattr(settings, "recording_enabled", True)
    port = Line(server)
    handler = handler_for(session, tenant, port, warm_up=warm_up.start)

    started(handler, port)

    assert port.asked_before_the_greeting
