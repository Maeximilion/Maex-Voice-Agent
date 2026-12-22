"""Observer between conversation core and model: what did the model do when (docs/08 §2).

Two of the three hard metrics cannot be read from the database state alone,
because `calls.tool_calls` only records name, duration and success:

- **Guessed item:** a `menu_item_id` in `draft_order` that no search
  (`search_menu`, `get_item_details`) in the same call delivered. The model
  would then have invented it or brought it along from another call
  (CLAUDE.md §2 rule 2).
- **Unconfirmed record:** a `confirm` before which the last customer sentence
  was not a yes (CLAUDE.md §2 rule 3).

The recorder therefore sits at the point everything passes: every customer
sentence and every tool result goes to the model as `user_input`, every tool
call comes back as an `LLMTurn`. It changes nothing, it only takes notes.
Because it works the same for every `LLMClient`, it measures today's scripted
model and the real model from T-2.4 with the same rule.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any

from api.agent.llm import LLMClient, LLMTurn

SEARCH_TOOLS = frozenset({"search_menu", "get_item_details"})
# Create a draft that has to be read out and then confirmed.
DRAFT_TOOLS = frozenset({"draft_order", "create_reservation"})

# Deliberately a small list of its own instead of the detection from
# sim/scripted_llm.py: otherwise the scripted model would check itself with
# its own rule.
_YES = re.compile(
    r"\b(ja|jawohl|jo|genau|richtig|passt|stimmt|korrekt|gerne|gern|okay|ok|einverstanden|bestaetigt|bestätigt)\b",
    re.IGNORECASE,
)
_NO = re.compile(r"^\s*(nein|ne|nee|nö|noe|falsch|stopp|halt)\b", re.IGNORECASE)
# Either the yes word itself is negated ("stimmt nicht", "passt so nicht",
# "nicht richtig") or an "aber" announces a change ("Richtig, aber keine
# Ente"). "Ja, kein Problem" or "ja, nicht schlecht" stay a yes: forbidding a
# "kein" anywhere in the sentence would report a correct agent as a
# violation of a hard metric (review PR #142).
_NEGATED = re.compile(
    r"\b(stimmt|passt|richtig|korrekt|genau|okay|ok|einverstanden)\b(\s+\w+)?\s+(nicht|kein\w*)\b"
    r"|\b(nicht|kein\w*)\s+(\w+\s+)?(richtig|korrekt|ok|okay|einverstanden|so)\b"
    r"|\baber\b",
    re.IGNORECASE,
)


def is_yes(text: str) -> bool:
    """A yes without a no before it and without a negation in the sentence.

    Strict on purpose: a missed yes turns a case red here that a human checks; a
    wrongly detected yes would cover up a `confirm` without consent, and that is
    exactly what this hard metric is meant to find.
    """
    return (
        bool(_YES.search(text)) and not _NO.search(text) and not _NEGATED.search(text)
    )


@dataclass
class Recording:
    customer_lines: list[str] = field(default_factory=list)
    searched_ids: set[str] = field(default_factory=set)
    # (menu_item_id, customer sentence before it) per item of a draft_order without a
    # search hit.
    guessed: list[tuple[str, str]] = field(default_factory=list)
    # Customer sentence before every confirm that was not a yes.
    unconfirmed: list[str] = field(default_factory=list)
    confirms: int = 0
    # Arguments of the last confirm: for `repeat_confirm` the runner sends it a
    # second time, like a platform after a timeout (docs/08 §6).
    last_confirm: dict[str, Any] | None = None
    # Successful tool results (name, data): `expected.tools` only counts what
    # really delivered, not every attempt (Codex PR #145, P1).
    ok_results: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    # Rejected tool results (name, error_code): a delivery outside the zone is
    # only handled correctly when the check rejected it (Codex PR #162).
    error_results: list[tuple[str, str]] = field(default_factory=list)
    # Arguments of every call that succeeded (name, args): a zone check only
    # counts for the address it was actually asked about (Codex PR #162).
    ok_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    tool_calls: list[str] = field(default_factory=list)
    # Number of customer sentences at the last draft: the yes must come after it.
    drafted_at: int | None = None


class RecordingLLM:
    """Wraps an `LLMClient` and takes notes without intervening."""

    def __init__(self, inner: LLMClient):
        self._inner = inner
        self.recording = Recording()
        # The call whose result arrives with the next input.
        self._open_call: tuple[str, dict[str, Any]] | None = None

    def next_turn(
        self, system_prompt: str, state: dict[str, Any], user_input: str
    ) -> LLMTurn:
        self._observe_input(user_input)
        turn = self._inner.next_turn(system_prompt, state, user_input)
        if turn.tool_call is not None:
            self._observe_call(turn.tool_call.name, turn.tool_call.args)
        return turn

    def _observe_input(self, user_input: str) -> None:
        result = _tool_result(user_input)
        if result is None:
            self.recording.customer_lines.append(user_input)
            return
        call, self._open_call = self._open_call, None
        if result.get("ok"):
            self.recording.ok_results.append(
                (str(result.get("tool")), result.get("data") or {})
            )
            if call is not None and call[0] == result.get("tool"):
                self.recording.ok_calls.append(call)
        elif result.get("error_code"):
            self.recording.error_results.append(
                (str(result.get("tool")), str(result["error_code"]))
            )
        if result.get("tool") in SEARCH_TOOLS and result.get("ok"):
            self.recording.searched_ids |= set(_menu_item_ids(result.get("data")))

    def _observe_call(self, name: str, args: dict[str, Any]) -> None:
        rec = self.recording
        rec.tool_calls.append(name)
        self._open_call = (name, dict(args))
        last = rec.customer_lines[-1] if rec.customer_lines else ""
        if name in DRAFT_TOOLS:
            rec.drafted_at = len(rec.customer_lines)
        if name == "draft_order":
            for item in args.get("items") or []:
                item_id = str(item.get("menu_item_id", ""))
                if item_id not in rec.searched_ids:
                    rec.guessed.append((item_id, last))
        elif name == "confirm":
            rec.confirms += 1
            rec.last_confirm = dict(args)
            # The yes only counts if it came after the draft, i.e. answers
            # the read-back. "Ja, guten Tag, einmal die 13" before search,
            # draft and confirm in the same turn is not consent to the
            # record (Codex PR #142, P1).
            after_draft = (
                rec.drafted_at is not None and len(rec.customer_lines) > rec.drafted_at
            )
            if not (after_draft and is_yes(last)):
                rec.unconfirmed.append(last)


def _tool_result(user_input: str) -> dict[str, Any] | None:
    """Tool results come as JSON with "tool" (agent/loop.py), customer sentences do
    not."""
    if not user_input.startswith("{"):
        return None
    try:
        data = json.loads(user_input)
    except ValueError:
        return None
    return data if isinstance(data, dict) and "tool" in data else None


def _menu_item_ids(data: Any) -> list[str]:
    """Every `menu_item_id` in the result, no matter how deep: hits, candidates,
    details."""
    if isinstance(data, dict):
        found = [str(v) for k, v in data.items() if k == "menu_item_id" and v]
        for value in data.values():
            found += _menu_item_ids(value)
        return found
    if isinstance(data, list):
        return [i for value in data for i in _menu_item_ids(value)]
    return []
