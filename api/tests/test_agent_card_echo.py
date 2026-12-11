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
    return initial_state(_call(session, tenant_id), tenant_id, "+4972215551234")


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
