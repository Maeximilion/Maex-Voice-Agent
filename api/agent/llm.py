"""Swappable model connection (docs/11 §agent).

T-2.1 only sets up the interface and a test double. A real model with token
counting comes with T-2.4 against the same `LLMClient` interface, so that
`agent/loop.py` does not have to change then.
"""

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LLMTurn:
    """A model turn is exactly one of two things: a sentence to the customer
    (`say`) or a tool call. Never both, never neither — otherwise `loop.py` does
    not know whether it waits for the customer or carries on.

    `state_patch` is independent of that and may come with either: ordinary
    conversation details (name, date, party size, ...) that the model picked up
    from the customer turn. Without it the model has no way to write such things
    into the compact state (docs/05 §5) — on the next turn it only sees
    `state.to_prompt_json()` and the new turn, never the history, and would
    otherwise lose scattered details from earlier turns again.

    `understanding_failure` is independent as well: the field name (e.g.
    `party_size`, `reserved_for`) at which the customer was just not understood.
    `loop.py` counts that via `agent/ladder.py` (docs/05 §2) and escalates by
    itself when the same information changes level three times, without the model
    having to keep track of it."""

    say: str | None = None
    tool_call: ToolCall | None = None
    state_patch: dict[str, Any] | None = None
    understanding_failure: str | None = None

    def __post_init__(self) -> None:
        if (self.say is None) == (self.tool_call is None):
            raise ValueError("LLMTurn braucht genau eins: say oder tool_call")


class LLMClient(Protocol):
    def next_turn(
        self, system_prompt: str, state_json: dict[str, Any], input_text: str
    ) -> LLMTurn: ...


class FakeLLM:
    """Test double for `loop.py`: plays back a prepared list of turns, regardless
    of the content of the prompt. `sim/` (T-2.3) and `evals/` (T-5.1) get their
    own scriptable fakes where needed; this one serves the loop unit tests."""

    def __init__(self, turns: list[LLMTurn]):
        self._turns = list(turns)
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    def next_turn(
        self, system_prompt: str, state_json: dict[str, Any], input_text: str
    ) -> LLMTurn:
        self.calls.append((system_prompt, state_json, input_text))
        if not self._turns:
            raise AssertionError("FakeLLM: keine weiteren Züge vorbereitet")
        return self._turns.pop(0)
