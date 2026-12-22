"""Customer turn → model → tool calls → reply; abort at `max_call_seconds` (docs/11 §agent).

Two checks run before every model call, not after it (docs/11 §agent:
"escalation.py prüft vor dem Modell"): `escalation.check()` on the raw
customer text (complaint, request for a human, cancellation — docs/05 §4) and
the understanding ladder (`ladder.py`, docs/05 §2), which counts failed
attempts per piece of information and escalates by itself after three level
changes without success. If the loop aborts on its own initiative (time
limit, too many tool hops, ladder exhausted), it really carries out the
handover to the team instead of only announcing it to the customer
(CLAUDE.md §2 rule 5: no call is lost).
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, get_args

from sqlalchemy.orm import Session

from api.agent import escalation
from api.agent.dispatch import ToolResult, dispatch
from api.agent.ladder import UnderstandingLadder
from api.agent.llm import LLMClient
from api.agent.state import ConversationState, apply_state_patch, apply_tool_result
from api.config import settings
from api.schemas.callbacks import CallbackReason

# Protection against a model that gets tangled up between tool calls and never
# arrives at a sentence for the customer: better to abort cleanly than to leave
# the call in the loop forever.
MAX_TOOL_HOPS = 6
SAY_TIMEOUT = "Wir sind jetzt schon eine Weile dran. Ich gebe an das Team weiter."
SAY_STUCK = "Da komme ich gerade nicht weiter. Ich gebe an das Team weiter."
SAY_ESCALATION = "Ich verbinde Sie sofort mit dem Team."
SAY_NOT_UNDERSTOOD = "Da komme ich gerade nicht weiter. Ich gebe an das Team weiter."

ENDED_STAGES = frozenset({"transferred", "ended"})

_CALLBACK_REASONS = frozenset(get_args(CallbackReason))
# Fallback reason for callbacks when the actual reason (e.g. "cancellation")
# does not exist in CallbackReason at all (docs/03: cancellation is only a
# transfer reason, not a callback reason — see api/schemas/transfer.py).
_CALLBACK_REASON_FALLBACK: CallbackReason = "human_requested"

_HANDOFF_SUMMARIES = {
    "complaint": "Kunde hat sich beschwert.",
    "human_requested": "Kunde wollte mit einem Menschen sprechen.",
    "cancellation": "Kunde wollte etwas stornieren.",
    "not_understood": "Anliegen konnte automatisch nicht geklärt werden.",
}
_DEFAULT_HANDOFF_SUMMARY = "Anruf konnte nicht automatisch abgeschlossen werden."
# Caps the raw text added to the summary (CreateCallbackRequest.summary
# allows up to 1000 characters) - generous for a spoken utterance, but
# a hard limit instead of an unchecked append.
_SUMMARY_DETAIL_MAX = 400


@dataclass
class TurnResult:
    state: ConversationState
    say: list[str] = field(default_factory=list)
    ended: bool = False


class ConversationLoop:
    def __init__(
        self,
        session: Session,
        llm: LLMClient,
        system_prompt: str,
        *,
        max_call_seconds: int | None = None,
        now: datetime | None = None,
        clock: Callable[[], float] = time.monotonic,  # swappable for tests
    ):
        self._session = session
        self._llm = llm
        self._system_prompt = system_prompt
        self._max_call_seconds = (
            settings.max_call_seconds if max_call_seconds is None else max_call_seconds
        )
        self._now = now
        self._clock = clock
        self._started = clock()
        self._ladder = UnderstandingLadder()

    def run_turn(self, state: ConversationState, user_text: str) -> TurnResult:
        reason = escalation.check(user_text)
        if reason is not None:
            return self._handoff(state, SAY_ESCALATION, reason=reason, detail=user_text)

        pending_input = user_text
        # A field counts at most once per customer turn: without that, a model
        # that reports the same failed attempt again across several tool hops
        # (first with the tool call, then once more in the reply) could drive the
        # ladder up with fewer than the intended two real customer attempts per
        # level (Codex review PR #102, P2).
        reported_failures: set[str] = set()
        for _ in range(MAX_TOOL_HOPS):
            if self._clock() - self._started > self._max_call_seconds:
                return self._handoff(state, SAY_TIMEOUT, detail=user_text)

            turn = self._llm.next_turn(
                self._system_prompt, self._prompt_state(state), pending_input
            )
            if turn.state_patch:
                apply_state_patch(state, turn.state_patch)
                for field_name in turn.state_patch:
                    self._ladder.record_success(field_name)

            if (
                turn.understanding_failure
                and turn.understanding_failure not in reported_failures
            ):
                reported_failures.add(turn.understanding_failure)
                self._ladder.record_failure(turn.understanding_failure)
                if self._ladder.should_end_call(turn.understanding_failure):
                    return self._handoff(
                        state,
                        SAY_NOT_UNDERSTOOD,
                        reason="not_understood",
                        detail=user_text,
                    )

            if turn.tool_call is None:
                say = turn.say
                assert say is not None  # LLMTurn guarantees exactly one of the two
                return TurnResult(
                    state=state, say=[say], ended=state.stage in ENDED_STAGES
                )

            result = self._dispatch(state, turn.tool_call.name, turn.tool_call.args)
            apply_tool_result(state, turn.tool_call.name, result)
            pending_input = _tool_result_as_input(turn.tool_call.name, result)

        return self._handoff(state, SAY_STUCK, detail=user_text)

    def _prompt_state(self, state: ConversationState) -> dict[str, Any]:
        data = state.to_prompt_json()
        hints = self._ladder.active_levels()
        if hints:
            # Tells the model which understanding level a piece of information
            # is currently on (docs/05 §2), without sending the history along.
            data["ladder"] = hints
        return data

    def _dispatch(self, state: ConversationState, name: str, args: dict) -> ToolResult:
        return dispatch(
            self._session, state.call_id, state.tenant_id, name, args, now=self._now
        )

    def _handoff(
        self,
        state: ConversationState,
        fallback_say: str,
        reason: str = "not_understood",
        detail: str | None = None,
    ) -> TurnResult:
        """Really carry out the handover instead of only announcing it: first try to
        connect live; if nobody is reachable and we know a phone number, create a
        callback instead. Without a known phone number only the honest fallback
        sentence remains — guessing (CLAUDE.md §2 rule 2) is not an option.

        `detail` is the triggering customer turn: without it the team would, on an
        upfront escalation (no model call), only get a fixed phrase instead of the
        actual request ("Reservierung morgen 18 Uhr auf Müller stornieren"), although
        no transcript is stored anywhere else (Codex review PR #102, P2)."""
        transfer = self._dispatch(state, "transfer_to_team", {"reason": reason})
        apply_tool_result(state, "transfer_to_team", transfer)
        if transfer.ok and transfer.data.get("available"):
            return TurnResult(
                state=state, say=[transfer.say or fallback_say], ended=True
            )

        phone = state.slots.get("phone")
        if phone:
            callback_reason = (
                reason if reason in _CALLBACK_REASONS else _CALLBACK_REASON_FALLBACK
            )
            callback = self._dispatch(
                state,
                "create_callback",
                {
                    "phone": phone,
                    "reason": callback_reason,
                    "summary": _handoff_summary(reason, detail),
                },
            )
            apply_tool_result(state, "create_callback", callback)
            if callback.ok:
                return TurnResult(
                    state=state, say=[callback.say or fallback_say], ended=True
                )

        state.stage = "ended"
        return TurnResult(state=state, say=[fallback_say], ended=True)


def _handoff_summary(reason: str, detail: str | None) -> str:
    base = _HANDOFF_SUMMARIES.get(reason, _DEFAULT_HANDOFF_SUMMARY)
    if not detail:
        return base
    return f"{base} Kunde sagte: {detail[:_SUMMARY_DETAIL_MAX]}"


def _tool_result_as_input(name: str, result: ToolResult) -> str:
    """Hand the result back to the model as the next turn, without customer input."""
    if result.ok:
        payload = {"tool": name, "ok": True, "data": result.data}
    else:
        payload = {"tool": name, "ok": False, "error_code": result.error_code}
    if result.say:
        # The prescribed wording of delicate cases (sold out, outside the
        # zone, ...) comes from the code, not from the model (docs/05 §5) -
        # without passing it on here, the model would have to improvise by
        # itself from the bare error_code.
        payload["say"] = result.say
    return json.dumps(payload, default=str, ensure_ascii=False)
