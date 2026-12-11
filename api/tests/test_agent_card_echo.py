"""Each card number the guest names is echoed with its dish at once (#1131).

Callers name the PLUs one by one and wait for a sign each was heard. When the
whole sentence is one card number and the search finds exactly that dish, the
core plays its echo ("Alles klar, die 13, Pho Bo.") the moment the search
answers, while the model still works on the rest of its answer. The model is
told the sentence was said, so it does not say it again.
"""

import json
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.agent.llm import FakeLLM, LLMTurn, ToolCall
from api.agent.loop import ConversationLoop
from api.agent.state import initial_state
from api.domain.menu.search import say_understood
from api.models import MenuItem
from api.schemas.menu import MenuHit
from api.tests.test_domain_draft_order import NOW, _call, _tenant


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
def state(session, tenant_id):
    """A call past its greeting, as on the phone line after `_open`."""
    state = initial_state(_call(session, tenant_id), tenant_id, "+4972215551234")
    state.greeted = True
    return state


def _echo(session, tenant_id, number: str, said: str) -> str:
    item = session.scalars(
        select(MenuItem).where(
            MenuItem.tenant_id == tenant_id, MenuItem.number == number
        )
    ).one()
    hit = MenuHit(
        menu_item_id=item.id,
        number=item.number,
        name=item.name,
        price_cents=item.price_cents,
        sold_out=False,
    )
    echo = say_understood([("exact_number", hit, None)], said)
    assert echo is not None and item.name in echo
    return echo


def _search_then(say: str) -> FakeLLM:
    return FakeLLM(
        [
            LLMTurn(tool_call=ToolCall("search_menu", {"query": "die 13"})),
            LLMTurn(say=say),
        ]
    )


def test_a_card_number_alone_is_echoed_before_the_model_answers(
    session, tenant_id, state
):
    echo = _echo(session, tenant_id, "13", "die 13")
    llm = _search_then("Noch etwas?")
    spoken: list[tuple[str, int]] = []
    loop = ConversationLoop(
        session,
        llm,
        "system",
        now=NOW,
        speak=lambda text: spoken.append((text, len(llm.calls))),
    )

    result = loop.run_turn(state, "die 13")

    # Played after the search, before the model's second call.
    assert spoken == [(echo, 1)]
    told = json.loads(llm.calls[1][2])
    assert told["said"] == echo and "say" not in told
    assert result.say == [echo, "Noch etwas?"]
    assert result.spoken == 1


def test_without_a_line_the_echo_leads_the_answer(session, tenant_id, state):
    """The text phone and the evals have no line to play it on early."""
    echo = _echo(session, tenant_id, "13", "die 13")
    loop = ConversationLoop(session, _search_then("Noch etwas?"), "system", now=NOW)

    result = loop.run_turn(state, "die 13")

    assert result.say == [echo, "Noch etwas?"]
    assert result.spoken == 0


def test_a_model_that_repeats_the_echo_is_heard_once(session, tenant_id, state):
    echo = _echo(session, tenant_id, "13", "die 13")
    spoken: list[str] = []
    loop = ConversationLoop(
        session,
        _search_then(f"{echo} Noch etwas?"),
        "system",
        now=NOW,
        speak=spoken.append,
    )

    result = loop.run_turn(state, "die 13")

    assert spoken == [echo]
    assert result.say == [echo, "Noch etwas?"]


@pytest.mark.parametrize(
    "said",
    [
        # A question: the echo alone sounds like a yes (deep review of #928).
        "Kann ich die 13 essen?",
        # A number asked back passes `sole_item_number` (deep review of #1131).
        "Die 13?",
        "Ist das die 13?",
        # Without its mark this one is echoed: telling it apart by its German
        # words needs Maxi's word (AGENTS.md, #798; docs/24).
        "War das die 13?",
        # More than the number: the model relays the search as before.
        "die 13 und die 47",
    ],
)
def test_no_early_echo_for_more_than_the_number(session, tenant_id, state, said):
    spoken: list[str] = []
    llm = _search_then("Gern.")
    loop = ConversationLoop(session, llm, "system", now=NOW, speak=spoken.append)

    result = loop.run_turn(state, said)

    assert spoken == []
    assert "said" not in json.loads(llm.calls[1][2])
    assert result.spoken == 0


def test_no_early_echo_in_a_call_about_an_allergy(session, tenant_id, state):
    """After an allergy the core's allergen rules decide what the guest hears
    about a dish (#798): a bare echo could read as an all-clear."""
    state.allergy_said = ["Ich habe eine Erdnussallergie."]
    spoken: list[str] = []
    llm = _search_then("Gern.")
    loop = ConversationLoop(session, llm, "system", now=NOW, speak=spoken.append)

    loop.run_turn(state, "die 13")

    assert spoken == []
    assert "said" not in json.loads(llm.calls[1][2])


def test_the_echo_says_the_dish_with_its_number():
    """Number and dish, so a 14 heard as 40 is caught by the guest (#1131)."""
    hit = MenuHit(
        menu_item_id=uuid.uuid4(),
        number="20",
        name="Pho Ga",
        price_cents=1290,
        sold_out=False,
    )
    echo = say_understood([("exact_number", hit, None)], "die 20")
    assert echo is not None and "die 20, pho ga" in echo.casefold()
    assert echo[0].isupper()


def test_no_early_echo_before_the_greeting(session, tenant_id, state):
    """On the text phone the model's first answer greets: the AI says who it
    is before anything else (docs/09 L1, deep review of #1131)."""
    state.greeted = False
    spoken: list[str] = []
    llm = _search_then("Guten Tag, hier ist der KI-Assistent. Gern.")
    loop = ConversationLoop(session, llm, "system", now=NOW, speak=spoken.append)

    result = loop.run_turn(state, "die 13")

    assert spoken == []
    assert result.say[0].startswith("Guten Tag")


def test_no_early_echo_while_the_recording_question_is_answered(
    session, tenant_id, state
):
    """The answer to the recording question starts the file after the turn
    (`handler._follow_recording`); the echo would be missing from it, and a
    guest who takes the agent for a person hears the truthful sentence
    first (docs/09 L1)."""
    state.recording = "asked"
    spoken: list[str] = []
    llm = _search_then("Gern.")
    loop = ConversationLoop(session, llm, "system", now=NOW, speak=spoken.append)

    loop.run_turn(state, "Ja junge Frau. Die 13.")

    assert spoken == []


def test_a_number_stored_with_a_leading_zero_is_echoed(session, tenant_id, state):
    """The search compares card numbers in their canonical form ("07" is
    "7"), and so does the echo."""
    item = session.scalars(
        select(MenuItem).where(MenuItem.tenant_id == tenant_id, MenuItem.number == "13")
    ).one()
    item.number = "013"
    session.flush()
    spoken: list[str] = []
    llm = FakeLLM(
        [
            LLMTurn(tool_call=ToolCall("search_menu", {"query": "die 13"})),
            LLMTurn(say="Noch etwas?"),
        ]
    )
    loop = ConversationLoop(session, llm, "system", now=NOW, speak=spoken.append)

    loop.run_turn(state, "die 13")

    assert len(spoken) == 1 and item.name in spoken[0]


def test_a_quoted_repeat_of_the_echo_leaves_nothing_to_say(session, tenant_id, state):
    """What is left of the model's line once the echo is taken out may be
    marks alone, which no voice can speak."""
    echo = _echo(session, tenant_id, "13", "die 13")
    loop = ConversationLoop(
        session, _search_then(f"„{echo}“ Noch etwas?"), "system", now=NOW
    )

    result = loop.run_turn(state, "die 13")

    assert result.say == [echo, "Noch etwas?"]


def test_making_the_echo_does_not_use_up_the_turn(session, tenant_id, state):
    """The voice makes the echo inside the turn; that is no time of the core,
    as for the answer made after the turn. A slow voice would otherwise send
    the guest to the team for a turn that fits its deadline."""
    now = [0.0]
    echo = _echo(session, tenant_id, "13", "die 13")

    def slow_voice(text: str) -> None:
        now[0] += 11.0

    loop = ConversationLoop(
        session,
        _search_then("Noch etwas?"),
        "system",
        now=NOW,
        clock=lambda: now[0],
        turn_deadline_seconds=10,
        speak=slow_voice,
    )

    result = loop.run_turn(state, "die 13")

    assert result.say == [echo, "Noch etwas?"]
