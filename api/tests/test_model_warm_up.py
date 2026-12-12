"""A model server of our own that sleeps when idle is woken at a call's start (#1105).

llama-server unloads its model after `--sleep-idle-seconds`; the first request
of the next call loads it, runs into the turn deadline of 10 s and the call goes
to the team. One request in the background, sent while the call still rings,
starts that load; the call is answered once the model answered, at most
`RING_SECONDS` after it arrived (#1182). It is no part of the call (CLAUDE.md §2
rule 5).
"""

import contextlib
import json
import logging
import re
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from api.agent import warm_up as warm_up_module
from api.agent.llm import (
    ORDER_FORMAT,
    OUTPUT_FORMAT,
    ChatCompletionsLLM,
    LLMError,
    Usage,
)
from api.agent.messages_llm import MessagesLLM
from api.agent.prompt import build_system_prompt
from api.agent.warm_up import ModelWarmUp, in_house, warm_up_from_settings
from api.config import Settings, settings
from api.core.logging import bind_call_id, call_id_var
from api.domain.callbacks.transfer import SUMMARY_HUNG_UP
from api.models import Callback, ServiceConfig
from api.telephony import app as voice_app
from api.telephony import handler as handler_module
from api.telephony.adapters.fake import FakeTelephony
from api.telephony.handler import SAY_OUTAGE
from api.telephony.handler import logger as handler_logger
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
GREETING_START = "Testbetrieb, guten Tag"


def answer(content: str = '{"say": "Gern."}', status: int = 200) -> httpx.Response:
    body = {
        "model": "test-model",
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 8, "completion_tokens": 1},
    }
    return httpx.Response(status, stream=Whole(json.dumps(body).encode()))


class Whole(httpx.SyncByteStream):
    """An answer as it comes from a socket: unread until the client reads it."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def __iter__(self):
        yield self.body


class Server:
    """The model server: keeps each request, and holds it until it is let go."""

    def __init__(self, *, loading: bool = False, status: int = 200) -> None:
        self.requests: list[dict] = []
        self.timeouts: list[dict] = []
        self.threads: list[str] = []
        self.status = status
        self.error: Exception | None = None
        self.body: bytes | None = None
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
        if self.body is not None:
            return httpx.Response(self.status, stream=Whole(self.body))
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


@pytest.mark.parametrize("effort", ["", "none"])
def test_the_request_is_what_a_turn_begins_with(server, monkeypatch, effort):
    """The whole of it and one token back, so the server keeps that part in its
    prompt cache. Nothing of a caller, no menu."""
    monkeypatch.setattr(settings, "llm_reasoning_effort", effort)

    server.client().warm_up("SYSTEM", timeout=30.0)

    assert server.requests == [
        {
            "model": "test-model",
            "messages": [
                {"role": "system", "content": f"SYSTEM\n\n{OUTPUT_FORMAT}"},
                {"role": "user", "content": "Zustand: "},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 1,
            "temperature": 0,
            **({"reasoning_effort": effort} if effort else {}),
        }
    ]
    assert set(server.timeouts[0].values()) == {30.0}


class Drops(httpx.SyncByteStream):
    """An answer that never ends, each piece in time for the next read."""

    def __init__(self, piece: bytes, pause: float) -> None:
        self.piece, self.pause, self.sent = piece, pause, 0

    def __iter__(self):
        while self.sent < 500:
            self.sent += 1
            time.sleep(self.pause)
            yield self.piece


@pytest.mark.parametrize(
    ("piece", "pause", "timeout"), [(b" ", 0.01, 0.1), (b" " * 4096, 0.0, 30.0)]
)
@pytest.mark.parametrize("headers", [{}, {"content-encoding": "gzip"}])
def test_an_answer_without_an_end_is_cut_off(piece, pause, timeout, headers):
    """httpx limits each read, not the answer: one in drops, or one that grows,
    would keep the warm-up, its thread and its connection for ever."""
    drops = Drops(piece, pause)
    client = ChatCompletionsLLM(
        "http://model.test/v1",
        "m",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, stream=drops, headers=headers)
        ),
    )

    with pytest.raises(LLMError, match="without an end"):
        client.warm_up("SYSTEM", timeout=timeout)

    assert drops.sent < 200


def test_the_answer_is_asked_for_uncompressed():
    """A compressed one can come in drops that decode to nothing for ever."""
    asked: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers["accept-encoding"])
        return answer()

    ChatCompletionsLLM(
        "http://model.test/v1", "m", transport=httpx.MockTransport(respond)
    ).warm_up("SYSTEM", timeout=30.0)

    assert asked == ["identity"]


@pytest.mark.parametrize(
    "body", [b"<html>Bad gateway</html>", b"", b"{}", b"[]", b'{"choices": []}']
)
def test_a_page_with_status_200_is_no_loaded_model(server, warm_up, body):
    """A proxy's, in front of a server that is gone: neither a warm-up nor a
    turn that got it counts as an answer."""
    server.body = body
    with pytest.raises(LLMError):
        server.client().warm_up("SYSTEM", timeout=30.0)
    with pytest.raises(LLMError):
        warm_up.client().next_turn("system", {}, "Hallo")
    server.body = None

    warm_up.start()
    idle()

    assert len(server.requests) == 3


def test_the_request_is_no_part_of_a_calls_usage(server):
    client = server.client()

    client.warm_up("SYSTEM", timeout=30.0)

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
        server.client().warm_up("SYSTEM", timeout=30.0)


# -- when it is sent ------------------------------------------------------------


def test_it_returns_before_anything_of_it_has_happened(server):
    """The client too is built in its own thread: a TLS context takes time."""
    go, built_in = threading.Event(), []

    def client() -> ChatCompletionsLLM:
        built_in.append(threading.current_thread().name)
        assert go.wait(5)
        return server.client()

    warm_up = ModelWarmUp(client, AFTER)
    began = time.monotonic()
    warm_up.start()
    took = time.monotonic() - began
    go.set()
    idle()

    assert took < 1.0
    assert built_in == [warm_up_module.THREAD_NAME]


def test_it_gives_the_server_a_minute(server, warm_up):
    """Longer than a load takes (14 to 20 s with Ollama, which drops a load when
    its client leaves), and an end: the next call waits for it to send its own."""
    warm_up.start()
    idle()

    assert set(server.timeouts[0].values()) == {60.0}


def test_the_decision_is_taken_under_the_lock(server):
    """Two calls that start at once cannot both find none running: what the
    decision reads is read with the lock held."""
    held: list[bool] = []

    def clock() -> float:
        held.append(watched._lock.locked())
        return 1000.0

    watched = ModelWarmUp(server.client, AFTER, clock=clock)
    watched.answered()
    watched.start()
    watched.failed(timed_out=True)

    assert held == [True, True, True]


def test_it_touches_no_database(server, warm_up, migrated_db_url):
    statements: list[str] = []

    def seen(*_: object) -> None:
        statements.append(threading.current_thread().name)

    for moment in ("connect", "checkout", "begin"):
        event.listen(Engine, moment, seen)
    try:
        warm_up.start()
        idle()
    finally:
        for moment in ("connect", "checkout", "begin"):
            event.remove(Engine, moment, seen)

    assert server.requests
    assert warm_up_module.THREAD_NAME not in statements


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


def test_a_ring_waits_until_the_model_has_answered(server, warm_up):
    server.loaded.clear()
    began = time.monotonic()
    threading.Timer(0.3, server.loaded.set).start()

    warm_up.ring(5)

    assert 0.25 < time.monotonic() - began < 4
    assert len(server.requests) == 1
    assert warm_up._answered_at is not None  # it counts before the call goes on


def test_a_ring_ends_at_its_limit_while_the_model_still_loads(server, warm_up, caplog):
    server.loaded.clear()
    began = time.monotonic()

    warm_up.ring(0.2)

    assert time.monotonic() - began < 2
    assert server.asked.wait(5) and not server.loaded.is_set()
    assert "answered while the model still loads" in caplog.text


@pytest.mark.parametrize("seconds", [0, -3])
def test_a_ring_with_no_time_left_waits_for_nothing(server, warm_up, seconds):
    server.loaded.clear()
    began = time.monotonic()

    warm_up.ring(seconds)

    assert time.monotonic() - began < 1
    assert server.asked.wait(5)  # the load goes on all the same


def test_a_warm_model_is_not_waited_for(server, clock, warm_up):
    warm_up.ring(5)
    server.loaded.clear()  # a request now would hang
    began = time.monotonic()

    warm_up.ring(5)

    assert time.monotonic() - began < 1
    assert len(server.requests) == 1


def test_a_ring_waits_for_the_warm_up_of_another_call(server, warm_up):
    server.loaded.clear()
    warm_up.start()
    assert server.asked.wait(5)
    began = time.monotonic()
    threading.Timer(0.3, server.loaded.set).start()

    warm_up.ring(5)

    assert time.monotonic() - began > 0.25
    assert len(server.requests) == 1


def test_a_ring_ends_once_the_model_answers_a_call_beside_the_warm_up(server, warm_up):
    """A server with more than one slot, or one that answers out of order: an
    answer to any call proves the model loaded, so a warm-up still running is
    not waited for."""
    server.loaded.clear()
    warm_up.start()
    assert server.asked.wait(5)
    began = time.monotonic()
    threading.Timer(0.2, warm_up.answered).start()

    warm_up.ring(5)

    assert 0.15 < time.monotonic() - began < 3
    assert not server.loaded.is_set()  # the warm-up still runs
    began = time.monotonic()
    warm_up.ring(5)  # the next call: neither sent nor waited for
    assert time.monotonic() - began < 1
    assert len(server.requests) == 1


def test_a_ring_ends_at_once_when_the_warm_up_fails(server, warm_up):
    server.error = httpx.ConnectError("refused")
    began = time.monotonic()

    warm_up.ring(5)

    assert time.monotonic() - began < 2
    assert warm_up._answered_at is None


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


@pytest.mark.parametrize(
    "fault",
    [
        {"error": httpx.ConnectError("refused")},
        {"error": httpx.ReadError("reset")},
        {"error": httpx.RemoteProtocolError("gone")},
        {"error": httpx.ReadTimeout("slow")},
        {"status": 503},
    ],
)
@pytest.mark.parametrize("seconds", [20, 59, 60])
def test_a_call_whose_request_got_no_answer_has_the_next_one_wake_the_model(
    server, clock, warm_up, fault, seconds
):
    """A server that was restarted or lost its model in between. One that timed
    out counts only a minute after an answer: that one proves the model is
    loaded, and the request was cut off by the turn's deadline or was another
    call's."""
    timed_out = isinstance(fault.get("error"), httpx.TimeoutException)
    woken = seconds >= 60 or not timed_out
    warm_up.client().next_turn("system", {}, "Hallo")
    clock.now += seconds
    for name, value in fault.items():
        setattr(server, name, value)
    with pytest.raises(LLMError):
        warm_up.client().next_turn("system", {}, "Hallo")
    server.error, server.status = None, 200

    warm_up.start()
    idle()

    assert len(server.requests) == (3 if woken else 2)


def test_a_refused_request_comes_from_a_server_that_runs(server, clock, warm_up):
    warm_up.client().next_turn("system", {}, "Hallo")
    clock.now += AFTER - 1
    server.status = 400
    with pytest.raises(LLMError):
        warm_up.client().next_turn("system", {}, "Hallo")

    warm_up.start()
    idle()

    assert len(server.requests) == 2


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
    assert not {"refused", "anything"} & set(
        str(record.__dict__["extra"]).replace("'", " ").split()
    )
    assert record.levelno == logging.WARNING
    assert "warm-up failed" in record.getMessage()
    assert server.closed == 1

    server.status, server.error = 200, None
    warm_up.start()
    idle()
    assert len(server.requests) == 2


def test_a_call_that_sends_none_says_so(server, clock, warm_up, caplog):
    """Without it an idle time below the setting looks like a warm-up that is
    switched off."""
    warm_up.start()
    idle()
    clock.now += 100
    caplog.clear()
    with caplog.at_level(logging.INFO):
        warm_up.start()

    [record] = [r for r in caplog.records if r.name == warm_up_module.__name__]
    assert record.getMessage() == "model warm-up skipped"
    assert record.__dict__["extra"] == {"running": False, "answered_seconds_ago": 100}


def test_its_log_lines_name_the_call_that_sent_it(server, monkeypatch, caplog):
    """Ours only: httpx's line for the request must not read as one more of the
    call's, so the request is sent outside its context."""
    sent_in: list[str | None] = []
    built = server.client

    def client() -> ChatCompletionsLLM:
        sent_in.append(call_id_var.get())
        return built()

    monkeypatch.setattr(server, "client", client)
    bind_call_id("the-call")
    try:
        with caplog.at_level(logging.INFO, logger=warm_up_module.__name__):
            for error in (None, httpx.ConnectError("refused")):
                server.error = error
                ModelWarmUp(server.client, AFTER).start()
                idle()
    finally:
        bind_call_id(None)

    lines = [r for r in caplog.records if r.name == warm_up_module.__name__]
    assert [r.getMessage() for r in lines] == [
        "model warm-up answered",
        "model warm-up failed, the call goes on without it",
    ]
    assert [r.levelno for r in lines] == [logging.INFO, logging.WARNING]
    assert [r.__dict__["extra"]["call_id"] for r in lines] == ["the-call"] * 2
    assert sent_in == [None, None]


def test_a_prompt_that_cannot_be_read_is_a_failure_like_any_other(
    server, warm_up, monkeypatch, caplog
):
    """The call reads the same files and ends with the team by its own rules."""

    def unreadable(**_: object) -> str:
        raise OSError("C:/secret/path")

    monkeypatch.setattr(warm_up_module, "build_system_prompt", unreadable)
    with caplog.at_level(logging.WARNING, logger=warm_up_module.logger.name):
        warm_up.start()
        idle()

    [line] = caplog.records
    assert line.__dict__["extra"]["error"] == "OSError"
    assert server.requests == [] and server.closed == 1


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

    bind_call_id("the-call")
    began = time.monotonic()
    try:
        with monkeypatch.context() as patched:
            patched.setattr(threading.Thread, "start", no_thread)
            warm_up.ring(5)  # nothing runs that the call could wait for
    finally:
        bind_call_id(None)

    assert time.monotonic() - began < 1
    [line] = [r for r in caplog.records if "warm-up failed" in r.getMessage()]
    assert line.__dict__["extra"]["call_id"] == "the-call"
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


def test_the_start_says_that_it_is_on(own_server, caplog):
    with caplog.at_level(logging.INFO, logger=warm_up_module.__name__):
        warm_up_from_settings()

    [record] = [r for r in caplog.records if r.name == warm_up_module.__name__]
    assert record.levelno == logging.INFO
    assert record.getMessage() == "model warm-up at a call's start is on"
    assert record.__dict__["extra"] == {"after_seconds": AFTER}


def test_it_is_off_until_the_setting_says_otherwise(own_server):
    assert Settings.model_fields["llm_warm_up_after_seconds"].default == 0
    on = warm_up_from_settings()
    assert on is not None and on._after_seconds == AFTER

    own_server.setattr(settings, "llm_warm_up_after_seconds", 0)

    assert warm_up_from_settings() is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("llm_model", "claude-haiku-4-5"),
        ("llm_api_key", "a-key-of-a-hosted-model"),
        ("llm_base_url", "https://api.hosted.example/v1"),
        ("llm_base_url", "https://user:a-key-of-a-hosted-model@host/v1"),
    ],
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


@pytest.mark.parametrize(
    ("url", "ours"),
    [
        ("http://localhost:11434/v1", True),
        ("http://LOCALHOST:11434/v1", True),
        ("http://127.0.0.1:8080/v1", True),
        ("http://host.docker.internal:8080/v1", True),
        ("http://model:8080/v1", True),
        ("http://10.0.0.7/v1", True),
        ("http://192.168.178.20:8080/v1", True),
        ("http://[::1]:8080/v1", True),
        ("http://[fd00::7]/v1", True),
        ("https://api.hosted.example/v1", False),
        ("http://localhost.hosted.example/v1", False),
        ("http://host.docker.internal.hosted.example/v1", False),
        ("http://8.8.8.8/v1", False),
        ("http://[2001:4860:4860::8888]/v1", False),
        ("http://[::ffff:8.8.8.8]/v1", False),
        ("http://172.16.0.9/v1", True),
        ("http://172.32.0.9/v1", False),
        ("http://[2002:808:808::1]/v1", False),
        ("http://[2001::1]/v1", False),
        ("http://203.0.113.7/v1", False),
        ("http://169.254.169.254/v1", False),
        ("http://xn--/v1", False),
        ("http://134744072/v1", False),
        ("http://0x08080808/v1", False),
        ("http://user:secret@localhost/v1", False),
        ("http://user@localhost/v1", False),
        ("http:///v1", False),
        ("localhost:8080/v1", False),
        ("", False),
        ("http://[", False),
    ],
)
def test_only_an_address_in_the_house_is_a_server_of_our_own(url, ours):
    assert in_house(url) is ours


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
    its_database.setattr(settings, "llm_base_url", "http://model:8080/v1")
    its_database.setattr(settings, "voice_model_hosts", "model")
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
        assert given["warm_up"].__func__ is ModelWarmUp.ring
        assert client.on_answer == given["warm_up"].__self__.answered
        assert client.on_failure == given["warm_up"].__self__.failed
    else:
        assert given["warm_up"] is None
        assert client.on_answer is None


def test_a_claude_model_keeps_its_own_client(
    its_database,  # noqa: F811
):
    its_database.setattr(settings, "llm_model", "claude-haiku-4-5")
    its_database.setattr(settings, "anthropic_api_key", "a-key")
    its_database.setattr(settings, "voice_model_hosts", "api.anthropic.com")
    its_database.setattr(settings, "llm_warm_up_after_seconds", AFTER)
    made: list[dict] = []

    def handler(port, **given):
        made.append(given)
        return SimpleNamespace(team_phone=lambda: TEAM_PHONE)

    its_database.setattr(voice_app, "CallHandler", handler)

    voice_app.voice_from_settings()

    [given] = made
    client = given["llm_factory"](None)
    client.close()
    assert isinstance(client, MessagesLLM) and given["warm_up"] is None


# -- the call -----------------------------------------------------------------------


class Line(FakeTelephony):
    """What the line was told, next to what the model server was asked."""

    def __init__(self, server: Server) -> None:
        super().__init__()
        self.server = server
        self.asked_before_the_greeting: bool | None = None
        self.loaded_at_the_greeting: bool | None = None

    def say(self, session_id: str, text: str, interruptible: bool = False) -> None:
        if self.asked_before_the_greeting is None:
            # The thread is on its way, its request may still be a moment off.
            self.asked_before_the_greeting = self.server.asked.wait(2)
            self.loaded_at_the_greeting = self.server.loaded.is_set()
        super().say(session_id, text, interruptible)


def started(handler, port, sid: str = "s-1") -> str:
    port.open(sid, caller_id="+497215551234")
    handler.on_call_started(sid)
    return sid


@pytest.fixture
def own_sessions(session):  # noqa: F811
    """A session each time, as the service makes them (`bounded_sessions`):
    calls that start on threads of their own never share one."""
    made: list[Session] = []

    def factory() -> Session:
        made.append(Session(session.get_bind()))
        return made[-1]

    yield factory
    for each in made:
        each.close()


def ringing(handler, port, sid: str = "s-1") -> threading.Thread:
    """A call whose start runs on, the way it does on the line's worker."""
    caller = threading.Thread(target=started, args=(handler, port, sid))
    caller.start()
    return caller


@pytest.fixture
def short_ring(monkeypatch):
    monkeypatch.setattr(handler_module, "RING_SECONDS", 0.3)


def test_a_call_rings_while_the_model_loads_and_is_answered_once_it_answered(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    own_sessions,
):
    """Maxi, 2026-12-12 (#1182): the first sentence answers the line, so the
    caller hears ringing, not silence, while the model loads."""
    server.loaded.clear()
    port = Line(server)
    handler = handler_for(
        session, tenant, port, warm_up=warm_up.ring, session_factory=own_sessions
    )

    caller = ringing(handler, port)
    assert server.asked.wait(5)
    caller.join(0.3)
    assert caller.is_alive() and port.says("s-1") == []
    server.loaded.set()
    caller.join(5)

    assert not caller.is_alive()
    assert port.loaded_at_the_greeting
    assert port.says("s-1")[0].startswith(GREETING_START)
    assert not port.transfers("s-1")


def test_a_cold_model_holds_the_call_no_longer_than_the_ring_limit(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    short_ring,
):
    """The model is still loading at the limit: the call is answered and
    greeted as without a warm-up, never sent to the team for it."""
    server.loaded.clear()
    port = Line(server)
    handler = handler_for(session, tenant, port, warm_up=warm_up.ring)
    began = time.monotonic()

    sid = started(handler, port)

    assert time.monotonic() - began < 3
    assert port.asked_before_the_greeting and not port.loaded_at_the_greeting
    assert port.says(sid)[0].startswith(GREETING_START)
    handler.on_user_turn(sid, "Ich haette gern einen Tisch morgen um 19 Uhr.")
    assert len(port.says(sid)) == 2 and not port.transfers(sid)
    handler.on_call_ended(sid, caller_hung_up=True)
    assert not server.loaded.is_set()
    call = the_call(session, sid)
    assert call.outcome == "abandoned" and call.model is None
    assert call.cost_cents is None


@pytest.mark.parametrize("effort", ["", "none"])
def test_it_sends_what_the_calls_first_turn_begins_with(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    monkeypatch,
    effort,
):
    """Byte for byte, or the server's prompt cache is of no use to the turn:
    through the line, with the prompt the handler gives the call. A delivery
    has its own test below."""
    monkeypatch.setattr(settings, "llm_reasoning_effort", effort)
    port = Line(server)
    handler = handler_for(
        session,
        tenant,
        port,
        warm_up=warm_up.ring,
        llm_factory=lambda _: warm_up.client(),
    )
    sid = started(handler, port)
    idle()
    handler.on_user_turn(sid, "Ich moechte etwas zum Abholen bestellen.")

    sent, turn = server.requests
    assert sent["messages"][0] == turn["messages"][0]
    ours, theirs = sent["messages"][1], turn["messages"][1]
    assert ours["role"] == theirs["role"] == "user"
    assert theirs["content"].startswith(ours["content"])
    assert ours["content"] == "Zustand: "
    del sent["messages"], turn["messages"]
    assert (sent.pop("max_tokens"), turn.pop("max_tokens")) == (
        1,
        settings.llm_max_output_tokens,
    )
    assert sent == turn


@pytest.mark.parametrize(
    "said", ["Ich moechte etwas liefern lassen.", "Liefern Sie auch?"]
)
def test_a_first_turn_that_asks_for_delivery_shares_it_up_to_the_answer_format(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    said,
):
    """Its state carries the order, so it gets `ORDER_FORMAT`: the prompt and
    the tool reference are in the cache, the end of the format is not."""
    port = Line(server)
    handler = handler_for(
        session,
        tenant,
        port,
        warm_up=warm_up.ring,
        llm_factory=lambda _: warm_up.client(),
    )
    sid = started(handler, port)
    idle()
    handler.on_user_turn(sid, said)

    sent, turn = (r["messages"][0]["content"] for r in server.requests[:2])
    assert turn == f"{build_system_prompt(tools=True)}\n\n{ORDER_FORMAT}"
    assert sent == f"{build_system_prompt(tools=True)}\n\n{OUTPUT_FORMAT}"
    shared = next(i for i, (a, b) in enumerate(zip(sent, turn, strict=False)) if a != b)
    assert shared > 0.9 * len(sent)


def test_it_is_the_same_for_every_caller(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    clock,
    warm_up,
):
    """Made of the prompt files alone, before the call has said anything: no
    number, no name, nothing of the restaurant's data."""
    port = Line(server)
    handler = handler_for(session, tenant, port, warm_up=warm_up.ring)
    for number, sid in enumerate(["+497215551234", "+497219998877", None]):
        clock.now += AFTER
        port.open(f"s-{number}", caller_id=sid)
        handler.on_call_started(f"s-{number}")
        idle()
        handler.on_call_ended(f"s-{number}", caller_hung_up=True)

    first, *others = server.requests
    assert others == [first, first]
    assert first["messages"] == [
        {
            "role": "system",
            "content": f"{build_system_prompt(tools=True)}\n\n{OUTPUT_FORMAT}",
        },
        {"role": "user", "content": "Zustand: "},
    ]


def test_a_second_call_rings_on_the_first_ones_warm_up_and_sends_none(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    own_sessions,
):
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant.id)
        .values(max_concurrent_calls=2)
    )
    session.commit()
    server.loaded.clear()
    port = Line(server)
    handler = handler_for(
        session, tenant, port, warm_up=warm_up.ring, session_factory=own_sessions
    )
    first = ringing(handler, port)
    assert server.asked.wait(5)

    second = ringing(handler, port, "s-2")
    second.join(0.3)
    assert second.is_alive() and port.says("s-2") == []
    server.loaded.set()
    first.join(5)
    second.join(5)

    for sid in ("s-1", "s-2"):
        assert port.says(sid)[0].startswith(GREETING_START)
        assert not port.transfers(sid) and SAY_OUTAGE not in port.says(sid)
    assert len(server.requests) == 1


def test_a_caller_who_hangs_up_while_it_rings_gets_the_dialplans_card(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    own_sessions,
):
    """The dialplan's `h` reports a caller gone while our leg rang (`ai=1`,
    #1182) at once, while the call still waits for the model: one card that
    says the team never rang, and the call's own end later writes none and
    keeps its outcome."""
    server.loaded.clear()
    port = Line(server)
    handler = handler_for(
        session, tenant, port, warm_up=warm_up.ring, session_factory=own_sessions
    )
    caller = ringing(handler, port)
    assert server.asked.wait(5)

    assert handler.on_team_missed("s-1", left=True, rang=False) is True
    server.loaded.set()
    caller.join(5)
    handler.on_call_ended("s-1")  # unanswered: no hangup of a caller we heard

    [card] = session.scalars(select(Callback)).all()
    assert card.phone == "+497215551234"
    assert card.summary.startswith(SUMMARY_HUNG_UP)
    assert the_call(session, "s-1").outcome == "callback"


def test_the_ring_limit_counts_from_the_calls_arrival(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
):
    """Time the start of the call took already (the routing read) is time
    the caller has rung: here the read takes all but 0.1 s of the limit."""
    server.loaded.clear()
    now = [100.0]

    def slow_read():
        now[0] = 100.0 + handler_module.RING_SECONDS - 0.1
        return session

    port = Line(server)
    handler = handler_for(
        session,
        tenant,
        port,
        warm_up=warm_up.ring,
        clock=lambda: now[0],
        session_factory=slow_read,
    )
    began = time.monotonic()

    sid = started(handler, port)

    assert time.monotonic() - began < 2
    assert port.says(sid)[0].startswith(GREETING_START)


def test_the_ring_limit_leaves_room_inside_the_dialplans_dial_timeout():
    """`voice` has to answer within the dial timeout, or the team rings
    (rule 5). 4 s are left for what the limit does not count: the media
    connection and the ear's opening before it, the first sentence's audio
    after it (about 0.6 s for the greeting with Piper on the workbench)."""
    dialplan = (
        BASE.parent / "deploy" / "asterisk" / "conf" / "extensions.conf"
    ).read_text()
    [timeout] = re.findall(r"Dial\(WebSocket/voice/[^,]*,(\d+),", dialplan)
    assert int(timeout) >= handler_module.RING_SECONDS + 4


def test_the_turns_of_a_call_send_none(
    session,  # noqa: F811
    tenant,  # noqa: F811
):
    asked: list[int] = []
    port = FakeTelephony()
    handler = handler_for(session, tenant, port, warm_up=lambda _: asked.append(1))

    sid = started(handler, port)
    handler.on_user_turn(sid, "Ich haette gern einen Tisch morgen um 19 Uhr.")
    handler.on_silence(sid)
    handler.on_user_turn(sid, "Vier Personen.")

    assert asked == [1]


@pytest.mark.parametrize("outcome", ["answers", "fails", "still runs"])
def test_a_turn_on_the_model_is_the_same_whatever_the_warm_up_did(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    monkeypatch,
    caplog,
    short_ring,
    outcome,
):
    """Through the client the service gives the call: one request of the guest's
    turn in its usage and its cost, none of the warm-up."""
    monkeypatch.setattr(settings, "llm_input_cents_per_mtok", 0)
    monkeypatch.setattr(settings, "llm_output_cents_per_mtok", 0)
    if outcome == "fails":
        server.error = httpx.ConnectError("refused")
    elif outcome == "still runs":
        server.loaded.clear()
    port = Line(server)
    handler = handler_for(
        session,
        tenant,
        port,
        warm_up=warm_up.ring,
        llm_factory=lambda _: warm_up.client(),
    )
    sid = started(handler, port)
    if outcome == "still runs":
        # The turn's request goes out beside it; both are answered by the load.
        threading.Timer(0.2, server.loaded.set).start()
    else:
        idle()
        server.error = None

    handler.on_user_turn(sid, "Guten Abend.")
    with caplog.at_level(logging.INFO, logger=handler_logger.name):
        handler.on_call_ended(sid, caller_hung_up=True)

    assert port.says(sid)[1:] == ["Gern."] and not port.transfers(sid)
    [usage] = [r for r in caplog.records if r.getMessage() == "model usage"]
    logged = usage.__dict__["extra"]
    assert (logged["requests"], logged["unmetered"]) == (1, 0)
    assert (logged["prompt_tokens"], logged["completion_tokens"]) == (8, 1)
    assert logged["cost_cents"] == 0
    assert len(server.requests) == 2
    assert the_call(session, sid).model == "test-model"


def test_the_request_holds_no_database_session(
    session,  # noqa: F811
    tenant,  # noqa: F811
    server,
    warm_up,
    short_ring,
):
    server.loaded.clear()
    opened: list[int] = []

    def sessions():
        opened.append(1)
        return session

    port = Line(server)
    handler = handler_for(
        session, tenant, port, warm_up=warm_up.ring, session_factory=sessions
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
    handler = handler_for(session, tenant, port, warm_up=warm_up.ring)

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
    handler = handler_for(session, tenant, port, warm_up=warm_up.ring)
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
    handler = handler_for(session, tenant, port, warm_up=warm_up.ring)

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
    handler = handler_for(session, tenant, port, warm_up=warm_up.ring)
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
    handler = handler_for(session, tenant, port, warm_up=warm_up.ring)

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
    handler = handler_for(session, tenant, port, warm_up=warm_up.ring)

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
    handler = handler_for(session, tenant, port, warm_up=warm_up.ring)

    started(handler, port)

    assert port.asked_before_the_greeting
