"""Three call rules of G1 (Maxi, 14.12.2026): a wish for a human hears that
nobody may pick up at busy times, a named person is never put through, and a
sales caller hears "kein Interesse" and the call ends.

The core parts are tested here; that a real model tells a named person or a
sales caller from a guest is measured on the list of #1119.
"""

import json
import uuid
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from api.agent import escalation
from api.agent.llm import FakeLLM, LLMTurn, ToolCall
from api.agent.loop import (
    DECLINE_CALL,
    SAY_ESCALATION,
    SAY_HUMAN_WISH,
    SAY_HUMAN_WISH_NOTED,
    SAY_NO_INTEREST,
    ConversationLoop,
)
from api.agent.outcome import call_outcome
from api.agent.prompt import build_system_prompt
from api.agent.state import ConversationState
from api.domain.calls.end import end_call
from api.gui.calls_view import INTENTS
from api.models import Call, Callback
from api.schemas.calls import EndCallRequest
from scripts.seed import seed

BERLIN = ZoneInfo("Europe/Berlin")
DAY = date(2026, 9, 15)
# In the evening window: the team is reachable.
OPEN_NOW = datetime(2026, 9, 15, 18, 0, tzinfo=BERLIN)
CALLER = "+4972215551234"


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session):
    return uuid.UUID(
        seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin").tenant_id
    )


@pytest.fixture
def call_id(session, tenant_id):
    call = Call(
        tenant_id=tenant_id,
        external_session_id="ext",
        started_at=OPEN_NOW,
        delete_after=DAY,
    )
    session.add(call)
    session.commit()
    return call.id


@pytest.fixture
def state(tenant_id, call_id):
    return ConversationState(call_id=call_id, tenant_id=tenant_id, caller_phone=CALLER)


def _loop(session, turns=()):
    return ConversationLoop(
        session, FakeLLM(list(turns)), "system", now=OPEN_NOW, clock=lambda: 0
    )


def _cards(session, state) -> int:
    return session.scalar(
        select(func.count())
        .select_from(Callback)
        .where(Callback.call_id == state.call_id)
    )


# -- Rule 1: a wish for a human ------------------------------------------------


def test_a_wish_for_a_human_hears_that_nobody_may_pick_up(session, state):
    result = _loop(session).run_turn(state, "Ich will mit einem Menschen sprechen.")

    assert result.ended is True
    assert result.say == [
        "Ich verbinde Sie mit dem Team. Wenn gerade viel los ist, kann es sein, "
        "dass niemand abnimmt; dann notiere ich einen Rückruf."
    ]
    assert result.say == [SAY_HUMAN_WISH_NOTED]
    assert state.stage == "transferred"
    assert session.get(Call, state.call_id).transfer_reason == "human_requested"


def test_without_a_number_the_sentence_promises_no_callback(
    session, tenant_id, call_id
):
    """A team leg nobody answers writes a card only under a number
    (`callbacks.team_missed`): with the caller id withheld and none said, the
    line tells the caller to call again (`handler.ANNOUNCEMENTS`)."""
    state = ConversationState(call_id=call_id, tenant_id=tenant_id)

    result = _loop(session).run_turn(state, "Ich will mit einem Menschen sprechen.")

    assert result.say == [SAY_HUMAN_WISH]
    assert "Rückruf" not in SAY_HUMAN_WISH
    assert "niemand abnimmt" in SAY_HUMAN_WISH
    assert state.stage == "transferred"


def test_the_models_handover_for_a_human_says_the_same(session, state):
    turns = [
        LLMTurn(tool_call=ToolCall("transfer_to_team", {"reason": "human_requested"}))
    ]

    result = _loop(session, turns).run_turn(state, "Geben Sie mir bitte wen anderes.")

    assert result.say == [SAY_HUMAN_WISH_NOTED]
    assert state.stage == "transferred"


def test_a_complaint_keeps_its_own_sentence(session, state):
    """Only the wish for a human gets the busy notice: the other handovers
    are as they were."""
    turns = [LLMTurn(tool_call=ToolCall("transfer_to_team", {"reason": "complaint"}))]

    result = _loop(session, turns).run_turn(
        state, "Da gibt es leider ein Problem mit meiner Bestellung"
    )

    assert result.say == [SAY_ESCALATION]


# -- Rule 2: a named person ----------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Kann ich Herrn Müller sprechen?",
        "Ist der Chef da?",
        "Ist Frau Schmidt im Haus?",
    ],
)
def test_a_named_person_is_no_wish_for_the_team(text):
    """The core puts no named person through: the sentence reaches the model,
    whose prompt says the person is not reachable."""
    assert escalation.check(text) is None


def test_the_prompt_puts_no_named_person_through():
    prompt = build_system_prompt(tools=True)

    line = next(z for z in prompt.splitlines() if "bestimmte Person" in z)
    assert "nicht erreichbar" in line
    assert "`create_callback`" in line


def test_a_message_for_a_named_person_becomes_a_card(session, state):
    """What the caller wants passed on goes the existing callback path."""
    away = "Der ist gerade leider nicht erreichbar. Kann ich etwas ausrichten?"
    turns = [
        LLMTurn(say=away),
        LLMTurn(
            tool_call=ToolCall(
                "create_callback",
                {
                    "phone": CALLER,
                    "reason": "human_requested",
                    "summary": "Herr Müller soll zurückrufen.",
                },
            )
        ),
        LLMTurn(say="Ich habe es notiert, er ruft Sie zurück."),
    ]
    loop = _loop(session, turns)

    assert loop.run_turn(state, "Kann ich Herrn Müller sprechen?").say == [away]
    loop.run_turn(state, "Er soll mich bitte zurückrufen.")

    assert state.stage == "callback"
    assert _cards(session, state) == 1
    assert session.get(Call, state.call_id).transfer_reason is None


def test_a_message_without_a_number_is_never_put_through(session, tenant_id, call_id):
    """Caller id withheld, team reachable: the model's card for a named
    person has no number. The call is not put through (rule 2); the model
    asks for the number for its card."""
    state = ConversationState(call_id=call_id, tenant_id=tenant_id)
    message = ToolCall(
        "create_callback",
        {
            "phone": None,
            "reason": "human_requested",
            "summary": "Herr Müller soll zurückrufen.",
        },
    )
    ask = "Unter welcher Nummer darf er Sie zurückrufen?"
    loop = _loop(session, [LLMTurn(tool_call=message), LLMTurn(say=ask)])

    result = loop.run_turn(state, "Er soll mich bitte zurückrufen.")

    assert result.say == [ask]
    assert result.ended is False
    assert state.stage != "transferred"
    assert session.get(Call, state.call_id).transfer_reason is None


# -- Rule 3: a sales caller ----------------------------------------------------


def test_a_sales_caller_hears_no_interest_and_the_call_ends(session, state):
    turns = [LLMTurn(tool_call=ToolCall(DECLINE_CALL, {}))]

    result = _loop(session, turns).run_turn(
        state, "Wir bieten Ihnen günstiges Frittierfett für Ihr Restaurant an."
    )

    assert result.say == [SAY_NO_INTEREST]
    assert SAY_NO_INTEREST == (
        "Vielen Dank, daran haben wir kein Interesse. Auf Wiederhören."
    )
    assert result.ended is True
    assert state.intent == "sales"
    assert call_outcome(state) == ("completed", "sales")
    assert _cards(session, state) == 0
    call = session.get(Call, state.call_id)
    assert call.transfer_reason is None
    assert [entry["name"] for entry in call.tool_calls] == [DECLINE_CALL]


@pytest.mark.parametrize(
    "booked",
    [
        {"reservation_id": uuid.uuid4()},
        {"order_id": uuid.uuid4()},
        {"cart": [{"menu_item_id": str(uuid.uuid4()), "quantity": 1}]},
        {"stage": "confirmed"},
        # A read-back a correction took back in this very answer.
        {"stage": "collecting"},
        # A card written earlier in the call.
        {"stage": "callback"},
        {"booked_cart": [{"menu_item_id": str(uuid.uuid4()), "quantity": 1}]},
        {"table_heard": uuid.uuid4()},
        {"known_item_ids": {str(uuid.uuid4())}},
        {"slots": {"party_size": 4}},
        {"slots": {"reserved_for": "2026-09-16T19:00"}},
        # "Ich hätte gern einen Tisch", heard before any tool ran.
        {"intent": "reservation"},
    ],
    ids=[
        "table",
        "order",
        "cart",
        "confirmed",
        "corrected",
        "card",
        "booked_order",
        "table_heard",
        "dish_named",
        "party_size",
        "day",
        "table_wish",
    ],
)
def test_a_call_with_a_guests_booking_is_never_declined(session, state, booked):
    """A guest with a table or an order in the call is no sales caller,
    whatever the model makes of a sentence: the core refuses and the model
    asks what the call is about."""
    for key, value in booked.items():
        setattr(state, key, value)
    turns = [
        LLMTurn(tool_call=ToolCall(DECLINE_CALL, {})),
        LLMTurn(say="Worum geht es Ihnen genau?"),
    ]
    loop = _loop(session, turns)

    result = loop.run_turn(state, "Wir hätten da noch ein Angebot.")

    assert result.say == ["Worum geht es Ihnen genau?"]
    assert result.ended is False
    assert state.intent != "sales"
    # The core's own refusal, not dispatch's for an unknown tool.
    refused = json.loads(loop._llm.calls[1][2])
    assert refused["error_code"] == "conflict"
    assert "worum es geht" in refused["hint"]


def test_the_prompt_names_the_ending_for_a_sales_caller():
    prompt = build_system_prompt(tools=True)

    line = next(z for z in prompt.splitlines() if f"`{DECLINE_CALL}`" in z)
    assert "frag, worum es geht" in line


def test_a_sales_call_is_logged_and_listed(session, state):
    end_call(
        session,
        EndCallRequest(
            call_id=state.call_id,
            tenant_id=state.tenant_id,
            outcome="completed",
            intent="sales",
        ),
        now=OPEN_NOW,
    )

    assert session.get(Call, state.call_id).intent == "sales"
    assert INTENTS["sales"] == "Werbeanruf"
