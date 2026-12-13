"""The kept question through whole guest turns (#1244): the core reads the
answer before the model, the model gets it in the state for every hop of the
turn, and nothing of it changes what the core lets into an order or how the
ladder counts. Unit tests are in `test_agent_kept_question.py`; the phone
line's part is in `test_telephony.py`."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import api.agent.loop as loop_module
from api.agent import dispatch as dispatch_module
from api.agent.dispatch import ToolResult
from api.agent.guards import note_said
from api.agent.llm import FakeLLM, LLMTurn, ToolCall
from api.agent.loop import SAY_NOT_UNDERSTOOD, UNHEARD_TURNS, ConversationLoop
from api.agent.state import initial_state
from api.tests.test_agent_late_readback import PHONE, item_id
from api.tests.test_domain_draft_order import NOW, _call, _tenant

QUESTION = "Meinen Sie Nummer 13, Pho Bo?"
MORE = "Gerne. Darf es noch etwas sein?"
SEARCH = ToolCall(name="search_menu", args={"query": "die dreizehn"})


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
def unsure(monkeypatch, pho):
    """Every search is unsure about "die dreizehn" and offers the 13, as the
    domain's `_ambiguous` says it; other tools run as they are."""
    real = dispatch_module.dispatch

    def dispatch(session, call_id, tenant_id, name, args, *rest, **more):
        if name != "search_menu":
            return real(session, call_id, tenant_id, name, args, *rest, **more)
        return ToolResult(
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
            say=QUESTION,
        )

    monkeypatch.setattr(loop_module, "dispatch", dispatch)


@pytest.fixture
def state(session, tenant_id):
    state = initial_state(_call(session, tenant_id), tenant_id, PHONE)
    state.intent = "pickup"
    note_said(state, "Was darf es sein?")
    return state


def agent(session, turns):
    return ConversationLoop(session, FakeLLM(turns), "system", now=NOW)


def asked(session, state, *more):
    """The guest said "Die dreizehn ohne Koriander", the search was unsure,
    and the model asked its question. `more`: the model's next turns."""
    loop = agent(session, [LLMTurn(tool_call=SEARCH), LLMTurn(say=QUESTION), *more])
    loop.run_turn(state, "Die dreizehn ohne Koriander.")
    assert state.kept_question is not None
    return loop


def test_yes_reaches_the_model_and_its_order_is_taken(session, state, pho, unsure):
    loop = asked(
        session,
        state,
        LLMTurn(
            say=MORE,
            cart=[{"menu_item_id": pho, "quantity": 1, "note": "ohne Koriander"}],
        ),
    )

    result = loop.run_turn(state, "Ja, gerne.")

    sent = loop._llm.calls[-1][1]
    assert sent["kept_question"] == {
        "asked": QUESTION,
        "guest_said": "Die dreizehn ohne Koriander.",
        "wish": "ohne Koriander",
        "answer": "yes",
    }
    assert result.say == [MORE]
    assert [line["menu_item_id"] for line in state.cart] == [pho]
    # The model moved on: the question is over.
    assert state.kept_question is None


def test_a_no_takes_nothing_back(session, state, pho, unsure):
    """Design rule of the redo: nothing shrinks what the core knows. A model
    that writes the 13 after "Nein, die 23" is taken as on `main`; the
    read-back and the guest's yes to it stay the guard."""
    loop = asked(
        session,
        state,
        LLMTurn(say=MORE, cart=[{"menu_item_id": pho, "quantity": 1}]),
    )

    loop.run_turn(state, "Nein, die 23.")

    assert loop._llm.calls[-1][1]["kept_question"]["answer"] == "correction"
    assert pho in state.known_item_ids
    assert [line["menu_item_id"] for line in state.cart] == [pho]


def test_the_question_stays_in_sight_for_every_hop_of_its_answer(
    session, state, unsure
):
    """Finding 34: a search in the answer turn neither hides the question
    from the next hop nor replaces it while it is answered. Asked again at
    the end of the turn, the new search's question is the one kept."""
    loop = asked(
        session,
        state,
        LLMTurn(tool_call=SEARCH),
        LLMTurn(say=QUESTION),
    )

    loop.run_turn(state, "Nein, die mit Rind.")

    first, second = loop._llm.calls[-2][1], loop._llm.calls[-1][1]
    assert first["kept_question"]["answer"] == "correction"
    assert second["kept_question"]["answer"] == "correction"
    assert state.kept_question is not None
    assert state.kept_question.said == "Nein, die mit Rind."
    assert state.kept_question.answer is None


def test_words_of_a_read_back_choose_nothing(session, state, unsure):
    """#1110 item 47a, 1: "Danke, passt so." is no yes to this question."""
    loop = asked(session, state, LLMTurn(say=QUESTION))

    loop.run_turn(state, "Danke, passt so.")

    assert "answer" not in loop._llm.calls[-1][1]["kept_question"]
    # Not answered: the same question asked again is kept again.
    assert state.kept_question is not None


def test_an_allergy_said_into_the_question_ends_it(session, state, unsure):
    """#1110 item 47a, 5: the dish is chosen again with the allergy in
    mind; the model sees the allergy, not an answer."""
    again = f"Notiert. {QUESTION}"
    loop = asked(session, state, LLMTurn(say=again))

    result = loop.run_turn(state, "Ja, aber ich habe eine Erdnussallergie.")

    # The model was asked in this turn, with no question in its state.
    assert result.say == [again]
    assert "kept_question" not in loop._llm.calls[-1][1]
    assert state.kept_question is None


def test_an_allergy_talked_into_the_question_ends_it(session, state, unsure):
    """Finding 13: the question is a protected sentence on its first ask, so
    an allergy said into it comes through `heard_over`, not as a turn."""
    loop = asked(session, state)

    loop.heard_over(state, "Ich habe eine Erdnussallergie.")

    assert state.allergy_said
    assert state.kept_question is None


def test_the_question_asked_again_is_no_late_read_back(session, state, unsure):
    """Finding 17: a pickup with dishes, name and number and no draft. After
    an answer the core could not read, the model asks the question again
    with no tool; the late read-back guard lets it through."""
    loop = asked(session, state, LLMTurn(say=QUESTION))
    state.cart = [{"menu_item_id": "x", "quantity": 1}]
    state.slots["guest_name"] = "Müller"

    result = loop.run_turn(state, "Hm, wie bitte?")

    assert result.say == [QUESTION]
    assert state.kept_question is not None


def test_another_question_while_it_waits_is_still_a_late_read_back(
    session, state, unsure
):
    """Review of this PR: the late read-back guard spares only the question
    asked again. A closing question in its place is refused as on `main`, and
    the model's next sentence is what the guest hears."""
    closing = "Möchten Sie noch etwas bestellen oder kann ich die Abholung so aufgeben?"
    loop = asked(session, state, LLMTurn(say=closing), LLMTurn(say=QUESTION))
    state.cart = [{"menu_item_id": "x", "quantity": 1}]
    state.slots["guest_name"] = "Müller"

    before = len(loop._llm.calls)
    result = loop.run_turn(state, "Okay.")

    # Two model calls: the closing question went back to the model once.
    assert len(loop._llm.calls) - before == 2
    assert result.say == [QUESTION]


def test_a_call_circling_around_one_dish_reaches_the_team(session, state, unsure):
    """Findings 9 and 1004, the regression of #1245: a guest who says no to
    the same question every turn gives the core nothing new, and the call
    goes to the team after `UNHEARD_TURNS` such turns, as on `main`. The
    circle of the finding: a no, the model asks what was meant, the guest
    names the same dish, the same question."""
    which = "Welches Gericht meinen Sie?"
    asks_again = [LLMTurn(tool_call=SEARCH), LLMTurn(say=QUESTION)]
    loop = agent(
        session, asks_again + [LLMTurn(say=which), *asks_again] * UNHEARD_TURNS
    )
    loop.run_turn(state, "Die dreizehn ohne Koriander.")

    said = []
    for turn in range(UNHEARD_TURNS):
        result = loop.run_turn(state, "Die dreizehn." if turn % 2 else "Nein.")
        said.append(" ".join(result.say))
        if SAY_NOT_UNDERSTOOD in said[-1]:
            break

    assert SAY_NOT_UNDERSTOOD in said[-1]
    assert len(said) == UNHEARD_TURNS
