"""Shared mechanics of `cli.py` and `replay.py`: open a call, run turns, close.

The difference between terminal and transcript is only where the customer
sentences come from. Everything else - call row, conversation state, tool
log, closing - is identical and therefore lives here instead of twice.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, get_args

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.agent.llm import LLMClient
from api.agent.loop import ConversationLoop
from api.agent.prompt import build_system_prompt
from api.agent.state import initial_state
from api.core.errors import NotFound
from api.core.time import utcnow
from api.domain.calls import end_call, start_call
from api.models import Call, Tenant
from api.schemas.calls import (
    CallEnded,
    EndCallRequest,
    Intent,
    Outcome,
    StartCallRequest,
)
from sim.scripted_llm import ScriptedLLM

# The outcome of the call follows the conversation state, not the feeling of the
# model (docs/03 §calls). Anything that was neither confirmed nor handed over nor
# noted as a callback is an abandoned call.
OUTCOME_BY_STAGE: dict[str, Outcome] = {
    "confirmed": "completed",
    "transferred": "transferred",
    "callback": "callback",
}
DEFAULT_OUTCOME: Outcome = "abandoned"
INTENTS = frozenset(get_args(Intent))

# After these states the conversation is over; talking on would mean
# addressing the customer once more after the goodbye.
CLOSING_STAGES = frozenset({"confirmed", "transferred", "callback", "ended"})


@dataclass
class Turn:
    """One turn including the state **after** it. The state is captured as a
    copy, not as a reference: `ConversationState` is an object the loop keeps
    changing, and a line printed later would otherwise show the state at the end
    of the conversation instead of the one back then."""

    customer: str
    say: list[str] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    ended: bool = False


def resolve_tenant(session: Session, name: str | None) -> Tenant:
    """Tenant by name, otherwise the only one present. Without a tenant the call
    has no restaurant it belongs to - then the seed is missing (`make seed`)."""
    if name:
        tenant = session.scalar(select(Tenant).where(Tenant.name == name))
        if tenant is None:
            raise NotFound(f"Mandant '{name}' nicht gefunden")
        return tenant
    tenants = session.scalars(select(Tenant).order_by(Tenant.created_at)).all()
    if not tenants:
        raise NotFound(
            "Kein Mandant in der Datenbank: zuerst 'make seed' laufen lassen"
        )
    return tenants[0]


class SimCall:
    """One call in the text phone: holds call row, state and loop together."""

    def __init__(
        self,
        session: Session,
        tenant: Tenant,
        *,
        llm: LLMClient | None = None,
        now: datetime | None = None,
        external_session_id: str | None = None,
        caller_id: str | None = None,
    ):
        self._session = session
        # A fixed point in time (`--now`) keeps a run reproducible; without it the
        # conversation runs on the real clock and lasts as long as it lasts.
        self._fixed_now = now
        self._now = now or utcnow()
        self._tenant = tenant
        started = start_call(
            session,
            StartCallRequest(
                tenant_id=tenant.id,
                external_session_id=external_session_id
                or f"sim-{uuid.uuid4().hex[:8]}",
                caller_id=caller_id,
            ),
            now=self._now,
        )
        self.call_id = started.call_id
        self.state = initial_state(self.call_id, tenant.id, caller_id=caller_id)
        self._loop = ConversationLoop(
            session,
            llm or ScriptedLLM(now=self._now, timezone=tenant.timezone),
            build_system_prompt(),
            now=self._now,
        )
        self._logged = 0

    def say(self, text: str) -> Turn:
        result = self._loop.run_turn(self.state, text)
        return Turn(
            customer=text,
            say=result.say,
            tools=self._new_tool_calls(),
            state=self.state.to_prompt_json(),
            ended=result.ended or self.state.stage in CLOSING_STAGES,
        )

    def finish(self) -> CallEnded:
        """The end is now, not the start of the conversation: with the start time
        every call from the terminal would show 0 seconds and the call duration
        would be worthless as a metric (Codex review PR #104, P2)."""
        outcome = OUTCOME_BY_STAGE.get(self.state.stage, DEFAULT_OUTCOME)
        intent = self.state.intent if self.state.intent in INTENTS else None
        return end_call(
            self._session,
            EndCallRequest(
                call_id=self.call_id,
                tenant_id=self._tenant.id,
                outcome=outcome,
                intent=intent,
            ),
            now=self._fixed_now or utcnow(),
        )

    def _new_tool_calls(self) -> list[dict[str, Any]]:
        """The entries come from `calls.tool_calls`, not from a count of our own:
        what is shown is exactly what is in the call log too (docs/04 §Gemeinsame
        Regeln). A column query instead of `session.get`, so the entry appended via
        SQL does not come from the identity map and is stale."""
        entries = (
            self._session.execute(
                select(Call.tool_calls).where(Call.id == self.call_id)
            ).scalar_one()
            or []
        )
        fresh = entries[self._logged :]
        self._logged = len(entries)
        return fresh


def render_turn(turn: Turn) -> str:
    """One line per event: customer sentence, tool calls with duration, reply, state."""
    lines = [f"Kunde: {turn.customer}"]
    lines += [
        "  tool {name} {ok} {duration_ms} ms{error}".format(
            name=entry.get("name"),
            ok="ok" if entry.get("ok") else "fehler",
            duration_ms=entry.get("duration_ms"),
            error=f" [{entry['error_code']}]" if entry.get("error_code") else "",
        )
        for entry in turn.tools
    ]
    lines += [f"Agent: {say}" for say in turn.say]
    lines.append(f"  Zustand: {turn.state}")
    return "\n".join(lines)
