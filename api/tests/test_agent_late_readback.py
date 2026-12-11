"""The late read-back (Qwen4 race of 10.12.2026): with the pickup's dishes,
the guest's name and number known and no draft, a question the model asks
instead of `draft_order` is refused once (`guards.late_read_back`)."""

import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.agent.dispatch import ToolResult
from api.agent.guards import HINT_LATE_READBACK, note_said
from api.agent.llm import FakeLLM, LLMTurn, ToolCall
from api.agent.loop import ConversationLoop
from api.agent.state import apply_tool_result, initial_state
from api.models import MenuItem, Order
from api.tests.test_domain_draft_order import NOW, _call, _tenant

PHONE = "+4972215551234"
CLOSING = "Möchten Sie noch etwas bestellen oder kann ich die Abholung so aufgeben?"


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session):
    return _tenant(session, "Testbetrieb")


def item_id(session, tenant_id, number):
    return str(
        session.scalar(
            select(MenuItem.id).where(
                MenuItem.tenant_id == tenant_id, MenuItem.number == number
            )
        )
    )


def found(state, item, number, name, required=()):
    apply_tool_result(
        state,
        "search_menu",
        ToolResult(
            ok=True,
            data={
                "match_type": "exact_number",
                "results": [
                    {
                        "menu_item_id": item,
                        "number": number,
                        "name": name,
                        "price_cents": 1190,
                        "sold_out": False,
                        "option_groups": [
                            {"group": group, "required": True, "options": []}
                            for group in required
                        ],
                    }
                ],
            },
        ),
    )


@pytest.fixture
def pho(session, tenant_id):
    return item_id(session, tenant_id, "13")


@pytest.fixture
def state(session, tenant_id, pho):
    """A pickup of one Pho Bo, the number from the caller ID, no name yet."""
    state = initial_state(_call(session, tenant_id), tenant_id, PHONE)
    state.intent = "pickup"
    found(state, pho, "13", "Pho Bo")
    state.cart = [{"menu_item_id": pho, "quantity": 1}]
    return state


def draft(pho):
    return ToolCall(
        "draft_order",
        {
            "type": "pickup",
            "customer": {"name": "Müller", "phone": PHONE},
            "items": [{"menu_item_id": pho, "quantity": 1}],
        },
    )


def test_closing_question_with_everything_known_is_refused_for_the_draft(
    session, state, pho
):
    """The traced case: the guest gives the last detail, the model asks its
    own closing question. The core refuses it, the model drafts, and the
    guest hears the read-back in this turn, not one later."""
    llm = FakeLLM(
        [
            LLMTurn(say=CLOSING, state_patch={"guest_name": "Müller"}),
            LLMTurn(tool_call=draft(pho)),
            LLMTurn(say="Eine Pho Bo zur Abholung auf Müller. Passt das so?"),
        ]
    )

    result = ConversationLoop(session, llm, "system", now=NOW).run_turn(
        state, "Auf Müller bitte."
    )

    assert result.say == ["Eine Pho Bo zur Abholung auf Müller. Passt das so?"]
    assert json.loads(llm.calls[1][2]) == {
        "tool": "say",
        "ok": False,
        "error_code": "conflict",
        "hint": HINT_LATE_READBACK,
    }
    assert llm.calls[1][1]["called"] == ["say"]
    assert state.readback is not None
    assert session.scalars(select(Order.id)).one() == state.order_id


def test_a_model_that_asks_again_is_heard_the_second_time(session, state):
    """Refused once per turn: a model that insists is not trapped in hops."""
    state.slots["guest_name"] = "Müller"
    llm = FakeLLM([LLMTurn(say=CLOSING), LLMTurn(say="Soll ich aufgeben?")])

    result = ConversationLoop(session, llm, "system", now=NOW).run_turn(
        state, "Ja, genau."
    )

    assert result.say == ["Soll ich aufgeben?"]
    assert state.readback is None


def _passes(session, state, guest, *turns):
    """The model's last sentence is spoken as it is, with no refusal."""
    llm = FakeLLM(list(turns))
    result = ConversationLoop(session, llm, "system", now=NOW).run_turn(state, guest)
    assert result.say == [turns[-1].say]
    assert all("say" not in call[1].get("called", []) for call in llm.calls)


def test_a_statement_is_no_closing_question(session, state):
    state.slots["guest_name"] = "Müller"
    _passes(
        session,
        state,
        "Ist das eine Suppe?",
        LLMTurn(say="Ja, die Pho Bo ist eine Suppe."),
    )


def test_without_the_guests_name_the_model_asks_for_it(session, state):
    _passes(
        session,
        state,
        "Das wars.",
        LLMTurn(say="Auf welchen Namen darf ich die Bestellung notieren?"),
    )


def test_without_a_number_the_model_asks_for_it(session, tenant_id, pho):
    state = initial_state(_call(session, tenant_id), tenant_id, None)
    state.intent = "pickup"
    found(state, pho, "13", "Pho Bo")
    state.cart = [{"menu_item_id": pho, "quantity": 1}]
    state.slots["guest_name"] = "Müller"
    _passes(
        session,
        state,
        "Das wars.",
        LLMTurn(say="Unter welcher Nummer mit Vorwahl erreichen wir Sie?"),
    )


def test_an_open_mandatory_option_is_asked_before_the_draft(session, tenant_id, state):
    ente = item_id(session, tenant_id, "47")
    found(state, ente, "47", "Ente knusprig", required=["Fleisch"])
    state.cart.append({"menu_item_id": ente, "quantity": 1})
    state.slots["guest_name"] = "Müller"
    _passes(
        session,
        state,
        "Das wars.",
        LLMTurn(say="Die Ente mit Ente oder mit Huhn?"),
    )


def test_a_guest_still_adding_dishes_hears_the_question(session, state, pho):
    """The guest changes the order in this turn: "Noch etwas?" is the pace
    of ordering, the read-back follows once they are done."""
    state.slots["guest_name"] = "Müller"
    _passes(
        session,
        state,
        "Doch zwei Pho Bo.",
        LLMTurn(
            say="Zwei Pho Bo, gern. Darf es noch etwas sein?",
            cart=[{"menu_item_id": pho, "quantity": 2}],
        ),
    )


def test_a_guest_question_answered_from_a_tool_is_heard(session, state):
    state.slots["guest_name"] = "Müller"
    _passes(
        session,
        state,
        "Was kostet die 13?",
        LLMTurn(tool_call=ToolCall("search_menu", {"query": "13"})),
        LLMTurn(say="Die Pho Bo kostet 11,90 Euro. Soll ich die Bestellung aufgeben?"),
    )


def test_the_goodbye_after_a_booking_is_heard(session, state):
    """As `confirm` leaves the state: the booked lines moved out of the cart."""
    state.slots["guest_name"] = "Müller"
    state.stage = "confirmed"
    state.booked_cart, state.cart = state.cart, []
    _passes(
        session,
        state,
        "Danke.",
        LLMTurn(say="Kann ich sonst noch etwas für Sie tun?"),
    )


def test_a_closing_call_with_an_order_left_is_not_drafted(session, state):
    """A call handed to the team with a callback keeps its cart: talking on
    would address the guest after the goodbye (`CLOSING_STAGES`)."""
    state.slots["guest_name"] = "Müller"
    state.stage = "callback"
    _passes(
        session,
        state,
        "Danke.",
        LLMTurn(say="Kann ich sonst noch etwas für Sie tun?"),
    )


def test_a_draft_read_back_waits_for_its_yes(session, state):
    """With a draft read out the guest's yes is what counts, the guard is
    off: no second draft for a question about it."""
    state.slots["guest_name"] = "Müller"
    state.readback = "Eine Pho Bo zur Abholung auf Müller. Passt das so?"
    state.stage = "readback_pending"
    note_said(state, state.readback)
    _passes(
        session,
        state,
        "Wie bitte?",
        LLMTurn(say="Eine Pho Bo zur Abholung auf Müller. Passt das so?"),
    )


def test_a_delivery_is_left_to_the_model(session, state):
    state.intent = "delivery"
    state.slots["guest_name"] = "Müller"
    _passes(
        session,
        state,
        "Das wars.",
        LLMTurn(say="An welche Adresse sollen wir liefern?"),
    )


@pytest.mark.parametrize(
    "guest",
    [
        "Ich habe eine Allergie.",
        # A health word without an allergy word: the prompt asks the same
        # question for "darf kein" (deep review).
        "Mein Sohn darf keine Nüsse essen.",
    ],
)
def test_an_allergy_turn_keeps_the_kitchen_question(session, state, guest):
    state.slots["guest_name"] = "Müller"
    _passes(session, state, guest, LLMTurn(say="Worauf genau soll die Küche achten?"))


def test_a_wish_the_core_turned_down_is_answered_by_the_model(session, state):
    """A refused `cart` is the guest's wish turned down: the model's question
    about it is heard, the old order is not drafted over it (deep review)."""
    state.slots["guest_name"] = "Müller"
    _passes(
        session,
        state,
        "Und noch die Ente.",
        LLMTurn(
            say="Die Ente, gern. Darf es noch etwas sein?",
            cart=[
                *state.cart,
                {"menu_item_id": "00000000-0000-0000-0000-000000000047", "quantity": 1},
            ],
        ),
        LLMTurn(say="Welche Ente meinen Sie?"),
    )


@pytest.mark.parametrize(
    "slots",
    [
        {"street": "Hauptstraße"},
        {"postal_code": "76133"},
        {"party_size": 4},
        {"reserved_for": "2026-09-18T19:30"},
    ],
)
def test_a_delivery_or_table_the_intent_missed_keeps_its_questions(
    session, state, slots
):
    """`note_intent` keeps a pickup when the guest turns to a delivery or a
    table without the words it knows (deep review)."""
    state.slots.update(guest_name="Müller", **slots)
    _passes(session, state, "Und dann noch.", LLMTurn(say="Und die Hausnummer?"))


def test_no_refusal_without_hops_left_for_the_draft(session, state):
    """Four refused sentences leave two hops: too few for the draft and its
    read-back, so the question is said instead of ending in the outage."""
    state.slots["guest_name"] = "Müller"
    claim = LLMTurn(say="Ihre Bestellung ist bestätigt.")
    _passes_after(session, state, "Ja, genau.", [claim] * 4, LLMTurn(say=CLOSING))


def test_an_allergy_call_keeps_a_hop_for_the_noted_draft(session, state):
    """With an allergy said earlier the first draft may come back once for
    its note (`unnoted_allergy`): three refused sentences leave three hops,
    one too few for draft, second draft and read-back (sweep of the deep
    review)."""
    state.slots["guest_name"] = "Müller"
    state.allergy_said = ["Ich habe eine Nussallergie."]
    claim = LLMTurn(say="Ihre Bestellung ist bestätigt.")
    _passes_after(session, state, "Ja, genau.", [claim] * 3, LLMTurn(say=CLOSING))


def test_no_refusal_without_time_left_for_the_draft(session, state):
    """A model that took four of the ten seconds for its question would need
    eight more for the draft and the read-back: the question is said."""
    state.slots["guest_name"] = "Müller"
    clock = [0.0]

    class SlowLLM(FakeLLM):
        def next_turn(self, *args, **kwargs):
            clock[0] += 4.0
            return super().next_turn(*args, **kwargs)

    llm = SlowLLM([LLMTurn(say=CLOSING)])
    loop = ConversationLoop(
        session,
        llm,
        "system",
        now=NOW,
        turn_deadline_seconds=10,
        clock=lambda: clock[0],
    )

    assert loop.run_turn(state, "Ja, genau.").say == [CLOSING]


def test_the_refusal_waits_for_a_fast_model_too(session, state, pho):
    """The same deadline with a model at one second a hop: room enough, the
    question is refused for the draft as without a deadline."""
    clock = [0.0]

    class FastLLM(FakeLLM):
        def next_turn(self, *args, **kwargs):
            clock[0] += 1.0
            return super().next_turn(*args, **kwargs)

    llm = FastLLM(
        [
            LLMTurn(say=CLOSING, state_patch={"guest_name": "Müller"}),
            LLMTurn(tool_call=draft(pho)),
            LLMTurn(say="Eine Pho Bo zur Abholung auf Müller. Passt das so?"),
        ]
    )
    loop = ConversationLoop(
        session,
        llm,
        "system",
        now=NOW,
        turn_deadline_seconds=10,
        clock=lambda: clock[0],
    )

    result = loop.run_turn(state, "Auf Müller bitte.")

    assert result.say == ["Eine Pho Bo zur Abholung auf Müller. Passt das so?"]
    assert state.readback is not None


def _passes_after(session, state, guest, before, last):
    llm = FakeLLM([*before, last])
    result = ConversationLoop(session, llm, "system", now=NOW).run_turn(state, guest)
    assert result.say == [last.say]
    assert state.readback is None
