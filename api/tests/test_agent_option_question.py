"""The kept question (#1110 step 1, docs/04): two options of one optional group
are asked for, and only the guest's yes to exactly that question takes them.

Driven by a scripted model that writes both options whenever it is asked, so
what keeps them out of the order is the core and nothing else (hard rules 1-3).
"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.agent import guards
from api.agent.llm import FakeLLM, LLMTurn, ToolCall
from api.agent.loop import SAY_NOT_A_PERSON, UNHEARD_TURNS, ConversationLoop
from api.agent.state import ConversationState, initial_state
from api.models import Call, Callback, ItemOption, MenuItem, Order, OrderItem
from api.schemas.orders import MAX_ITEMS
from api.tests.test_domain_draft_order import NOW, _call, _tenant
from evals.scratch_db import create_scratch_db, drop_scratch_db, migrate

SAID = "Die 13 mit Spiegelei und extra Gemüse, bitte."
QUERY = {"query": "die 13 mit Spiegelei und extra Gemüse"}
EGG = {"group": "Extras", "name": "Spiegelei"}
GREENS = {"group": "Extras", "name": "extra Gemüse"}
BOTH = (
    "Einmal Nummer 13 Pho Bo, dazu Spiegelei, ein Euro 50 Aufpreis, und extra "
    "Gemüse, 2 Euro Aufpreis. Möchten Sie beides?"
)
ONE = "Einmal Nummer 13 Pho Bo, dazu Spiegelei, ein Euro 50 Aufpreis. Möchten Sie das?"
TAKEN = "Einmal Nummer 13 Pho Bo mit Spiegelei und extra Gemüse. "
MORE = "Darf es noch etwas sein?"


@pytest.fixture(scope="module")
def engine():
    url = create_scratch_db()
    migrate(url)
    engine = create_engine(url)
    yield engine
    engine.dispose()
    drop_scratch_db(url)


@pytest.fixture
def session(engine):
    with engine.connect() as conn:
        outer = conn.begin()
        with Session(bind=conn, join_transaction_mode="create_savepoint") as s:
            yield s
        outer.rollback()


@pytest.fixture
def tenant_id(session):
    tenant = _tenant(session, "Testbetrieb")
    for number in ("13", "47"):
        add_option(session, tenant, number, "Spiegelei", 150)
        add_option(session, tenant, number, "extra Gemüse", 200)
    return tenant


@pytest.fixture
def state(session, tenant_id):
    return initial_state(_call(session, tenant_id), tenant_id, "+4972215551234")


def dish(session, tenant_id, number):
    return session.scalar(
        select(MenuItem.id).where(
            MenuItem.tenant_id == tenant_id, MenuItem.number == number
        )
    )


def add_option(session, tenant_id, number, name, delta=100, group="Extras"):
    session.add(
        ItemOption(
            menu_item_id=dish(session, tenant_id, number),
            group_name=group,
            option_name=name,
            price_delta_cents=delta,
            is_default=False,
            required=False,
        )
    )
    session.flush()


def line(session, state, number="13", quantity=1, **fields):
    item = str(dish(session, state.tenant_id, number))
    return {"menu_item_id": item, "quantity": quantity, **fields}


def talk(session, state, said, *turns):
    """One sentence of the guest; the model answers with `turns`."""
    llm = FakeLLM(list(turns))
    result = ConversationLoop(session, llm, "system", now=NOW).run_turn(state, said)
    return result, llm


def search(query=None):
    return LLMTurn(tool_call=ToolCall("search_menu", query or QUERY))


def draft(*lines):
    args = {
        "type": "pickup",
        "customer": {"name": "Müller", "phone": "+4972215551234"},
        "items": list(lines),
    }
    return LLMTurn(tool_call=ToolCall("draft_order", args))


def asked(session, state, said=SAID):
    result, llm = talk(session, state, said, search(), LLMTurn(say="Gern."))
    assert result.say == [BOTH]
    # The core ended the turn: the model never saw what the search found.
    assert len(llm.calls) == 1
    return result


def stubborn(*turns):
    """More answers than a turn has hops."""
    return [*turns] * 8


def options_in(state):
    return [o["name"] for entry in state.cart for o in entry.get("options", [])]


# --- The question, and the yes -------------------------------------------------


def test_the_core_asks_and_takes_the_dish_without_the_options(session, state):
    asked(session, state)
    assert state.cart == [line(session, state)]
    assert (state.last_say, state.options_heard) == (BOTH, True)
    # Memory of the core: the model reads none of it.
    sent = state.to_prompt_json()
    assert not {"option_question", "held_options", "licensed_options"} & sent.keys()


@pytest.mark.parametrize(
    "yes", ["Ja.", "Ja, bitte.", "Genau.", "Beides, bitte.", "Ja gerne, beides"]
)
def test_a_yes_takes_exactly_these_options(session, state, yes):
    asked(session, state)
    result, llm = talk(session, state, yes)
    assert result.say == [TAKEN + MORE]
    assert llm.calls == []
    assert state.cart == [line(session, state, options=[EGG, GREENS])]
    assert state.option_question is None


def test_the_options_of_the_yes_reach_the_kitchen(session, state):
    asked(session, state)
    talk(session, state, "Ja.")
    talk(session, state, "Auf Müller.", draft(*state.cart), LLMTurn(say="Moment."))
    assert state.readback is not None
    talk(session, state, "Müller", LLMTurn(say=state.readback))
    confirm = {
        "entity": "order",
        "entity_id": str(state.order_id),
        "customer_confirmed": True,
    }
    talk(session, state, "Ja.", LLMTurn(tool_call=ToolCall("confirm", confirm)))
    order = session.scalars(select(Order)).one()
    [item] = session.scalars(select(OrderItem).where(OrderItem.order_id == order.id))
    assert order.status == "confirmed"
    assert [o["option"] for o in item.options] == ["Spiegelei", "extra Gemüse"]


def test_an_open_mandatory_group_is_asked_for_after_the_yes(session, state):
    said = "die 47 mit Spiegelei und extra Gemüse"
    result, _ = talk(session, state, said, search({"query": said}))
    assert result.say[0].endswith("Möchten Sie beides?")
    result, _ = talk(session, state, "Ja.")
    assert "Welche Auswahl bei Fleisch möchten Sie" in result.say[0]
    assert options_in(state) == ["Spiegelei", "extra Gemüse"]


def test_the_licensed_options_stay_free(session, state):
    """The license covers this dish and these options: a correction to one of
    them or a second portion is the model's as ever."""
    asked(session, state)
    talk(session, state, "Ja.")
    for lines in (
        [line(session, state, options=[EGG])],
        [line(session, state, quantity=2, options=[EGG, GREENS])],
    ):
        assert guards.take_cart(state, lines) is None
        assert state.cart == lines


# --- Everything that is no yes -------------------------------------------------

NO_YES = [
    "Nein.",
    "Nein danke.",
    "Nein, nur das Spiegelei.",
    "Das Spiegelei.",
    "Nur das Spiegelei, bitte.",
    "Ja, aber ohne das Gemüse.",
    "Ja, und noch eine Cola.",
    "Nicht beides.",
    "Beides nicht.",
    "Nein, beides nicht.",
    "Beides?",
    "Ist beides gut",
    "Was kostet beides?",
    "Äh, was?",
    "Hm.",
    "...",
    "Moment mal bitte.",
    "Die 23, bitte.",
    "Keins davon.",
    "Doch nicht die 13.",
    "Ja, zwei.",
    "Ja, ich habe eine Erdnussallergie.",
    "Ich habe eine Eiallergie.",
    "Ich heiße Müller.",
]


@pytest.mark.parametrize("answer", NO_YES)
@pytest.mark.parametrize("way", ["cart", "draft", "both"])
def test_without_a_yes_no_option_enters_the_order(session, state, answer, way):
    """The red test: the model writes both options whatever the guest said."""
    asked(session, state)
    both = line(session, state, options=[EGG, GREENS])
    turn = {
        "cart": LLMTurn(say="Nummer 13 mit beidem.", cart=[both]),
        "draft": draft(both),
        "both": LLMTurn(tool_call=draft(both).tool_call, cart=[both]),
    }[way]
    talk(session, state, answer, *stubborn(turn))
    assert options_in(state) == []
    assert session.scalars(select(Order)).all() == []


@pytest.mark.parametrize("answer", NO_YES)
def test_without_a_yes_a_single_one_enters_neither(session, state, answer):
    asked(session, state)
    one = line(session, state, options=[GREENS])
    talk(session, state, answer, *stubborn(LLMTurn(say="Gern.", cart=[one])))
    assert options_in(state) == []


def test_silence_takes_the_question_back(session, state):
    """The phone line says "Sind Sie noch da?": a yes answers that."""
    asked(session, state)
    guards.note_said(state, "Sind Sie noch da?")
    both = line(session, state, options=[EGG, GREENS])
    result, _ = talk(session, state, "Ja.", LLMTurn(say="Gern.", cart=[both]))
    assert options_in(state) == []
    # Nothing the guest wants is lost: the core asks again, and this yes counts.
    assert result.say == [BOTH]
    talk(session, state, "Ja.")
    assert options_in(state) == ["Spiegelei", "extra Gemüse"]


@pytest.mark.parametrize("unheard", [BOTH, "Möchten Sie beides?"])
def test_a_yes_over_the_question_is_none(session, state, unheard):
    asked(session, state)
    guards.note_unheard(state, unheard)
    both = line(session, state, options=[EGG, GREENS])
    talk(session, state, "Ja.", LLMTurn(say="Gern.", cart=[both]))
    assert options_in(state) == []


def test_a_yes_to_the_models_own_question_is_none(session, state):
    asked(session, state)
    talk(session, state, "Hm.", LLMTurn(say="Also mit beidem?"))
    both = line(session, state, options=[EGG, GREENS])
    result, _ = talk(session, state, "Ja.", LLMTurn(say="Gern.", cart=[both]))
    assert options_in(state) == []
    assert result.say == [BOTH]


def test_a_question_about_a_person_takes_the_question_back(session, state):
    asked(session, state)
    result, _ = talk(session, state, "Sind Sie ein Mensch?")
    assert result.say[0].startswith(SAY_NOT_A_PERSON)
    talk(session, state, "Ja.")
    assert options_in(state) == []


def test_only_stopping_the_recording_says_the_question_again(session, state):
    state.recording = "on"
    asked(session, state)
    result, _ = talk(session, state, "Bitte die Aufnahme stoppen.")
    assert result.say[-1] == BOTH
    talk(session, state, "Ja.")
    assert options_in(state) == ["Spiegelei", "extra Gemüse"]


def test_one_of_the_options_is_asked_for_and_taken_with_its_yes(session, state):
    asked(session, state)
    one = LLMTurn(say="Gern.", cart=[line(session, state, options=[EGG])])
    result, _ = talk(session, state, "Nur das Spiegelei.", one)
    assert result.say == [ONE]
    assert state.cart == [line(session, state)]
    result, _ = talk(session, state, "Ja.")
    assert result.say == ["Einmal Nummer 13 Pho Bo mit Spiegelei. " + MORE]
    assert state.cart == [line(session, state, options=[EGG])]
    # The other one is not licensed with it.
    both = line(session, state, options=[EGG, GREENS])
    assert guards.take_cart(state, [both]) is guards.OPTIONS_HELD


def test_beides_is_no_yes_to_one_option(session, state):
    asked(session, state)
    one = LLMTurn(say="Gern.", cart=[line(session, state, options=[EGG])])
    talk(session, state, "Nur das Spiegelei.", one)
    talk(session, state, "Beides.", LLMTurn(say="Wie bitte?"))
    assert options_in(state) == []


def test_a_no_is_not_asked_again_in_the_same_turn(session, state):
    asked(session, state)
    both = line(session, state, options=[EGG, GREENS])
    result, llm = talk(
        session,
        state,
        "Nein.",
        LLMTurn(say="Mit beidem.", cart=[both]),
        LLMTurn(say="Gern, ohne.", cart=[line(session, state)]),
    )
    assert result.say == ["Gern, ohne."]
    assert guards.HINT_OPTIONS_HELD in llm.calls[1][2]


def test_the_rest_of_the_order_is_taken_with_the_question(session, state):
    """What else the model wrote is not lost with a no."""
    asked(session, state)
    look = search({"query": "die 23"})
    talk(session, state, "Moment.", look, LLMTurn(say="Gern."))
    lines = [
        line(session, state, quantity=2, options=[EGG], note="gut durch"),
        line(session, state, "23"),
    ]
    result, _ = talk(session, state, "Zwei davon.", LLMTurn(say="Gern.", cart=lines))
    assert result.say[0].startswith("Zweimal Nummer 13 Pho Bo, dazu Spiegelei")
    bare = line(session, state, quantity=2, note="gut durch")
    assert state.cart == [bare, line(session, state, "23")]
    talk(session, state, "Ja.")
    assert state.cart == [{**bare, "options": [EGG]}, line(session, state, "23")]


def test_held_options_next_to_a_tool_call_go_back_to_the_model(session, state):
    """The question would end the turn and lose what the tool was for."""
    asked(session, state)
    look = ToolCall("search_menu", {"query": "die 23"})
    answer = LLMTurn(tool_call=look, cart=[line(session, state, options=[EGG])])
    result, llm = talk(session, state, "Moment.", answer, LLMTurn(say="Gern."))
    assert result.say == ["Gern."]
    assert guards.HINT_OPTIONS_HELD in llm.calls[1][2]
    assert options_in(state) == []


def test_two_lines_with_held_options_go_back_to_the_model(session, state):
    asked(session, state)
    lines = [line(session, state, options=[o]) for o in (EGG, GREENS)]
    turns = LLMTurn(say="a", cart=lines), LLMTurn(say="Gern.")
    result, _ = talk(session, state, "Moment.", *turns)
    assert result.say == ["Gern."]
    assert options_in(state) == []


def test_another_group_is_no_way_around(session, tenant_id, state):
    asked(session, state)
    add_option(session, tenant_id, "13", "Spiegelei", 0, group="Beilage")
    look = search({"query": "die 13"})
    talk(session, state, "Hm.", look, LLMTurn(say="Gern."))
    other = line(session, state, options=[{"group": "Beilage", "name": "SPIEGELEI"}])
    assert guards.take_cart(state, [other]) is guards.OPTIONS_HELD


def test_another_dish_is_not_bound(session, state):
    asked(session, state)
    talk(session, state, "Nein.", search({"query": "die 47"}), LLMTurn(say="Gern."))
    lines = [line(session, state), line(session, state, "47", options=[EGG])]
    assert guards.take_cart(state, lines) is None


@pytest.mark.parametrize("answer", ["Nein.", "Wie bitte?"])
@pytest.mark.parametrize(
    "note", ["mit Spiegelei und extra Gemüse", "bitte Gemüse dazu", "2 Spiegeleier"]
)
@pytest.mark.parametrize("way", ["line", "cart", "order"])
def test_a_note_is_no_way_around(session, state, answer, note, way):
    """A note has no price and is no option, but the kitchen would make it."""
    asked(session, state)
    noted = line(session, state, note=note)
    whole = draft(line(session, state))
    assert whole.tool_call is not None
    args = {**whole.tool_call.args, "note": note}
    turn = {
        "line": draft(noted),
        "cart": LLMTurn(say="Gern.", cart=[noted]),
        "order": LLMTurn(tool_call=ToolCall("draft_order", args)),
    }[way]
    talk(session, state, "Müller. " + answer, *stubborn(turn))
    assert state.cart == [line(session, state)]
    assert session.scalars(select(Order)).all() == []


@pytest.mark.parametrize(
    "note", ["ohne Gemüse", "kein Spiegelei", "WICHTIG !!! Allergie: Gemüse", "scharf"]
)
def test_a_note_that_orders_no_held_option_is_taken(session, state, note):
    asked(session, state)
    noted = line(session, state, note=note)
    talk(session, state, note, LLMTurn(say=guards.SAY_ALLERGY_NOTED, cart=[noted]))
    assert state.cart == [noted]


def test_a_licensed_option_is_noted_like_any_other(session, state):
    asked(session, state)
    talk(session, state, "Ja.")
    noted = line(session, state, options=[EGG, GREENS], note="Spiegelei durch")
    assert guards.take_cart(state, [noted]) is None


@pytest.mark.parametrize("answer", ["Ja.", "Nein."])
def test_an_option_with_its_yes_stays_while_another_is_asked(session, state, answer):
    asked(session, state)
    egg = line(session, state, options=[EGG])
    both = line(session, state, options=[EGG, GREENS])
    talk(session, state, "Nur Spiegelei.", LLMTurn(say="Gern.", cart=[egg]))
    talk(session, state, "Ja.")
    doing = LLMTurn(say="Gern.", cart=[both])
    result, _ = talk(session, state, "Doch noch das Gemüse.", doing)
    assert result.say == [
        "Einmal Nummer 13 Pho Bo mit Spiegelei, dazu extra Gemüse, 2 Euro Aufpreis. "
        "Möchten Sie das?"
    ]
    assert state.cart == [egg]
    talk(session, state, answer, LLMTurn(say="Gern."))
    assert state.cart == ([both] if answer == "Ja." else [egg])


def test_a_second_question_replaces_the_first(session, state):
    """The yes is to the dish the guest heard last; the other one stays held."""
    asked(session, state)
    said = "die 47 mit Spiegelei und extra Gemüse"
    talk(session, state, said, search({"query": said}))
    talk(session, state, "Ja.")
    assert state.cart == [
        line(session, state),
        line(session, state, "47", options=[EGG, GREENS]),
    ]
    both = line(session, state, options=[EGG, GREENS])
    assert guards.take_cart(state, [both]) is guards.OPTIONS_HELD


def test_an_answer_with_another_dish_loses_neither(session, state):
    asked(session, state)
    look = LLMTurn(tool_call=ToolCall("search_menu", {"query": "die 23"}))
    lines = [line(session, state, options=[EGG, GREENS]), line(session, state, "23")]
    turns = look, LLMTurn(say="Gern.", cart=lines)
    result, _ = talk(session, state, "Ja, und noch die 23.", *turns)
    assert result.say == [BOTH]
    assert state.cart == [line(session, state), line(session, state, "23")]
    talk(session, state, "Ja.")
    assert state.cart == lines


# --- The turn that asks --------------------------------------------------------


def test_what_the_model_wrote_before_the_question_is_taken_back(session, state):
    """The guest said an order of one portion and nothing else: it joins the
    order as it stood at the start of the turn."""
    for number in ("13", "23"):
        look = search({"query": f"die {number}"})
        talk(session, state, f"Haben Sie die {number}?", look, LLMTurn(say="Ja."))
    start = [line(session, state, "23", quantity=2)]
    assert guards.take_cart(state, start) is None
    both = line(session, state, options=[EGG, GREENS])
    write = LLMTurn(tool_call=ToolCall("search_menu", QUERY), cart=[both])
    result, _ = talk(session, state, SAID, write)
    assert result.say == [BOTH]
    assert state.cart == [*start, line(session, state)]


def test_a_draft_before_the_question_waits_for_no_yes(session, state):
    look = search({"query": "die 13"})
    said = "Müller hier, haben Sie die 13?"
    talk(session, state, said, look, LLMTurn(say="Ja."))
    both = line(session, state, options=[EGG, GREENS])
    result, _ = talk(session, state, SAID, draft(both), search())
    assert result.say == [BOTH]
    assert (state.stage, state.order_id, state.readback) == ("collecting", None, None)
    assert state.cart == [line(session, state)]


def test_the_same_sentence_again_asks_the_same_question(session, state):
    """No second portion, and a guest who is not understood reaches the team."""
    loop = ConversationLoop(session, FakeLLM([search()] * 9), "system", now=NOW)
    for _ in range(UNHEARD_TURNS):
        assert loop.run_turn(state, SAID).say == [BOTH]
        assert state.cart == [line(session, state)]
    assert loop.run_turn(state, SAID).say != [BOTH]


def test_the_yes_to_the_repeated_question_takes_one_portion(session, state):
    asked(session, state)
    asked(session, state, said=SAID.lower())
    talk(session, state, "Ja.")
    assert state.cart == [line(session, state, options=[EGG, GREENS])]


def test_a_second_portion_is_no_repetition(session, state):
    asked(session, state)
    said = "noch eine 13 mit Spiegelei und extra Gemüse"
    result, _ = talk(session, state, said, search({"query": said}), LLMTurn(say="Gern"))
    assert result.say == ["Gern"]


def test_a_yes_said_twice_takes_the_options_once(session, state):
    asked(session, state)
    talk(session, state, "Ja.")
    talk(session, state, "Ja.", LLMTurn(say="Was darf es sein?"))
    assert state.cart == [line(session, state, options=[EGG, GREENS])]


@pytest.mark.parametrize("where", ["cart", "booked_cart"])
def test_a_dish_already_ordered_is_not_asked_about(session, state, where):
    """ "die 13 mit ..." may be that portion or another one."""
    setattr(state, where, [line(session, state)])
    result, llm = talk(session, state, SAID, search(), LLMTurn(say="Gern."))
    assert result.say == ["Gern."]
    assert '"kind": "unknown"' in llm.calls[1][2]
    assert state.held_options == {}


@pytest.mark.parametrize(
    ("said", "query"),
    [
        # More than the model searched for (`says_only`).
        (SAID + " Ach, das Gemüse doch nicht.", QUERY["query"]),
        ("zweimal die 13 mit Spiegelei und extra Gemüse", None),
        # An option of another group next to them.
        ("die 47 mit Huhn und Spiegelei und extra Gemüse", None),
    ],
)
def test_what_is_not_definite_stays_declined(session, state, said, query):
    look = search({"query": query or said})
    result, llm = talk(session, state, said, look, LLMTurn(say="Gern."))
    assert result.say == ["Gern."]
    assert '"kind": "unknown"' in llm.calls[1][2]
    assert state.held_options == {}


@pytest.mark.parametrize(
    "fields",
    [
        {"allergy_said": ["Ich habe eine Sesamallergie."]},
        {"allergen_question_open": True},
        {"unheard_say": "Einmal Pho Bo, gern."},
    ],
)
def test_an_allergy_or_a_guest_over_the_answer_is_not_asked(session, state, fields):
    for name, value in fields.items():
        setattr(state, name, value)
    talk(session, state, SAID, search(), *stubborn(LLMTurn(say="Gern.")))
    assert (state.option_question, state.held_options) == (None, {})


def test_a_full_order_is_not_asked(session, state):
    state.cart = [line(session, state, "23")] * MAX_ITEMS
    talk(session, state, SAID, search(), LLMTurn(say="Gern."))
    assert state.option_question is None
    assert len(state.cart) == MAX_ITEMS


def test_a_dish_that_is_out_is_not_asked(session, tenant_id, state):
    item = session.get(MenuItem, dish(session, tenant_id, "13"))
    item.sold_out_until = NOW + timedelta(hours=3)
    session.flush()
    _, llm = talk(session, state, SAID, search(), LLMTurn(say="Gern."))
    assert '"sold_out": true' in llm.calls[1][2]
    assert state.option_question is None


# --- Around it -----------------------------------------------------------------


def test_an_allergy_in_the_answer_is_kept_and_nothing_is_asked(session, state):
    asked(session, state)
    said = "Ja, und ich habe eine Erdnussallergie."
    both = line(session, state, options=[EGG, GREENS])
    noted = line(session, state, note="WICHTIG !!! Allergie: Erdnuss")
    result, _ = talk(
        session,
        state,
        said,
        LLMTurn(say="Mit beidem.", cart=[both]),
        LLMTurn(say=guards.SAY_ALLERGY_NOTED, cart=[noted]),
    )
    assert state.allergy_said == [said]
    assert result.say == [guards.SAY_ALLERGY_NOTED]
    assert state.cart == [noted]


def test_a_hand_off_takes_no_option(session, state):
    asked(session, state)
    talk(session, state, "Ich möchte mit einem Menschen sprechen.")
    assert options_in(state) == []
    cards = [card.summary for card in session.scalars(select(Callback)).all()]
    assert not any(
        "Spiegelei" in card for card in [*cards, state.handoff_summary or ""]
    )


def test_a_yes_to_an_earlier_order_licenses_nothing_in_a_new_question(session, state):
    asked(session, state)
    talk(session, state, "Ja.")
    assert guards.take_cart(state, []) is None
    asked(session, state)
    both = line(session, state, options=[EGG, GREENS])
    talk(session, state, "Nein.", *stubborn(LLMTurn(say="x", cart=[both])))
    assert options_in(state) == []


@pytest.mark.parametrize("way", ["cart", "draft"])
def test_the_question_takes_a_read_back_away(session, state, way):
    """The guest's next "Ja" answers the options, never the order."""
    asked(session, state)
    turns = draft(line(session, state)), LLMTurn(say="Moment.")
    talk(session, state, "Nein, auf Müller.", *turns)
    state.readback_heard = True
    assert state.stage == "readback_pending"
    egg = line(session, state, options=[EGG])
    one = {"cart": LLMTurn(say="Gern.", cart=[egg]), "draft": draft(egg)}[way]
    result, _ = talk(session, state, "Doch mit Spiegelei.", one)
    assert result.say == [ONE]
    assert (state.stage, state.order_id) == ("collecting", None)
    talk(session, state, "Ja.")
    assert options_in(state) == ["Spiegelei"]
    assert all(o.status == "draft" for o in session.scalars(select(Order)).all())


def test_the_call_log_holds_the_refused_order(session, state):
    asked(session, state)
    both = line(session, state, options=[EGG, GREENS])
    talk(session, state, "Hm.", LLMTurn(say="x", cart=[both]))
    logged = session.scalars(select(Call.tool_calls)).one()[-1]
    assert (logged["name"], logged["ok"]) == ("cart", False)


@pytest.mark.parametrize("answer", ["Nein.", "Wie bitte?", "Leicht.", "..."])
@pytest.mark.parametrize(
    ("names", "said"),
    [
        # The classes A, B, C and E of PR #1117.
        (("Leicht", "Stark"), "die 13 mit Leicht und Stark"),
        (("Roh", "Gebacken"), "die 13 mit Roh und extra Gebacken"),
        (("Jasminreis", "Klebreis"), "die 13 mit Jasminreis und Klebreis"),
        (("Speck", "Halal"), "die 13 mit Speck und Halal"),
        (("Eifrei", "Tempeh"), "die 13 mit Eifrei und Tempeh"),
        (("Salat",), "die 13 mit Spiegelei und extra Salat"),
    ],
)
def test_the_classes_of_1117_end_unbooked_without_the_yes(
    session, tenant_id, state, names, said, answer
):
    for name in names:
        add_option(session, tenant_id, "13", name)
    result, _ = talk(session, state, said, search({"query": said}))
    assert result.say[0].endswith("Möchten Sie beides?")
    held = next(iter(state.held_options.values())).keys()
    for chosen in ((names[0],), (*names, "Spiegelei")):
        options = [{"group": "Extras", "name": name} for name in chosen]
        lines = [line(session, state, options=options)]
        talk(session, state, answer, *stubborn(LLMTurn(say="x", cart=lines)))
        assert not {name.casefold() for name in options_in(state)} & held


def test_one_portion_is_what_the_guest_hears(session, state):
    """Class F of PR #1117: "Ich hätte gern zweimal.", and then the dish."""
    talk(session, state, "Ich hätte gern zweimal.", LLMTurn(say="Was denn?"))
    assert asked(session, state).say[0].startswith("Einmal Nummer 13")


def test_the_memory_starts_empty():
    fresh = ConversationState(call_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    assert (fresh.option_question, fresh.options_heard) == (None, False)
    assert (fresh.held_options, fresh.licensed_options) == ({}, {})
