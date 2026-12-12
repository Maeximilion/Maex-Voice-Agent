"""Wakes a model server of our own at the start of a call (#1105).

A local model server unloads an idle model (llama-server's
`--sleep-idle-seconds`, Ollama's keep-alive), and the first request loads it
again: often longer than a guest turn may take, so the first caller after a quiet
spell went to the team. One request in the background, sent the moment the call
is open, starts that load while the phone still rings; the call is answered once
the model answered, or when the ring may last no longer (`ring`; Maxi's decision
of 2026-12-12 in #1182, the limit is the call handler's). It is the part a call's
first turn begins with (system prompt, tool reference, answer format; nothing of
a call) and asks for one token, so that turn finds it in the server's prompt
cache. A turn that opens with a delivery wish shares it up to the answer format
(`llm.py`).

It is no part of the call: its own client and thread, no database session,
nothing in the call log. One that fails changes nothing, and no turn waits for
it: the server has the first turn's request wait for the load and answers it
then, within the limits every turn has. Only the ringing waits for it, bounded.
One the server hangs on holds each call that starts meanwhile to the limit of
its ring, and can hold the only slot of a server; the first turn then waits
behind it and goes to the team at its deadline (docs/22).

Never for a hosted model: a request there costs money and leaves the house, so
none is sent outside a caller's turn.
"""

import contextlib
import ipaddress
import threading
import time
from collections.abc import Callable

import httpx

from api.agent.llm import ChatCompletionsLLM, LLMError
from api.agent.messages_llm import CLAUDE_PREFIX
from api.agent.prompt import build_system_prompt
from api.config import settings
from api.core.logging import call_id_var, get_logger

THREAD_NAME = "model warm-up"
# How long the server may take to load and answer. Longer than the 14 to 20 s
# measured with Ollama, which drops a load when the client that asked for it
# leaves. Until then the next call sends none.
WARM_UP_SECONDS = 60.0
# An answer this recent proves the model is loaded, also when a request times out
# behind it: cut by the turn's deadline, or beside another call's answer.
# Above the turn deadline (10 s by default).
FRESH_SECONDS = 60.0
# The addresses of a house. Not `is_private`, which also holds for tunnel and
# documentation ranges (6to4, Teredo) that lead elsewhere, and for the link-local
# one of a cloud's metadata service.
HOUSE = [
    ipaddress.ip_network(network)
    for network in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "::1/128",
        "fc00::/7",
    )
]

logger = get_logger(__name__)


class ModelWarmUp:
    """One per process: several calls share one model server, so at most one
    warm-up runs, and none while the model answered within the last
    `after_seconds`."""

    def __init__(
        self,
        client: Callable[[], ChatCompletionsLLM],
        after_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._after_seconds = after_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._running = False
        # Clear while a warm-up runs for a model that has not answered since it
        # was sent: what a ringing call waits for.
        self._ready = threading.Event()
        self._ready.set()
        self._answered_at: float | None = None

    def client(self) -> ChatCompletionsLLM:
        """A call's client, whose answers count as the model's last one."""
        llm = self._client()
        llm.on_answer = self.answered
        llm.on_failure = self.failed
        return llm

    def answered(self) -> None:
        """The model answered: loaded, whatever a warm-up still running does."""
        with self._lock:
            self._answered_at = self._clock()
            self._ready.set()

    def failed(self, timed_out: bool) -> None:
        """A call's request got no answer of the server: the model may be gone
        (a restart, another model on the card), so the next call wakes it. At
        once when the server refused or failed; a request that timed out says
        little while the model has just answered."""
        with self._lock:
            at = self._answered_at
            fresh = at is not None and self._clock() - at < FRESH_SECONDS
            if not (timed_out and fresh):
                self._answered_at = None

    def start(self) -> None:
        """Returns at once and never raises: the call behind it is what counts."""
        with self._lock:
            at = self._answered_at
            ago = None if at is None else self._clock() - at
            running = self._running
            send = not running and (ago is None or ago >= self._after_seconds)
            if send:
                self._running = True
                self._ready.clear()
        if not send:
            logger.info(
                "model warm-up skipped",
                extra={
                    "extra": {
                        "running": running,
                        "answered_seconds_ago": None if ago is None else round(ago),
                    }
                },
            )
            return
        try:
            # A daemon: the end of the process does not wait for the server. Not
            # in the call's context: httpx logs each request, and this one would
            # read as one more of the call's. Our own lines name the call.
            threading.Thread(
                target=self._run,
                args=(call_id_var.get(),),
                name=THREAD_NAME,
                daemon=True,
            ).start()
        except Exception as exc:  # noqa: BLE001 - out of threads is no failed call
            self._done()
            _log_failure(exc, call_id_var.get())

    def ring(self, seconds: float) -> None:
        """Wakes the model and waits, at most `seconds`, until the warm-up that
        runs, this call's or another call's, has ended or the model has answered
        anything. A model that answered within `after_seconds` sends none and is
        not waited for, nor is a warm-up that failed. Never raises: at the limit
        the call is answered while the load goes on."""
        self.start()
        waited = max(0.0, seconds)
        if not self._ready.wait(waited):
            logger.warning(
                "the call is answered while the model still loads",
                extra={"extra": {"waited_seconds": round(waited, 1)}},
            )

    def _done(self) -> None:
        with self._lock:
            self._running = False
            self._ready.set()

    def _run(self, call_id: str | None) -> None:
        llm: ChatCompletionsLLM | None = None
        began = time.monotonic()
        try:
            llm = self._client()
            # The prompt of a call's turns (`telephony/handler.py`).
            llm.warm_up(build_system_prompt(tools=True), timeout=WARM_UP_SECONDS)
            self.answered()
            logger.info(
                "model warm-up answered",
                extra={
                    "extra": {
                        "call_id": call_id,
                        "seconds": round(time.monotonic() - began, 1),
                    }
                },
            )
        except Exception as exc:  # noqa: BLE001 - never the call
            _log_failure(exc, call_id)
        finally:
            self._done()
            if llm is not None:
                with contextlib.suppress(Exception):
                    llm.close()


def _log_failure(exc: Exception, call_id: str | None) -> None:
    # `LLMError` names the kind of failure; another message may hold the address.
    error = str(exc) if isinstance(exc, LLMError) else type(exc).__name__
    logger.warning(
        "model warm-up failed, the call goes on without it",
        extra={"extra": {"call_id": call_id, "error": error}},
    )


def warm_up_from_settings() -> ModelWarmUp | None:
    """None unless `LLM_WARM_UP_AFTER_SECONDS` says the model server is ours and
    sleeps, and the model settings do not say otherwise: the setting may be left
    on when `.env` moves to a hosted model."""
    after = settings.llm_warm_up_after_seconds
    if not after:
        return None
    if (
        settings.llm_model.startswith(CLAUDE_PREFIX)
        or settings.llm_api_key
        or not in_house(settings.llm_base_url)
    ):
        logger.warning(
            "no model warm-up at a call's start: LLM_WARM_UP_AFTER_SECONDS is for a "
            "server in the house without a key, not for what LLM_MODEL, LLM_API_KEY "
            "and LLM_BASE_URL name"
        )
        return None
    logger.info(
        "model warm-up at a call's start is on",
        extra={"extra": {"after_seconds": after}},
    )
    return ModelWarmUp(ChatCompletionsLLM.from_settings, after)


def in_house(url: str) -> bool:
    """Does the address name a server of our own: this machine, a service of the
    stack (a name without a dot) or a private IP address, without credentials.
    Never looked up: what a name resolves to is not ours to trust. Whether such
    a server passes the request on to a hosted model cannot be seen from here."""
    try:
        parsed = httpx.URL(url)
        host = parsed.host
    except (httpx.InvalidURL, ValueError):
        return False
    if parsed.userinfo:
        return False
    try:
        address = ipaddress.ip_address(host)
        return any(address in network for network in HOUSE)
    except ValueError:
        # A letter first: a number is read as an IP address by the resolver.
        return host == "host.docker.internal" or (
            "." not in host and host[:1].isalpha()
        )
