"""Wakes a model server of our own at the start of a call (#1105).

A local model server unloads an idle model (llama-server's
`--sleep-idle-seconds`, Ollama's keep-alive), and the first request loads it
again: longer than a guest turn may take, so the first caller after a quiet
spell went to the team. One request in the background while the greeting plays,
the smallest there is, starts that load before the caller's turn.

It is no part of the call: its own client and thread, no database session,
nothing in the call log. One that fails changes nothing, and no turn waits for
it: the server has the first turn's request wait for the load and answers it
then, within the limits every turn has. One the server hangs on can hold the
only slot of a server; the first turn then waits behind it and goes to the team
at its deadline (docs/22).

Never for a hosted model: a request there costs money and leaves the house, so
none is sent outside a caller's turn.
"""

import contextlib
import ipaddress
import threading
import time
from collections.abc import Callable
from contextvars import copy_context

import httpx

from api.agent.llm import ChatCompletionsLLM, LLMError
from api.agent.messages_llm import CLAUDE_PREFIX
from api.config import settings
from api.core.logging import get_logger

THREAD_NAME = "model warm-up"
# How long the server may take to load and answer. Longer than the 14 to 20 s
# measured with Ollama, which drops a load when the client that asked for it
# leaves. Until then the next call sends none.
WARM_UP_SECONDS = 60.0
# An answer this recent proves the model is loaded, also when a request fails
# behind it: cut by the turn's deadline, or beside another call's answer.
# Above the turn deadline (10 s by default).
FRESH_SECONDS = 60.0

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
        self._answered_at: float | None = None

    def client(self) -> ChatCompletionsLLM:
        """A call's client, whose answers count as the model's last one."""
        llm = self._client()
        llm.on_answer = self.answered
        llm.on_failure = self.failed
        return llm

    def answered(self) -> None:
        with self._lock:
            self._answered_at = self._clock()

    def failed(self) -> None:
        """A call's request got no answer of the server: the model may be gone
        (a restart, another model on the card), so the next call wakes it."""
        with self._lock:
            at = self._answered_at
            if at is not None and self._clock() - at >= FRESH_SECONDS:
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
            # A daemon: the end of the process does not wait for the server. In
            # the call's context, so its log lines name the call that sent it.
            threading.Thread(
                target=copy_context().run,
                args=(self._run,),
                name=THREAD_NAME,
                daemon=True,
            ).start()
        except Exception as exc:  # noqa: BLE001 - out of threads is no failed call
            self._running = False
            _log_failure(exc)

    def _run(self) -> None:
        llm: ChatCompletionsLLM | None = None
        began = time.monotonic()
        try:
            llm = self._client()
            llm.warm_up(timeout=WARM_UP_SECONDS)
            self.answered()
            logger.info(
                "model warm-up answered",
                extra={"extra": {"seconds": round(time.monotonic() - began, 1)}},
            )
        except Exception as exc:  # noqa: BLE001 - never the call
            _log_failure(exc)
        finally:
            self._running = False
            if llm is not None:
                with contextlib.suppress(Exception):
                    llm.close()


def _log_failure(exc: Exception) -> None:
    # `LLMError` names the kind of failure; another message may hold the address.
    error = str(exc) if isinstance(exc, LLMError) else type(exc).__name__
    logger.warning(
        "model warm-up failed, the call goes on without it",
        extra={"extra": {"error": error}},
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
    except httpx.InvalidURL:
        return False
    host = parsed.host
    if parsed.userinfo:
        return False
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        # A letter first: a number is read as an IP address by the resolver.
        return host == "host.docker.internal" or (
            "." not in host and host[:1].isalpha()
        )
