"""Compact conversation state instead of a growing history (docs/05 §5).

After every turn the state is summarized and handed to the model, instead of
sending the whole wording so far again: the state does not grow with the
length of the conversation, the history does.
"""

import uuid
from contextlib import suppress
from typing import Any, Literal

from pydantic import BaseModel, Field

from api.agent.dispatch import ToolResult
from api.core.errors import InvalidInput
from api.domain.customers.phone import normalize_phone

Stage = Literal[
    "start",
    "collecting",
    "readback_pending",
    "confirmed",
    "callback",
    "transferred",
    "ended",
]


class ConversationState(BaseModel):
    call_id: uuid.UUID
    tenant_id: uuid.UUID
    intent: str | None = None
    stage: Stage = "start"
    slots: dict[str, Any] = Field(default_factory=dict)
    open_questions: list[str] = Field(default_factory=list)
    reservation_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    transferred: bool = False

    def to_prompt_json(self) -> dict[str, Any]:
        """Format from docs/05 §5: sent to the model instead of the history."""
        data: dict[str, Any] = {"stage": self.stage, "open": self.open_questions}
        if self.intent:
            data["intent"] = self.intent
        if self.slots:
            data["slots"] = self.slots
        if self.reservation_id:
            # Without this a stateless LLMClient cannot supply an entity_id for
            # `confirm` on the "yes" after the readback (Codex review PR #101, P1).
            data["reservation_id"] = str(self.reservation_id)
        if self.order_id:
            # The same for orders: confirm needs entity_id.
            data["order_id"] = str(self.order_id)
        return data


def initial_state(
    call_id: uuid.UUID, tenant_id: uuid.UUID, caller_id: str | None = None
) -> ConversationState:
    """State at the start of the conversation. The guest calls, caller ID
    already knows their number: it is in `slots.phone` upfront, and the agent
    does not ask for it (Maxi, PR #127). If the guest gives a different one,
    their `state_patch` overwrites it. Suppressed or no valid number: the slot
    stays empty, and the agent asks as before."""
    slots: dict[str, Any] = {}
    if caller_id:
        with suppress(InvalidInput):
            slots["phone"] = normalize_phone(caller_id)
    return ConversationState(call_id=call_id, tenant_id=tenant_id, slots=slots)


def apply_state_patch(state: ConversationState, patch: dict[str, Any]) -> None:
    """Take conversation details supplied by the model into the compact state
    (`LLMTurn.state_patch`) before they are lost with the next turn. Pure
    conversation details (name, date, party size, ...), no business data from
    the DB (CLAUDE.md §2 rule 1 concerns prices/times/availability/allergens,
    not what the guest said)."""
    state.slots.update(patch)


def apply_tool_result(state: ConversationState, name: str, result: ToolResult) -> None:
    """Writes a successful tool result into the state. Failures do not change
    the state: the model decides on the basis of `say`/`error_code` what is tried
    next (understanding ladder, T-2.2).

    Exception: the guest corrects after the read-back. Then the draft that was
    read out is no longer what they want, even if the correction fails."""
    if state.stage == "readback_pending" and _supersedes(name, result):
        _drop_readback(state, name)
    if not result.ok:
        return
    # The active record is the one read out last: if the guest switches
    # between reservation and order, the other ID drops out. Otherwise two
    # confirmable records would be in the prompt, and the next yes could
    # confirm the abandoned one (Codex PR #127).
    if name == "create_reservation":
        state.intent = "reservation"
        state.reservation_id = uuid.UUID(result.data["reservation_id"])
        state.order_id = None
        state.stage = "readback_pending"
    elif name == "draft_order":
        state.intent = "pickup"
        state.order_id = uuid.UUID(result.data["order_id"])
        state.reservation_id = None
        state.stage = "readback_pending"
    elif name == "confirm":
        state.stage = "confirmed"
    elif name == "create_callback":
        state.stage = "callback"
    elif name == "transfer_to_team" and result.data.get("available"):
        state.transferred = True
        state.stage = "transferred"


# Tools a correction after the read-back starts with: a reservation via
# check_slot, an order via draft_order (prompts/system_v2.md).
_CORRECTING = frozenset({"check_slot", "create_reservation", "draft_order"})
# A correction of the dishes starts with search_menu: that replaces the draft
# that was read out, successful or not - if the turn ends with a question back,
# a yes to it must not confirm the old one (Codex PR #127, P1).
# Not get_item_details: it answers a question (allergens, description) and
# changes nothing; a different option only goes via draft_order (Codex PR #127, P2).
_MENU_LOOKUP = frozenset({"search_menu"})
_PICKUP_TOOLS = frozenset({"draft_order"}) | _MENU_LOOKUP


def _supersedes(name: str, result: ToolResult) -> bool:
    """Does this call replace the draft that was read out without supplying a
    new one itself? A new draft replaces the ID anyway; a failed draft_order or
    create_reservation and every new slot check supply none, and the old one
    would stay confirmable. The next yes would then confirm the draft the guest
    has just corrected (Codex PR #127, P1)."""
    if name == "check_slot" or name in _MENU_LOOKUP:
        return True
    return name in _CORRECTING and not result.ok


def _drop_readback(state: ConversationState, name: str) -> None:
    """The intent follows the flow that replaces the old draft: if the guest
    switches from the order to the table and the slot is taken, it is about
    alternatives afterwards, no longer about the pickup (Codex PR #127, P2)."""
    state.order_id = None
    state.reservation_id = None
    state.intent = "pickup" if name in _PICKUP_TOOLS else "reservation"
    state.stage = "collecting"
