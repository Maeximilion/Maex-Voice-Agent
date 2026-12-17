"""Rule 3 in the loop: after a refused yes the core reads the draft out itself.

A `confirm` on a yes for a draft that is not what the guest heard last is
refused (`guards.py`, #251). What comes next is not left to the model: the
core ends the turn with the draft's sentence and asks the model nothing more.
The yes to that one books. Every loop test runs for a table and for an order,
on the database, the audit log and the outbox.
"""

import copy
import json
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.orm import Session

from api.agent import dispatch as dispatch_module
from api.agent.dispatch import ToolResult
from api.agent.guards import (
    HINT_CONFIRM,
    HINT_DISH_GONE,
    begin_turn,
    note_said,
    reread_on_yes,
)
from api.agent.ladder import UnderstandingLadder
from api.agent.llm import LLMTurn, ToolCall
from api.agent.loop import (
    SAY_ORDER_DROPPED,
    SAY_TABLE_NOT_BOOKED,
    SAY_TIMEOUT,
    SUMMARY_NOTE_TO_CLEAR,
    SUMMARY_OPEN_ORDER,
    SUMMARY_OPEN_TABLE,
    SUMMARY_READBACK_UNANSWERED,
    SUMMARY_REFUSED_TABLE,
    SUMMARY_TABLE_LEFT,
    SUMMARY_TABLE_UNANSWERED,
    ConversationLoop,
    RefusedTable,
)
from api.agent.state import ConversationState, apply_tool_result
from api.domain.callbacks import create_callback, transfer
from api.domain.ordering import draft_order
from api.events.types import ORDER_CONFIRMED, RESERVATION_CONFIRMED
from api.models import (
    AuditLog,
    Call,
    Callback,
    MenuItem,
    Order,
    OutboxEvent,
    Reservation,
    ServiceConfig,
)
from api.models.calls import CALLBACK_REASONS
from api.schemas.callbacks import CreateCallbackRequest
from api.tests.test_domain_draft_order import NOW, _call, _tenant

CALLER = "+497215551234"
GUEST = "Einen Tisch für vier heute um sieben und zweimal die 23, auf Müller"
OTHER_ANSWER = "Ja, Hunde sind willkommen."


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    tenant_id = _tenant(session, "Testbetrieb")
    # Only here an order goes to the kitchen with its yes, and into the outbox.
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .values(call_mode="primary")
    )
    session.commit()
    return tenant_id


@pytest.fixture
def state(session, tenant_id) -> ConversationState:
    return ConversationState(
        call_id=_call(session, tenant_id), tenant_id=tenant_id, caller_phone=CALLER
    )


@dataclass(frozen=True)
class Flow:
    entity: str
    model: type
    event: str
    # The tool calls that end in the draft.
    calls: tuple[ToolCall, ...]

    def draft_id(self, state: ConversationState) -> uuid.UUID | None:
        return getattr(state, f"{self.entity}_id")

    def confirm(self, entity_id: Any) -> ToolCall:
        return ToolCall("confirm", {"entity": self.entity, "entity_id": str(entity_id)})


@pytest.fixture(params=["reservation", "order"])
def flow(request, session, tenant_id) -> Flow:
    if request.param == "reservation":
        return _table_flow()
    return _order_flow(session, tenant_id)


def _table_flow() -> Flow:
    table = ToolCall(
        "create_reservation",
        {
            "guest_name": "Müller",
            "phone": CALLER,
            "party_size": 4,
            "reserved_for": "2026-09-15T19:00:00+02:00",
        },
    )
    return Flow("reservation", Reservation, RESERVATION_CONFIRMED, (table,))


def _order_flow(session, tenant_id) -> Flow:
    item_id = str(
        session.scalar(
            select(MenuItem.id).where(
                MenuItem.tenant_id == tenant_id, MenuItem.number == "23"
            )
        )
    )
    order = (
        ToolCall("search_menu", {"query": "die 23"}),
        ToolCall(
            "draft_order",
            {
                "type": "pickup",
                "customer": {"name": "Müller", "phone": CALLER},
                "items": [{"menu_item_id": item_id, "quantity": 2}],
            },
        ),
    )
    return Flow("order", Order, ORDER_CONFIRMED, order)


class Model:
    """Plays its tool calls, then speaks: `say`, or without one the sentence of
    the tool result it just got (`say` of a refusal, `readback` of a draft),
    the way the prompt asks for it. A step may be a whole answer, or a
    function of the state the model is shown."""

    def __init__(self, *steps: Any, say: str | None = None):
        self._steps = list(steps)
        self._say = say
        self.inputs: list[str] = []

    def next_turn(
        self, system_prompt, state_json, input_text, *, timeout=None
    ) -> LLMTurn:
        self.inputs.append(input_text)
        if self._steps:
            step = self._steps.pop(0)
            if callable(step):
                step = step(state_json)
            return step if isinstance(step, LLMTurn) else LLMTurn(tool_call=step)
        if self._say is not None:
            return LLMTurn(say=self._say)
        result = json.loads(input_text)
        return LLMTurn(say=result.get("say") or result["data"]["readback"])


def turn(session, state, text: str, model: Model) -> list[str]:
    loop = ConversationLoop(session, model, "system", now=NOW, clock=lambda: 0)
    return loop.run_turn(state, text).say


def read_to_the_guest(session, state, flow: Flow) -> str:
    """One guest turn that ends with the draft read out. Returns the sentence."""
    said = turn(session, state, GUEST, Model(*flow.calls))
    assert state.stage == "readback_pending" and state.readback_heard
    return said[0]


def status(session, flow: Flow, entity_id) -> str:
    session.expire_all()
    return session.get(flow.model, entity_id).status


def booked(session, flow: Flow) -> tuple[int, int]:
    """How often the booking was written: audit log, outbox."""
    audit = session.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == f"{flow.entity}.confirmed")
    )
    outbox = session.scalar(
        select(func.count())
        .select_from(OutboxEvent)
        .where(OutboxEvent.event_type == flow.event)
    )
    return audit, outbox


def refused_yes(session, state, flow: Flow) -> tuple[str, uuid.UUID]:
    """A draft that was read out, then another answer: the next yes cannot
    mean the draft any more. Returns the draft's sentence and its id."""
    readback = read_to_the_guest(session, state, flow)
    turn(session, state, "Darf der Hund mit?", Model(say=OTHER_ANSWER))
    draft_id = flow.draft_id(state)
    assert draft_id is not None
    return readback, draft_id


def other_cart(flow: Flow) -> list[dict[str, Any]]:
    """An order that differs from what was drafted: taken as a change in the
    order flow, refused for its unknown dish in a call about a table. Either
    way it would drop the draft that waits."""
    if flow.entity == "order":
        dish = flow.calls[-1].args["items"][0]["menu_item_id"]
        return [{"menu_item_id": dish, "quantity": 5}]
    return [{"menu_item_id": str(uuid.uuid4()), "quantity": 1}]


def test_yes_after_another_answer_gets_the_draft_read_out_not_a_booking(
    session, state, flow
):
    """The read-back is no longer the last thing the guest heard: the yes may
    mean the answer in between. The core reads the draft out and does not ask
    the model again, so there is no sentence like "Ist gebucht." to replace.
    The yes after that books, once."""
    readback, draft_id = refused_yes(session, state, flow)
    model = Model(flow.confirm(draft_id), say="Ist gebucht.")

    said = turn(session, state, "Ja", model)

    assert said == [readback]
    assert len(model.inputs) == 1
    assert state.readback_heard
    assert status(session, flow, draft_id) == "draft"
    assert booked(session, flow) == (0, 0)
    logged = session.scalars(select(Call.tool_calls)).one()[-1]
    assert (logged["name"], logged["ok"]) == ("confirm", False)

    turn(session, state, "Ja", Model(flow.confirm(draft_id), say="Danke."))

    assert status(session, flow, draft_id) == "confirmed"
    assert booked(session, flow) == (1, 1)


def test_yes_after_a_draft_nobody_read_out_gets_it_read_out(session, state, flow):
    """The audit case of 12.10.2026 to its end: the model drafts and asks
    something else, the guest says yes to that. Nothing is booked, the guest
    hears the draft, and the yes to it books."""
    drafts = Model(*flow.calls, say="Möchten Sie am Fenster sitzen?")
    state.greeted = True  # past the greeting: the core may speak (#1104)
    first = turn(session, state, GUEST, drafts)
    draft_id = flow.draft_id(state)
    readback = state.readback
    if flow.entity == "reservation":
        # The core reads a table's draft out itself (#1104): no other sentence
        # can take its place, and the yes books at once.
        assert first == [readback]
        turn(session, state, "Ja", Model(flow.confirm(draft_id), say="Danke."))
        assert booked(session, flow) == (1, 1)
        return
    assert first == ["Möchten Sie am Fenster sitzen?"]

    said = turn(session, state, "Ja", Model(flow.confirm(draft_id), say="Sehr gern."))

    assert said == [readback]
    assert status(session, flow, draft_id) == "draft"
    assert booked(session, flow) == (0, 0)

    turn(session, state, "Ja", Model(flow.confirm(draft_id), say="Danke."))

    assert status(session, flow, draft_id) == "confirmed"
    assert booked(session, flow) == (1, 1)


def test_yes_in_the_turn_of_the_draft_gets_the_draft_read_out(session, state, flow):
    """Draft and `confirm` in one turn on a bare yes: the draft did not exist
    when the guest spoke. The turn ends with its sentence."""
    turn(session, state, GUEST, Model(say="Soll ich das so aufnehmen?"))

    def confirm_what_waits(state_json: dict[str, Any]) -> ToolCall:
        return flow.confirm(state_json[f"{flow.entity}_id"])

    model = Model(*flow.calls, confirm_what_waits, say="Ist gebucht.")

    said = turn(session, state, "Ja", model)

    draft_id = flow.draft_id(state)
    assert said == [state.readback]
    assert status(session, flow, draft_id) == "draft"

    turn(session, state, "Ja", Model(flow.confirm(draft_id), say="Danke."))

    assert status(session, flow, draft_id) == "confirmed"
    assert booked(session, flow) == (1, 1)


def test_what_stands_next_to_the_refused_confirm_is_not_taken(session, state, flow):
    """The answer that carries the `confirm` also carries a changed order, a
    patch and a report to the understanding ladder. A changed or refused
    `cart` drops the draft that waits, a phone number in a patch does too,
    and the ladder is one failure away from ending the call. None of it is
    taken: the guest said yes and nothing else (Codex PR #273)."""
    readback, draft_id = refused_yes(session, state, flow)
    answer = LLMTurn(
        tool_call=flow.confirm(draft_id),
        cart=other_cart(flow),
        state_patch={"phone": CALLER},
        understanding_failure="phone",
    )
    loop = ConversationLoop(session, Model(answer), "system", now=NOW, clock=lambda: 0)
    probe, needed = UnderstandingLadder(), 0
    while not probe.should_end_call("phone"):
        probe.record_failure("phone")
        needed += 1
    for _ in range(needed - 1):
        loop._ladder.record_failure("phone")

    result = loop.run_turn(state, "Ja")

    assert result.say == [readback]
    assert result.ended is False and not state.transferred
    assert flow.draft_id(state) == draft_id and state.stage == "readback_pending"

    turn(session, state, "Ja", Model(flow.confirm(draft_id), say="Danke."))

    assert status(session, flow, draft_id) == "confirmed"
    assert booked(session, flow) == (1, 1)


def test_the_time_limit_comes_before_the_reread(session, state, flow):
    """An answer that arrives after the call's time limit is not answered
    with the draft's sentence either: the call goes to the team."""
    _, draft_id = refused_yes(session, state, flow)
    ticks = iter([0, 0, 100])
    loop = ConversationLoop(
        session,
        Model(flow.confirm(draft_id)),
        "system",
        now=NOW,
        max_call_seconds=10,
        clock=lambda: next(ticks, 100),
    )

    result = loop.run_turn(state, "Ja")

    assert result.ended is True and state.transferred
    assert status(session, flow, draft_id) == "draft"
    assert booked(session, flow) == (0, 0)


def test_no_after_another_answer_is_left_to_the_model(session, state, flow):
    """The draft is put again only on a yes. A guest who wants a change is
    asked what, not the old question once more."""
    _, draft_id = refused_yes(session, state, flow)
    model = Model(flow.confirm(draft_id), say="Was soll ich ändern?")

    said = turn(session, state, "Nein, ich möchte etwas ändern", model)

    assert said == ["Was soll ich ändern?"]
    told = json.loads(model.inputs[1])
    assert told["hint"] == HINT_CONFIRM and "say" not in told
    assert status(session, flow, draft_id) == "draft"
    assert booked(session, flow) == (0, 0)


def test_no_to_the_read_back_goes_back_to_the_model(session, state, flow):
    """The question was heard and answered with a no: nothing to read out
    again."""
    read_to_the_guest(session, state, flow)
    draft_id = flow.draft_id(state)
    model = Model(flow.confirm(draft_id), say="Was soll ich ändern?")

    said = turn(session, state, "Nein, das stimmt nicht", model)

    assert said == ["Was soll ich ändern?"]
    assert status(session, flow, draft_id) == "draft"


# --- the guard, without a database -------------------------------------------

READBACK = "Ein Tisch für vier Personen heute um sieben Uhr. Passt das so?"


def drafted(heard: bool) -> tuple[ConversationState, ToolCall]:
    """A state with a draft, read to the guest or not, and the `confirm` for it."""
    state = ConversationState(call_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    draft_id = str(uuid.uuid4())
    apply_tool_result(
        state,
        "create_reservation",
        ToolResult(ok=True, data={"reservation_id": draft_id, "readback": READBACK}),
    )
    note_said(state, READBACK if heard else "Möchten Sie am Fenster sitzen?")
    confirm = ToolCall("confirm", {"entity": "reservation", "entity_id": draft_id})
    return state, confirm


@pytest.mark.parametrize(
    ("heard", "said", "sentence"),
    [
        (False, "Ja", READBACK),
        (False, "Ja, passt so.", READBACK),
        # No yes: the model answers itself.
        (False, "Nein, lieber später", None),
        (False, "Ja, und noch eine Cola", None),
        (False, "Passt das so?", None),
        # Heard and a yes: the `confirm` goes through, nothing to read out.
        (True, "Ja", None),
        (True, "Nein, das stimmt nicht", None),
    ],
)
def test_only_a_yes_for_an_unheard_draft_gets_the_draft_read_out(heard, said, sentence):
    state, confirm = drafted(heard)

    assert reread_on_yes(state, begin_turn(state), said, confirm) == sentence


def test_a_yes_for_another_id_than_the_heard_draft_reads_nothing_out():
    """The draft was heard; the model names another id. That `confirm` is
    refused, and there is nothing the guest has not heard."""
    state, _ = drafted(heard=True)
    other = ToolCall("confirm", {"entity": "reservation", "entity_id": "x"})

    assert reread_on_yes(state, begin_turn(state), "Ja", other) is None


def test_only_a_confirm_gets_the_draft_read_out():
    state, _ = drafted(heard=False)
    start = begin_turn(state)

    assert reread_on_yes(state, start, "Ja", None) is None
    assert reread_on_yes(state, start, "Ja", ToolCall("transfer_to_team", {})) is None


def test_a_yes_without_any_draft_reads_nothing_out():
    state = ConversationState(call_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    confirm = ToolCall("confirm", {"entity": "order", "entity_id": str(uuid.uuid4())})

    assert reread_on_yes(state, begin_turn(state), "Ja", confirm) is None


# --- #678: the expected time closes the read-back of an order ------------------


@pytest.fixture
def order(session, tenant_id) -> Flow:
    return _order_flow(session, tenant_id)


@pytest.mark.parametrize(
    "answer",
    ["Okay", "Alles klar", "Gut", "Okay, danke", "In Ordnung", "Ja", "Passt", "Jup"],
)
def test_an_answer_to_the_stated_time_books_the_order(session, state, order, answer):
    """Maxi, 23.11.2026: callers answer the time with "okay", "alles klar" or
    "gut", and that is their yes to what was read out."""
    said = read_to_the_guest(session, state, order)
    assert said.endswith("Es dauert so ungefähr 30 Minuten. Passt das so?")
    draft_id = order.draft_id(state)

    turn(session, state, answer, Model(order.confirm(draft_id), say="Danke."))

    assert status(session, order, draft_id) == "confirmed"


@pytest.mark.parametrize(
    "answer", ["Gut?", "Alles klar, und wie lange genau?", "Gut, und noch eine 23"]
)
def test_an_acknowledgement_that_asks_or_adds_books_nothing(
    session, state, order, answer
):
    read_to_the_guest(session, state, order)
    draft_id = order.draft_id(state)

    turn(session, state, answer, Model(order.confirm(draft_id), say="Gerne."))

    assert status(session, order, draft_id) == "draft"


def test_an_acknowledgement_after_other_talk_books_nothing(session, state, order):
    """ "Alles klar" after the answer about the dog acknowledges that answer."""
    _, draft_id = refused_yes(session, state, order)

    turn(session, state, "Alles klar", Model(order.confirm(draft_id)))

    assert status(session, order, draft_id) == "draft"


def test_alles_klar_is_no_yes_to_a_table(session, state, tenant_id, flow):
    """A table's read-back asks "Passt das so?"; only an order states a time."""
    if flow.entity != "reservation":
        pytest.skip("the order is the case above")
    read_to_the_guest(session, state, flow)
    draft_id = flow.draft_id(state)

    turn(session, state, "Alles klar", Model(flow.confirm(draft_id), say="Gerne."))

    assert status(session, flow, draft_id) == "draft"


@pytest.mark.parametrize(
    "answer",
    ["Oh, so lange? Dann stornieren Sie das bitte.", "Nein, dann storniere ich."],
)
def test_a_cancel_after_the_stated_time_drops_the_draft_without_the_team(
    session, state, order, answer
):
    """Nothing is booked yet: the draft is dropped, no callback card, no
    transfer, and the next yes cannot confirm it."""
    read_to_the_guest(session, state, order)
    draft_id = order.draft_id(state)

    said = turn(session, state, answer, Model(say="Nicht gesprochen."))

    assert said == [SAY_ORDER_DROPPED]
    assert (state.order_id, state.readback, state.stage) == (None, None, "collecting")
    assert (state.cart, state.order_note) == ([], None)
    assert status(session, order, draft_id) == "draft"
    assert session.scalar(select(func.count()).select_from(Callback)) == 0
    turn(session, state, "Ja", Model(order.confirm(draft_id), say="Gerne."))
    assert status(session, order, draft_id) == "draft"


def test_the_same_order_after_a_cancel_is_drafted_anew(session, state, order):
    """#952: the dropped draft stays the call's latest row under the key of
    the same dishes. Replayed, it kept its old pickup time and skipped the
    checks of hours and sold-out dishes; the order is drafted anew instead,
    and that draft's own retry replays it."""
    read_to_the_guest(session, state, order)
    dropped = order.draft_id(state)
    turn(session, state, "Dann stornieren Sie das bitte.", Model(say="x"))

    read_to_the_guest(session, state, order)
    again = order.draft_id(state)
    turn(session, state, "Wie bitte?", Model(order.calls[-1]))

    assert again is not None and again != dropped
    assert order.draft_id(state) == again
    assert (status(session, order, dropped), status(session, order, again)) == (
        "draft",
        "draft",
    )
    turn(session, state, "Okay", Model(order.confirm(again), say="Danke."))
    assert status(session, order, again) == "confirmed"
    assert status(session, order, dropped) == "draft"


@pytest.mark.parametrize(
    "answer",
    [
        "Bitte nicht stornieren, das passt so.",
        "Kann ich das später noch stornieren?",
        "Die Cola bitte abbestellen",
        "Den Tisch für morgen bitte absagen",
        "Die Bestellung von vorhin stornieren Sie bitte",
        # A question about the state is no cancel (Codex, PR #954).
        "Ist die Bestellung storniert?",
        "Ist die Bestellung storniert",
        "Die Bestellung ist storniert?",
        "Stornieren?",
    ],
)
def test_a_cancel_of_something_else_keeps_the_order_and_goes_to_the_team(
    session, state, order, answer
):
    """Review of #678: only a plain cancel drops the order that waits. A
    "nicht", a question, one line, a table or an earlier order is the team's,
    with the sentence and the open order on its card, as before."""
    read_to_the_guest(session, state, order)
    draft_id = order.draft_id(state)

    said = turn(session, state, answer, Model(say="x"))

    assert said != [SAY_ORDER_DROPPED]
    assert state.cart, "the open order stays for the team's card"
    assert status(session, order, draft_id) == "draft"


def test_a_cancel_past_the_call_limit_ends_with_the_team(session, state, order):
    """The dropped order's sentence asks for more; past its limit the call
    goes to the team instead, as on any other turn."""
    read_to_the_guest(session, state, order)
    times = iter([0.0, 10_000.0])
    loop = ConversationLoop(
        session,
        Model(say="x"),
        "system",
        now=NOW,
        clock=lambda: next(times, 10_000.0),
        max_call_seconds=60,
    )

    said = loop.run_turn(state, "Dann stornieren Sie das bitte.").say

    assert SAY_TIMEOUT in said and SAY_ORDER_DROPPED not in said
    assert state.order_id is not None


def test_a_cancel_without_a_draft_still_goes_to_the_team(session, state):
    said = turn(session, state, "Ich möchte meine Bestellung stornieren", Model())

    assert said != [SAY_ORDER_DROPPED]
    assert state.stage != "collecting"


def test_a_cancel_of_a_table_keeps_the_order_that_waits(session, state, order):
    """ "Meine Reservierung stornieren" goes to the team as before; the order
    read back is not what the guest cancels."""
    read_to_the_guest(session, state, order)
    draft_id = order.draft_id(state)

    said = turn(
        session, state, "Ich möchte meine Reservierung stornieren", Model(say="x")
    )

    assert said != [SAY_ORDER_DROPPED]
    assert state.order_id == draft_id


# --- #953: a call that ends while a read-back waits for its yes -----------------


def cards(session, state) -> list[Callback]:
    session.expire_all()
    return list(
        session.scalars(select(Callback).where(Callback.call_id == state.call_id))
    )


def test_a_call_that_ends_on_the_read_back_leaves_a_card(session, state, order):
    """#953 (b): "Danke" alone is no yes (Maxi, 23.11.2026), and the caller
    hangs up. Nothing is booked, and the guest expects the food: the team
    calls back, with what was read out on the card. Once, however often the
    end comes."""
    read_to_the_guest(session, state, order)
    draft_id = order.draft_id(state)
    turn(session, state, "Danke", Model(order.confirm(draft_id), say="Gerne."))
    assert status(session, order, draft_id) == "draft"
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state)
    loop.offer_unanswered(state)

    card = cards(session, state)
    assert len(card) == 1
    # Its own reason (#977, Maxi 24.11.2026): "Bestellung offen" on the
    # tablet, not "Nicht verstanden".
    assert card[0].reason == "order_open"
    assert card[0].summary.startswith(SUMMARY_READBACK_UNANSWERED)
    assert SUMMARY_OPEN_ORDER in card[0].summary
    assert card[0].phone == CALLER
    assert status(session, order, draft_id) == "draft"
    assert state.stage == "callback"


def test_an_unanswered_order_joins_the_open_card_of_the_call(session, state, order):
    """#993 (Maxi, 24.11.2026, option A): the model wrote a card earlier in
    the call, then the guest ordered and hung up on the read-back. One card
    per call stays, and the open order is on it where the team looks; its
    reason stays the older one. Once, however often the end comes."""
    old = create_callback(
        session,
        CreateCallbackRequest(
            call_id=state.call_id,
            tenant_id=state.tenant_id,
            phone=CALLER,
            reason="human_requested",
            summary="Gast möchte mit einem Mitarbeiter sprechen.",
        ),
        now=NOW,
    )
    read_to_the_guest(session, state, order)
    # A second closer of the same call that read the state before the first
    # wrote: its call reaches `create_callback` (the first's stage would not).
    other = copy.deepcopy(state)
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state)
    loop.offer_unanswered(other)

    (card,) = cards(session, state)
    assert card.id == old.callback_id
    assert card.reason == "human_requested"
    assert card.summary.startswith("Gast möchte mit einem Mitarbeiter sprechen.")
    assert card.summary.count(SUMMARY_READBACK_UNANSWERED) == 1
    assert card.summary.count(SUMMARY_OPEN_ORDER) == 1
    assert state.stage == other.stage == "callback"


def test_a_model_card_after_the_read_back_carries_the_open_order(session, state, order):
    """#998 no. 2: the order is read back, the guest asks for a callback
    instead, and the model writes `human_requested`. The stage is
    `callback` then, and the hang-up still brings the open order onto that
    card, once; nothing is booked."""
    read_to_the_guest(session, state, order)
    draft_id = order.draft_id(state)
    callback = ToolCall(
        "create_callback",
        {
            "phone": CALLER,
            "reason": "human_requested",
            "summary": "Gast möchte lieber zurückgerufen werden.",
        },
    )
    turn(session, state, "Rufen Sie mich lieber zurück.", Model(callback, say="Gut."))
    assert state.stage == "callback"
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state)
    loop.offer_unanswered(state)

    (card,) = cards(session, state)
    assert card.reason == "human_requested"
    assert card.summary.startswith("Gast möchte lieber zurückgerufen werden.")
    assert card.summary.count(SUMMARY_OPEN_ORDER) == 1
    assert status(session, order, draft_id) == "draft"


def test_a_model_card_gets_the_order_also_when_the_call_goes_to_the_team(
    session, state, order
):
    """#998 review: the model wrote its card after the read-back, then the
    line failed and the call went to the team. The team leg's card names no
    order and meets the model's card unchanged: the order joins that card
    when the call closes."""
    read_to_the_guest(session, state, order)
    callback = ToolCall(
        "create_callback",
        {"phone": CALLER, "reason": "human_requested", "summary": "Rückruf bitte."},
    )
    turn(session, state, "Rufen Sie mich lieber zurück.", Model(callback, say="Gut."))
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state, with_the_team=True)

    (card,) = cards(session, state)
    assert card.summary.startswith("Rückruf bitte.")
    assert card.summary.count(SUMMARY_OPEN_ORDER) == 1


def test_a_handoff_past_an_open_card_brings_the_order_onto_it(
    session, state, order, monkeypatch
):
    """#998 no. 1: the model wrote a card earlier in the call; the time limit
    ends the call on an order read back. The open card gets the order, and
    the hang-up after the handoff adds it no second time. Outside the hours
    nobody is rung, and the core writes the card itself."""
    monkeypatch.setattr(transfer, "_team_reachable", lambda *a: False)
    old = create_callback(
        session,
        CreateCallbackRequest(
            call_id=state.call_id,
            tenant_id=state.tenant_id,
            phone=CALLER,
            reason="human_requested",
            summary="Gast möchte mit einem Mitarbeiter sprechen.",
        ),
        now=NOW,
    )
    read_to_the_guest(session, state, order)
    state.slots["phone"] = CALLER
    times = iter([0.0, 10_000.0])
    loop = ConversationLoop(
        session,
        Model(say="x"),
        "system",
        now=NOW,
        clock=lambda: next(times, 10_000.0),
        max_call_seconds=60,
    )

    loop.run_turn(state, "Moment, ich überlege noch.")
    loop.offer_unanswered(state)

    assert state.stage == "callback"
    (card,) = cards(session, state)
    assert card.id == old.callback_id
    assert card.summary.startswith("Gast möchte mit einem Mitarbeiter sprechen.")
    assert card.summary.count(SUMMARY_OPEN_ORDER) == 1


def test_a_cart_begun_after_a_booking_is_no_order_read_back(session, state, order):
    """#998 review: the yes keeps the booked order's id and drops the
    read-back. A cart the model begins after it was never read back: a model
    card and the hang-up write nothing that claims a read-back."""
    read_to_the_guest(session, state, order)
    turn(session, state, "Okay", Model(order.confirm(order.draft_id(state)), say="x"))
    state.cart = copy.deepcopy(state.booked_cart)
    state.stage = "callback"
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state)

    assert state.order_id is not None and state.readback is None
    assert cards(session, state) == []


def _reasons_allowed(session, reasons) -> None:
    quoted = ", ".join(f"'{reason}'" for reason in reasons)
    session.execute(
        text(
            "ALTER TABLE callbacks DROP CONSTRAINT ck_callbacks_reason, ADD CONSTRAINT"
            f" ck_callbacks_reason CHECK (reason IN ({quoted}))"
        )
    )
    session.commit()


def test_a_database_before_migration_045_still_gets_the_card(session, state, order):
    """Code ahead of its database (a pull before `make migrate`): the check
    of revision 044 refuses `order_open`, and the card goes out as before
    #977 instead of not at all (rule 5)."""
    read_to_the_guest(session, state, order)
    _reasons_allowed(session, [r for r in CALLBACK_REASONS if r != "order_open"])
    try:
        ConversationLoop(
            session, Model(), "system", now=NOW, clock=lambda: 0
        ).offer_unanswered(state)

        (card,) = cards(session, state)
        assert card.reason == "not_understood"
        assert card.summary.startswith(SUMMARY_READBACK_UNANSWERED)
        assert state.stage == "callback"
    finally:
        session.rollback()
        _reasons_allowed(session, CALLBACK_REASONS)


def test_a_table_or_a_call_with_the_team_leaves_no_card(session, state, flow):
    """A table's read-back asks "Passt das so?": unanswered, the guest knows
    nothing is booked (`reservierung_0032`). An outage or a failed line takes
    the call to the team, whose own card waits if nobody answers."""
    read_to_the_guest(session, state, flow)
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state, with_the_team=True)
    if flow.entity == "reservation":
        loop.offer_unanswered(state)

    assert cards(session, state) == []
    assert state.stage == "readback_pending"


def test_a_booked_order_leaves_no_card(session, state, order):
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)
    read_to_the_guest(session, state, order)

    turn(session, state, "Okay", Model(order.confirm(order.draft_id(state)), say="x"))
    loop.offer_unanswered(state)
    assert cards(session, state) == []


def test_a_read_back_without_a_number_leaves_no_card(session, tenant_id, order):
    """A withheld number nobody named: there is nobody to call back, and the
    call ends as before."""
    state = ConversationState(call_id=_call(session, tenant_id), tenant_id=tenant_id)
    state.slots["phone"] = CALLER
    read_to_the_guest(session, state, order)
    state.slots.pop("phone")
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state)

    assert cards(session, state) == []
    assert state.stage == "readback_pending"


def test_the_card_of_an_unanswered_order_leads_with_the_kitchen_marker(
    session, state, order
):
    """The guest spoke of an allergy in the call (#940): the card leads with
    the marker and never names the allergy (L13)."""
    read_to_the_guest(session, state, order)
    state.allergy_said = True
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state)

    (card,) = cards(session, state)
    assert card.summary.startswith(SUMMARY_NOTE_TO_CLEAR)
    assert SUMMARY_READBACK_UNANSWERED in card.summary


# --- #977: a plain decline after the stated time is a cancel ---------------------


@pytest.mark.parametrize(
    "answer",
    [
        "Nein danke, dann lasse ich es.",
        "Vergessen Sie es, tschüss.",
        "Oh, so lange? Dann lassen wir das lieber.",
        "Nee, dann doch nicht.",
        "Lassen Sie es bitte, danke. Auf Wiederhören.",
        "Ach, vergessen Sie das einfach.",
    ],
)
def test_a_plain_decline_after_the_stated_time_drops_the_draft(
    session, state, order, answer
):
    """Maxi, 24.11.2026 (#977): a decline without a cancel word drops the
    order that waits as "stornieren" does, and the hang-up after it writes no
    card: the team would call back a guest who said no."""
    read_to_the_guest(session, state, order)
    draft_id = order.draft_id(state)

    said = turn(session, state, answer, Model(say="Nicht gesprochen."))
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)
    loop.offer_unanswered(state)

    assert said == [SAY_ORDER_DROPPED]
    assert (state.order_id, state.readback, state.stage) == (None, None, "collecting")
    assert (state.cart, state.order_note) == ([], None)
    assert status(session, order, draft_id) == "draft"
    assert cards(session, state) == []


@pytest.mark.parametrize(
    "answer",
    [
        # A bare no may say the read-back is wrong: the model asks what.
        "Nein",
        "Nein danke",
        "Nein, das stimmt doch nicht",
        "Lassen Sie die Zwiebeln weg",
        "Vergessen Sie die Cola",
        "Ich habe etwas vergessen",
        "Lassen Sie es mich kurz überlegen",
        "Vergessen Sie es nicht",
        "Lasse ich es?",
        "Dann doch nicht so scharf",
        # "Leave it as it is" keeps the order.
        "Lassen Sie es so, danke",
        "Ja, lassen wir das so",
        "Ach so, lassen Sie es so",
        "Den Tisch lassen wir, die Bestellung nehme ich",
    ],
)
def test_a_no_or_a_change_after_the_stated_time_keeps_the_order(
    session, state, order, answer
):
    """Only a decline and nothing else drops the order: a bare no, a question,
    one line or a dish left out is the model's to answer, and the order that
    waits stays for its yes or for the team's card."""
    read_to_the_guest(session, state, order)
    draft_id = order.draft_id(state)

    said = turn(session, state, answer, Model(say="Was darf ich ändern?"))

    assert said != [SAY_ORDER_DROPPED]
    assert state.cart, "the open order stays"
    assert status(session, order, draft_id) == "draft"


@pytest.mark.parametrize(
    "question", ["Darf es sonst noch etwas sein?", "Hat jemand eine Allergie?"]
)
def test_a_decline_to_another_question_keeps_the_order(session, state, order, question):
    """ "Nein danke, dann lasse ich es" to a question the model asked after
    the read-back ("Noch etwas?", an allergy question) answers that question,
    not the order, which stays."""
    read_to_the_guest(session, state, order)
    draft_id = order.draft_id(state)
    turn(session, state, "Moment, noch eine Frage", Model(say=question))
    assert state.order_id == draft_id and not state.readback_heard

    said = turn(session, state, "Nein danke, dann lasse ich es.", Model(say="Gut."))

    assert said != [SAY_ORDER_DROPPED]
    # After the allergy question the answer is noted for the kitchen and the
    # order is drafted anew with it (#798): taken back, not dropped.
    assert state.cart, "the order stays"


def test_a_decline_of_a_table_is_left_to_the_model(session, state, tenant_id, flow):
    """A table's read-back asks "Passt das so?"; a guest who declines it
    knows nothing is booked, and the model answers as before (#977 covers the
    order that waits after its time)."""
    if flow.entity != "reservation":
        pytest.skip("the order is the case above")
    read_to_the_guest(session, state, flow)
    draft_id = flow.draft_id(state)

    said = turn(session, state, "Nein danke, dann lasse ich es.", Model(say="Gut."))

    assert said == ["Gut."]
    assert state.reservation_id == draft_id


def test_a_decline_past_the_call_limit_ends_with_the_team(session, state, order):
    """As a cancel: past its limit the call goes to the team, the order kept."""
    read_to_the_guest(session, state, order)
    times = iter([0.0, 10_000.0])
    loop = ConversationLoop(
        session,
        Model(say="x"),
        "system",
        now=NOW,
        clock=lambda: next(times, 10_000.0),
        max_call_seconds=60,
    )

    said = loop.run_turn(state, "Nein danke, dann lasse ich es.").say

    assert SAY_TIMEOUT in said and SAY_ORDER_DROPPED not in said
    assert state.order_id is not None


def _handover_card(session, state) -> str:
    """The card of the handover: with the call on the team leg, else written."""
    if state.stage == "transferred":
        return state.handoff_summary
    return session.scalars(select(Callback)).one().summary


def _table_left_for_an_order(
    session, state, order: Flow, path: str = "same turn"
) -> uuid.UUID:
    """A table read back and heard, then an order in its place, read back and
    heard too. Returns the table's id. `path`: the order in the same sentence
    as the yes ("Ja, und dazu noch ..."), after a question in between, or
    with a new number that drops the read-back before the model."""
    table = _table_flow()
    read_to_the_guest(session, state, table)
    reservation_id = state.reservation_id
    if path == "question between":
        turn(
            session,
            state,
            "Ja, und ich möchte auch noch etwas zum Mitnehmen bestellen.",
            Model(say="Gerne, was darf es sein?"),
        )
        turn(session, state, "Zweimal die 23.", Model(*order.calls))
    elif path == "new number":
        search, draft = order.calls
        args = copy.deepcopy(draft.args)
        args["customer"]["phone"] = "+491712345678"
        turn(
            session,
            state,
            "Ja, und dazu noch zweimal die 23, meine Nummer ist 0171 2345678.",
            Model(search, ToolCall("draft_order", args)),
        )
    else:
        turn(
            session,
            state,
            "Ja, und dazu noch zweimal die 23 zum Mitnehmen.",
            Model(*order.calls),
        )
    assert state.stage == "readback_pending" and state.readback_heard
    assert state.order_id is not None and state.reservation_id is None
    return reservation_id


TABLE_ON_CARD = f"{SUMMARY_OPEN_TABLE} 4 Personen, 15.09.2026 19:00 Uhr, Name Müller."


@pytest.mark.parametrize("path", ["same turn", "question between", "new number"])
def test_the_yes_to_an_order_that_took_a_heard_tables_place_hands_the_table_over(
    session, state, order, path
):
    """G0 review #1130, finding 8: the order was booked and the line hung up,
    the table stayed a draft nobody sees, and the guest believed it booked.
    The order stands, the guest hears the table is not booked, and the team
    gets it on a card that says why, not "Nicht verstanden" (#977)."""
    reservation_id = _table_left_for_an_order(session, state, order, path)
    order_id = state.order_id

    said = turn(session, state, "Ja.", Model(order.confirm(order_id), say="Danke."))

    assert status(session, order, order_id) == "confirmed"
    assert session.get(Reservation, reservation_id).status == "draft"
    assert said[0] == state.booking_say and said[1] == SAY_TABLE_NOT_BOOKED
    card = _handover_card(session, state)
    assert card.startswith(f"{SUMMARY_TABLE_LEFT} {TABLE_ON_CARD}")
    assert "Kunde sagte" not in card
    if state.stage == "callback":
        assert session.scalars(select(Callback)).one().reason == "out_of_scope"
    else:
        assert state.stage == "transferred"


def _dish_23(session, tenant_id, **values) -> None:
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == "23")
        .values(**values)
    )
    session.commit()


def test_an_order_refused_at_its_yes_leaves_the_heard_table_open(
    session, state, order, tenant_id
):
    """#1126 deep review: the dish of the order went out between its read-back
    and the yes. That refusal is the order's, not the table's: the table the
    guest heard stays open, and the yes to the order drafted anew still hands
    it to the team (G0 review #1130, finding 8)."""
    reservation_id = _table_left_for_an_order(session, state, order)
    refused = state.order_id
    _dish_23(session, tenant_id, sold_out_until=NOW + timedelta(hours=3))

    turn(session, state, "Ja.", Model(order.confirm(refused)))

    assert status(session, order, refused) == "draft"
    assert state.order_id is None and state.table_heard == reservation_id

    _dish_23(session, tenant_id, sold_out_until=None)
    turn(session, state, "Dann doch zweimal die 23.", Model(*order.calls))
    again = state.order_id
    said = turn(session, state, "Ja.", Model(order.confirm(again), say="Danke."))

    assert status(session, order, again) == "confirmed"
    assert session.get(Reservation, reservation_id).status == "draft"
    assert said[1] == SAY_TABLE_NOT_BOOKED
    assert TABLE_ON_CARD in _handover_card(session, state)


@pytest.mark.parametrize("with_cart", [True, False])
def test_a_dish_gone_at_the_yes_is_not_drafted_again(
    session, state, order, tenant_id, with_cart, monkeypatch
):
    """#1184: the dish went out between the read-back and the yes. The domain
    refuses and names it; a model that sends the same order again, with its
    `cart` or as a bare draft, is stopped by the core with a hint that the
    guest already heard it, and no second draft reaches the domain."""
    read_to_the_guest(session, state, order)
    refused = state.order_id
    _dish_23(session, tenant_id, sold_out_until=NOW + timedelta(hours=3))

    turn(session, state, "Ja.", Model(order.confirm(refused)))

    assert state.order_id is None and state.cart == []
    domain_drafts = []

    def spy(*args, **kwargs):
        domain_drafts.append(args)
        return draft_order(*args, **kwargs)

    monkeypatch.setattr(dispatch_module, "draft_order", spy)
    draft = order.calls[-1]
    again = Model(
        LLMTurn(tool_call=draft, cart=draft.args["items"] if with_cart else None),
        say="Möchten Sie stattdessen etwas anderes?",
    )

    turn(session, state, "Dann nochmal dasselbe.", again)

    assert json.loads(again.inputs[-1])["hint"] == HINT_DISH_GONE
    assert domain_drafts == []
    assert state.order_id is None and state.cart == []


def test_the_answer_to_a_gone_dish_may_ask_for_the_replacement(
    session, state, tenant_id
):
    """#1184 deep review: the guest heard "Möchten Sie ohne ... bestellen, oder
    etwas anderes dafür?" and wants something else. The model's question for
    it is no late read-back (`guards.late_read_back`): the order without the
    replacement is not drafted in its place."""
    ids = {
        number: str(
            session.scalar(
                select(MenuItem.id).where(
                    MenuItem.tenant_id == tenant_id, MenuItem.number == number
                )
            )
        )
        for number in ("23", "13")
    }
    calls = (
        ToolCall("search_menu", {"query": "die 23"}),
        ToolCall("search_menu", {"query": "die 13"}),
        ToolCall(
            "draft_order",
            {
                "type": "pickup",
                "customer": {"name": "Müller", "phone": CALLER},
                "items": [
                    {"menu_item_id": ids["23"], "quantity": 2},
                    {"menu_item_id": ids["13"], "quantity": 1},
                ],
            },
        ),
    )
    turn(
        session,
        state,
        "Zweimal die 23 und einmal die 13 zum Mitnehmen, auf Müller.",
        Model(*calls),
    )
    assert state.stage == "readback_pending" and state.readback_heard
    session.execute(
        update(MenuItem)
        .where(MenuItem.id == uuid.UUID(ids["13"]))
        .values(sold_out_until=NOW + timedelta(hours=3))
    )
    session.commit()
    turn(
        session,
        state,
        "Ja.",
        Model(
            ToolCall("confirm", {"entity": "order", "entity_id": str(state.order_id)})
        ),
    )
    assert state.cart == [{"menu_item_id": ids["23"], "quantity": 2}]
    # Kept by a real model (`state_patch`); the stand-in writes no slots.
    state.slots.update(guest_name="Müller", phone=CALLER)
    question = "Was möchten Sie stattdessen?"
    model = Model(say=question)

    said = turn(session, state, "Etwas anderes.", model)

    assert said == [question]
    assert len(model.inputs) == 1


def test_a_handover_after_an_order_took_a_heard_tables_place_names_the_table(
    session, state, order
):
    """Any later handover of the call names the table left open too."""
    _table_left_for_an_order(session, state, order)

    said = turn(session, state, "Ich möchte mit einem Mitarbeiter sprechen.", Model())

    # After the order read back and not yet confirmed, which is said first.
    assert said[1] == SAY_TABLE_NOT_BOOKED
    assert TABLE_ON_CARD in _handover_card(session, state)


def test_a_card_names_the_table_it_is_given_and_the_one_left(session, state, order):
    """A table the handover passes (one held back, one refused) is not hidden
    by the older one left open: the card names both."""
    _table_left_for_an_order(session, state, order)
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)
    other = "2 Personen, 16.09.2026 20:00 Uhr, Name Müller"

    card, lead = loop._card(state, "not_understood", None, table=RefusedTable(other))

    assert f"{SUMMARY_REFUSED_TABLE} {other}." in card
    assert TABLE_ON_CARD in card
    assert SAY_TABLE_NOT_BOOKED in lead


def test_a_table_drafted_again_after_the_order_is_no_table_left(session, state, order):
    """The guest comes back to the table: its new draft is what is open."""
    _table_left_for_an_order(session, state, order)

    turn(session, state, "Und den Tisch bitte auch.", Model(*_table_flow().calls))

    assert state.table_heard == state.reservation_id


def test_a_table_read_back_but_not_heard_is_no_table_left(session, state, order):
    """Only a table the guest heard read back can be believed booked."""
    turn(session, state, GUEST, Model(*_table_flow().calls))
    # The core reads a table's draft out itself (#1104). Not heard is a draft
    # the core left to the model (`_said_by_the_core` quiet), which said
    # something else: set as it would stand then.
    note_said(state, "Einen Moment.")
    state.table_heard = None
    assert state.stage == "readback_pending" and not state.readback_heard

    turn(session, state, "Zweimal die 23 zum Mitnehmen.", Model(*order.calls))

    assert state.table_heard is None


# --- docs/24: a heard table left open by an order the guest dropped -------------


def _order_dropped_after_a_heard_table(session, state, order: Flow) -> uuid.UUID:
    """A table heard read back, an order in its place, and the order declined
    before its yes (#977). Returns the table's id."""
    reservation_id = _table_left_for_an_order(session, state, order)

    said = turn(session, state, "Nein danke, dann lasse ich es.", Model(say="x"))

    assert said == [SAY_ORDER_DROPPED]
    assert state.stage == "collecting" and state.cart == []
    return reservation_id


def test_a_hang_up_after_an_order_drop_cards_the_heard_table(session, state, order):
    """docs/24 "A heard table left open outside `_handoff`": the guest heard
    a table read back, then dropped the
    order that took its place, and hung up. The table stays a draft nobody
    sees, and the guest may believe it booked: the team gets one card that
    names the table and says why, and none for the declined order (#977)."""
    reservation_id = _order_dropped_after_a_heard_table(session, state, order)
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state)
    # A second close of the call writes no second card.
    loop.offer_unanswered(state)

    (card,) = cards(session, state)
    assert card.reason == "out_of_scope"
    assert card.summary.startswith(f"{SUMMARY_TABLE_UNANSWERED} {TABLE_ON_CARD}")
    assert SUMMARY_READBACK_UNANSWERED not in card.summary
    assert SUMMARY_OPEN_ORDER not in card.summary
    assert session.get(Reservation, reservation_id).status == "draft"
    assert state.stage == "callback"


def test_a_call_with_the_team_after_an_order_drop_leaves_the_table_to_the_team(
    session, state, order
):
    """As the order (`offer_unanswered`): an outage or a failed line takes the
    call to the team, which hears the guest; nobody answering leaves the
    missed call's own card."""
    _order_dropped_after_a_heard_table(session, state, order)
    loop = ConversationLoop(session, Model(), "system", now=NOW, clock=lambda: 0)

    loop.offer_unanswered(state, with_the_team=True)

    assert cards(session, state) == []


@pytest.mark.parametrize("reachable", [True, False])
def test_a_table_carded_after_an_order_drop_gets_no_second_card(
    session, state, order, monkeypatch, reachable
):
    """The guest asks for a person after the drop: the handover's card names
    the table (`_card`), on the team leg or written as a callback, and the
    close of the call adds none."""
    monkeypatch.setattr(transfer, "_team_reachable", lambda *a: reachable)
    # As the caller ID fills it at the call's start (`state.initial_state`).
    state.slots["phone"] = CALLER
    _order_dropped_after_a_heard_table(session, state, order)
    turn(session, state, "Ich möchte mit einem Mitarbeiter sprechen.", Model())
    assert state.stage == ("transferred" if reachable else "callback")
    assert TABLE_ON_CARD in _handover_card(session, state)

    ConversationLoop(
        session, Model(), "system", now=NOW, clock=lambda: 0
    ).offer_unanswered(state)

    assert len(cards(session, state)) == (0 if reachable else 1)


def test_a_table_left_for_a_question_writes_no_card(session, state):
    """A table read back and left for a question ("Passt das so?" unanswered)
    is no dropped order: the guest knows nothing is booked, and the close of
    the call writes no card, as for the read-back itself."""
    read_to_the_guest(session, state, _table_flow())
    turn(
        session,
        state,
        "Habt ihr auch etwas Vegetarisches?",
        Model(ToolCall("search_menu", {"query": "vegetarisch"}), say="Ja."),
    )
    assert state.table_heard is not None and state.reservation_id is None

    ConversationLoop(
        session, Model(), "system", now=NOW, clock=lambda: 0
    ).offer_unanswered(state)

    assert cards(session, state) == []


def test_a_model_callback_after_an_order_drop_names_the_table(session, state, order):
    """The model writes a callback of its own after the drop: its card names
    the table as the core's cards do, since the close of the call writes no
    card after it."""
    _order_dropped_after_a_heard_table(session, state, order)
    callback = ToolCall(
        "create_callback",
        {"phone": CALLER, "reason": "out_of_scope", "summary": "Frage zu einer Feier"},
    )

    turn(session, state, "Ich habe noch eine Frage zu einer Feier.", Model(callback))
    ConversationLoop(
        session, Model(), "system", now=NOW, clock=lambda: 0
    ).offer_unanswered(state)

    (card,) = cards(session, state)
    assert card.summary.startswith(TABLE_ON_CARD)
    assert "Frage zu einer Feier" in card.summary
