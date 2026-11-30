"""Wakes a model server of our own at the start of a call (#1105).

A local model server unloads an idle model (llama-server's
`--sleep-idle-seconds`, Ollama's keep-alive), and the first request loads it
again for about 10 s: as long as a guest turn may take, so the first caller
after a quiet spell went to the team. One request in the background while the
greeting plays, the smallest there is, moves that load out of the caller's turn.

It is no part of the call: its own client and thread, no database session,
nothing in the call log. Whatever becomes of it, the call goes on as without it,
and no turn waits for it: the server queues the first turn's request behind the
load and answers it then, within the turn's own deadline.

Never for a hosted model: a request there costs money and leaves the house, and
none is sent outside a caller's turn (CLAUDE.md §2 rule 6).
"""

import contextlib
import threading
import time
from collections.abc import Callable

from api.agent.llm import ChatCompletionsLLM, LLMError
from api.agent.messages_llm import CLAUDE_PREFIX
from api.config import settings
from api.core.logging import get_logger

THREAD_NAME = "model warm-up"
# How long the server may take to load and answer, per phase on the wire like
# every request of the client. Longer than the 10 s measured on the workbench;
# a warm-up that hangs only keeps the next one from starting this long.
WARM_UP_SECONDS = 30.0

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
        return llm

    def answered(self) -> None:
        self._answered_at = self._clock()

    def start(self) -> None:
        """Returns at once and never raises: the call behind it is what counts."""
        with self._lock:
            at = self._answered_at
            awake = at is not None and self._clock() - at < self._after_seconds
            if self._running or awake:
                return
            self._running = True
        try:
            # A daemon: the end of the process does not wait for the server.
            threading.Thread(target=self._run, name=THREAD_NAME, daemon=True).start()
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
    sleeps. A Claude model or a key (`LLM_API_KEY`) says it is not, also when
    the setting was left on as `.env` moved to a hosted model."""
    if not settings.llm_warm_up_after_seconds:
        return None
    if settings.llm_model.startswith(CLAUDE_PREFIX) or settings.llm_api_key:
        logger.warning(
            "no model warm-up at a call's start: LLM_MODEL or LLM_API_KEY names a "
            "hosted model, LLM_WARM_UP_AFTER_SECONDS is for a server of our own"
        )
        return None
    return ModelWarmUp(
        ChatCompletionsLLM.from_settings, settings.llm_warm_up_after_seconds
    )
