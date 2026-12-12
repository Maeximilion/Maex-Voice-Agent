"""The kept question through a whole guest turn (#1244): the core reads the
answer before the model, the model gets it in the state, and an order with a
dish the guest said no to is refused."""

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.agent.dispatch import ToolResult
from api.agent.guards import note_said
from api.agent.llm import FakeLLM, LLMTurn
from api.agent.loop import ConversationLoop
from api.agent.state import apply_tool_result, initial_state
from api.tests.test_agent_late_readback import PHONE, item_id
from api.tests.test_domain_draft_order import NOW, _call, _tenant

QUESTION = "Meinen Sie Nummer 13, Pho Bo?"
MORE = "Gerne. Darf es noch etwas sein?"


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session):
    return _tenant(session, "Testbetrieb")


@pytest.fixture
def pho(session, tenant_id):
    return item_id(session, tenant_id, "13")


@pytest.fixture
def asked(session, tenant_id, pho):
    """The guest said "die dreizehn ohne Koriander", the search was unsure and
    offered the 13, and the model asked about it."""
    state = initial_state(_call(session, tenant_id), tenant_id, PHONE)
    state.intent = "pickup"
    apply_tool_result(
        state,
        "search_menu",
        ToolResult(
            ok=True,
            data={
                "match_type": "ambiguous",
                "wish": {"kind": "note", "text": "ohne Koriander"},
                "results": [
                    {
                        "menu_item_id": pho,
                        "number": "13",
                        "name": "Pho Bo",
                        "price_cents": 1190,
                        "sold_out": False,
                        "option_groups": [],
                    }
                ],
            },
        ),
        said="Die dreizehn ohne Koriander.",
    )
    note_said(state, QUESTION)
    return state


def test_yes_reaches_the_model_and_its_order_is_taken(session, asked, pho):
    llm = FakeLLM(
        [
            LLMTurn(
                say=MORE,
                cart=[{"menu_item_id": pho, "quantity": 1, "note": "ohne Koriander"}],
            )
        ]
    )

    result = ConversationLoop(session, llm, "system", now=NOW).run_turn(
        asked, "Ja, gerne."
    )

    sent = llm.calls[0][1]
    assert sent["kept_question"] == {
        "dishes": ["Nummer 13 Pho Bo"],
        "said": "Die dreizehn ohne Koriander.",
        "wish": "ohne Koriander",
        "answer": "yes",
    }
    assert result.say == [MORE]
    assert [line["menu_item_id"] for line in asked.cart] == [pho]
    # The model moved on: the question is answered.
    assert asked.kept_question is None


def test_a_correction_keeps_the_dish_out_of_the_order(session, asked, pho):
    """A "Nein, die 23" and a model that writes the 13 all the same: the core
    does not take it, the guest said no to it."""
    llm = FakeLLM(
        [
            LLMTurn(
                say="Einmal Nummer 13. Noch etwas?",
                cart=[{"menu_item_id": pho, "quantity": 1}],
            ),
            LLMTurn(say="Welches Gericht meinen Sie?"),
        ]
    )

    ConversationLoop(session, llm, "system", now=NOW).run_turn(asked, "Nein, die 23.")

    assert llm.calls[0][1]["kept_question"]["answer"] == "correction"
    assert asked.cart == []
    refusal = json.loads(llm.calls[1][2])
    assert refusal["tool"] == "cart"
    assert refusal["ok"] is False


def test_words_of_a_read_back_choose_nothing(session, asked, pho):
    """#1110 item 47a, 1: "Danke, passt so." is no yes to this question."""
    llm = FakeLLM([LLMTurn(say=QUESTION)])

    ConversationLoop(session, llm, "system", now=NOW).run_turn(
        asked, "Danke, passt so."
    )

    assert "answer" not in llm.calls[0][1]["kept_question"]
    assert asked.kept_question is not None
    assert asked.kept_question.say == QUESTION
