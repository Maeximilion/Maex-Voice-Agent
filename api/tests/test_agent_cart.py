"""The order in the conversation state (T-2.4): what a model may keep across turns.

A real model gets the compact state and one input per turn, never a transcript.
A dish found in one turn is gone in the next unless the state carries it. The
model writes the order (`LLMTurn.cart`), the core decides whether it takes it
(`guards.take_cart`, CLAUDE.md §2 rules 1 to 3).

First part without a database, on state and guards. Second part through the
loop with a menu, driven by a model that reads nothing but the state.
"""

import json
import uuid

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.agent.dispatch import SAY_ALLERGY_SCOPE, ToolResult
from api.agent.guards import (
    HINT_CART_FORM,
    HINT_CART_ITEM,
    HINT_CART_OPTION,
    HINT_CART_SOLD_OUT,
    HINT_DRAFT_DIFFERS,
    HINT_NOTE_OPTION,
    SAY_ALLERGY_NOTED,
    begin_turn,
    note_said,
    refusal,
    take_cart,
    with_the_guests_words,
)
from api.agent.llm import (
    ORDER_FORMAT,
    OUTPUT_FORMAT,
    ChatCompletionsLLM,
    FakeLLM,
    LLMTurn,
    ToolCall,
    parse_turn,
)
from api.agent.loop import ConversationLoop
from api.agent.state import (
    GUEST_SLOTS,
    ConversationState,
    apply_tool_result,
    initial_state,
)
from api.models import Call, MenuItem, Order, OrderItem
from api.schemas.orders import MAX_ITEMS
from api.tests.test_domain_draft_order import NOW, _call, _tenant

ENTE = str(uuid.uuid4())
PHO = str(uuid.uuid4())
SUPPE = str(uuid.uuid4())

CARD = {
    ENTE: ("47", "Ente knusprig"),
    PHO: ("13", "Pho Bo"),
    SUPPE: ("12", "Wan-Tan-Suppe"),
}
FLEISCH = {
    "group": "Fleisch",
    "required": True,
    "options": [
        {"name": "Ente", "price_delta_cents": 0, "default": True},
        {"name": "Huhn", "price_delta_cents": -100, "default": False},
    ],
}
SAUCE = {
    "group": "Sauce",
    "required": False,
    "options": [{"name": "Erdnuss", "price_delta_cents": 50, "default": False}],
}


def new_state(**fields):
    return ConversationState(call_id=uuid.uuid4(), tenant_id=uuid.uuid4(), **fields)


def hit(item_id, **fields):
    number, name = CARD[item_id]
    return {
        "menu_item_id": item_id,
        "number": number,
        "name": name,
        "price_cents": 1550,
        "sold_out": False,
        **fields,
    }


def searched(state, *item_ids, match_type="exact_number", **fields):
    data = {"match_type": match_type, "results": [hit(i, **fields) for i in item_ids]}
    apply_tool_result(state, "search_menu", ToolResult(ok=True, data=data))


def line(item_id, quantity=1, **fields):
    return {"menu_item_id": item_id, "quantity": quantity, **fields}


# Names no dish on purpose: a read-back also counts as naming offered dishes.
READ_OUT = "Ihre Bestellung zur Abholung, auf den Namen Müller. Passt das so?"


def order_read_back(state, *lines):
    """A state in which an order with these lines was read to the guest."""
    order_id = uuid.uuid4()
    apply_tool_result(
        state,
        "draft_order",
        ToolResult(ok=True, data={"order_id": str(order_id), "readback": READ_OUT}),
        {"type": "pickup", "items": list(lines)},
    )
    assert state.stage == "readback_pending"
    # Read to the guest means spoken: without the sentence a yes confirms
    # nothing (guards.note_said, #251).
    note_said(state, READ_OUT)
    return str(order_id)


# --- Rule 2: only dishes a search delivered get into the order -----------------


def test_cart_with_a_dish_from_a_clear_match_is_taken():
    state = new_state()
    searched(state, ENTE)

    assert take_cart(state, [line(ENTE, 2)]) is None

    assert state.cart == [line(ENTE, 2)]
    assert state.to_prompt_json()["cart"] == [
        {**line(ENTE, 2), "number": "47", "name": "Ente knusprig"}
    ]


def test_cart_with_an_id_no_search_delivered_is_refused():
    state = new_state()
    searched(state, ENTE)
    take_cart(state, [line(ENTE)])

    refused = take_cart(state, [line(ENTE), line(SUPPE)])

    assert refused is not None
    assert refused.ok is False
    assert refused.hint == HINT_CART_ITEM
    # Whole or not at all: the line that was fine is not taken either.
    assert state.cart == [line(ENTE)]


def test_cart_with_a_candidate_the_guest_never_heard_is_refused():
    """The model picks from an unclear result itself. The dish is usable once
    the guest was asked by name, as for draft_order."""
    state = new_state()
    searched(state, ENTE, PHO, match_type="ambiguous")

    assert take_cart(state, [line(ENTE)]) is not None
    assert state.cart == []

    note_said(state, "Meinen Sie Nummer 47 Ente knusprig oder Nummer 13 Pho Bo?")
    assert take_cart(state, [line(ENTE)]) is None


@pytest.mark.parametrize(
    "cart",
    [
        "zweimal die 47",
        {"menu_item_id": ENTE, "quantity": 1},
        [{"quantity": 2}],
        [line(ENTE, 0)],
        [line(ENTE, "viele")],
        [line("die-47")],
        [line(ENTE)] * (MAX_ITEMS + 1),
    ],
)
def test_cart_in_another_form_than_order_items_is_refused(cart):
    state = new_state()
    searched(state, ENTE)

    refused = take_cart(state, cart)

    assert refused is not None
    assert refused.error_code == "invalid_input"
    assert refused.hint is not None
    assert refused.hint.startswith(HINT_CART_FORM)
    assert state.cart == []


def test_refusal_names_the_field_but_never_what_the_guest_said():
    state = new_state()
    searched(state, ENTE)
    note = "Allergie gegen Erdnuss, Frau Müller " * 10

    refused = take_cart(state, [line(ENTE, note=note)])

    assert refused is not None
    assert refused.hint is not None
    assert "note" in refused.hint
    assert "Müller" not in refused.hint


# --- Rule 1: what the model reads about a dish comes from the search -----------


def test_labels_and_prices_a_model_writes_are_not_kept():
    state = new_state()
    searched(state, ENTE)

    take_cart(
        state,
        [
            {
                **line(ENTE),
                "name": "Ente gratis",
                "number": "1",
                "price_cents": 0,
                "open": [],
            }
        ],
    )

    assert state.cart == [line(ENTE)]
    shown = state.to_prompt_json()["cart"][0]
    assert shown["name"] == "Ente knusprig"
    assert shown["number"] == "47"
    assert "price_cents" not in shown


def test_same_order_in_another_spelling_is_the_same_cart():
    state = new_state()
    searched(state, ENTE)
    take_cart(state, [line(ENTE, 2)])

    take_cart(state, [line(ENTE.upper(), "2", options=[], note="  ")])

    assert state.cart == [line(ENTE, 2)]


def test_open_names_the_mandatory_groups_without_a_choice():
    state = new_state()
    searched(state, ENTE, option_groups=[FLEISCH, SAUCE])

    take_cart(state, [line(ENTE)])
    # Mandatory only, names only: no price goes back into the prompt.
    assert state.to_prompt_json()["cart"][0]["open"] == [
        {"group": "Fleisch", "options": ["Ente", "Huhn"]}
    ]

    take_cart(state, [line(ENTE, options=[{"group": "fleisch", "name": "Huhn"}])])
    assert "open" not in state.to_prompt_json()["cart"][0]


# --- Only the order goes back to the model -------------------------------------


def test_dish_that_is_not_in_the_order_never_goes_back_to_the_model():
    """Seen on a real model with a first version that also showed what a
    search had found: the candidate the guest had not chosen stayed in sight,
    and two turns later the model put it into the order. A dish reaches the
    next turn only as a line of the order: neither the other candidate of an
    answered question nor a clear hit that was not taken up.

    The question itself is in sight for the one turn that answers it
    (`last_say`), by name and card number and without an id, and is gone with
    the sentence that ends that turn."""
    state = new_state()
    searched(state, SUPPE)
    searched(state, ENTE, PHO, match_type="ambiguous")
    note_said(state, "Meinen Sie Nummer 47 Ente knusprig oder Nummer 13 Pho Bo?")

    take_cart(state, [line(PHO)])
    assert ENTE not in str(state.to_prompt_json())
    note_said(state, "Alles klar, Nummer 13. Darf es noch etwas sein?")

    shown = str(state.to_prompt_json())
    assert PHO in shown
    assert ENTE not in shown
    assert "Ente knusprig" not in shown
    assert SUPPE not in shown


# --- Rule 3: a changed order is no longer the one that was read back ----------


def test_draft_order_makes_its_items_the_cart():
    """Also when the model drafted without writing `cart` first: a correction
    after the readback starts from the lines that were read out."""
    state = new_state()
    searched(state, ENTE)

    order_read_back(state, line(ENTE, 2))

    assert state.cart == [line(ENTE, 2)]


def test_changed_cart_after_the_readback_drops_the_draft():
    state = new_state()
    searched(state, ENTE)
    order_id = order_read_back(state, line(ENTE, 2))
    start = begin_turn(state)

    take_cart(state, [line(ENTE, 3)])

    assert state.stage == "collecting"
    assert state.order_id is None
    confirm = ToolCall("confirm", {"entity": "order", "entity_id": order_id})
    assert refusal(state, start, "Ja", confirm) is not None


def test_same_cart_after_the_readback_keeps_the_draft():
    """A model that repeats the order with its answer changes nothing."""
    state = new_state()
    searched(state, ENTE)
    order_id = order_read_back(state, line(ENTE, 2))
    start = begin_turn(state)

    take_cart(state, [{**line(ENTE, 2), "number": "47", "name": "Ente knusprig"}])

    assert state.stage == "readback_pending"
    confirm = ToolCall("confirm", {"entity": "order", "entity_id": order_id})
    assert refusal(state, start, "Ja", confirm) is None


def test_same_cart_in_another_order_keeps_the_draft():
    """The sequence of lines and of options is no part of an order (Codex PR
    #237, P2): a model that repeats the order the other way round with its
    `confirm` has changed nothing, and the yes must not cost a second
    readback. The state keeps the sequence that was read out."""
    state = new_state()
    searched(state, ENTE, option_groups=[FLEISCH, SAUCE])
    searched(state, PHO)
    sauces = [
        {"group": "Sauce", "name": "Erdnuss"},
        {"group": "Fleisch", "name": "Huhn"},
    ]
    read_out = [line(ENTE, options=sauces), line(PHO, 2)]
    order_id = order_read_back(state, *read_out)
    start = begin_turn(state)

    take_cart(state, [line(PHO, 2), line(ENTE, options=sauces[::-1])])

    assert state.stage == "readback_pending"
    assert state.cart == read_out
    confirm = ToolCall("confirm", {"entity": "order", "entity_id": order_id})
    assert refusal(state, start, "Ja", confirm) is None


def test_the_booked_order_sent_again_stays_booked():
    """#207 (Codex PR #347): after `confirm` the cart is empty, and a model
    that repeats the booked order made it the open order again; a later
    handover then told the guest it was not placed."""
    state = new_state()
    searched(state, ENTE)
    order_read_back(state, line(ENTE, 2))
    apply_tool_result(
        state, "confirm", ToolResult(ok=True, data={"status": "confirmed"})
    )

    take_cart(state, [line(ENTE, 2)])

    assert state.cart == []
    assert state.stage == "confirmed"


def test_a_new_order_after_the_booked_one_is_taken():
    state = new_state()
    searched(state, ENTE)
    order_read_back(state, line(ENTE, 2))
    apply_tool_result(
        state, "confirm", ToolResult(ok=True, data={"status": "confirmed"})
    )

    take_cart(state, [line(ENTE, 3)])

    assert state.cart == [line(ENTE, 3)]


def test_a_new_order_corrected_to_the_booked_one_is_taken():
    """Codex PR #415: a new order after the booked one, corrected back to the
    booked lines, was ignored and kept its old quantity."""
    state = new_state()
    searched(state, ENTE)
    order_read_back(state, line(ENTE, 2))
    apply_tool_result(
        state, "confirm", ToolResult(ok=True, data={"status": "confirmed"})
    )
    take_cart(state, [line(ENTE, 3)])

    take_cart(state, [line(ENTE, 2)])

    assert state.cart == [line(ENTE, 2)]


def test_same_option_in_another_spelling_keeps_the_draft():
    """draft_order compares group and option without case and repeated
    spaces (`option_key`); the cart has to agree, or "huhn" for "Huhn" next
    to the yes would cost a second readback (Codex PR #237, P2)."""
    state = new_state()
    searched(state, ENTE, option_groups=[FLEISCH, SAUCE])
    order_id = order_read_back(
        state, line(ENTE, options=[{"group": "Fleisch", "name": "Huhn"}])
    )
    start = begin_turn(state)

    take_cart(state, [line(ENTE, options=[{"group": "fleisch", "name": " huhn"}])])

    assert state.stage == "readback_pending"
    confirm = ToolCall("confirm", {"entity": "order", "entity_id": order_id})
    assert refusal(state, start, "Ja", confirm) is None


def test_same_dishes_in_other_quantities_are_a_changed_cart():
    state = new_state()
    searched(state, ENTE)
    searched(state, PHO)
    order_read_back(state, line(ENTE, 2), line(PHO))

    take_cart(state, [line(PHO, 2), line(ENTE)])

    assert state.stage == "collecting"


def test_sold_out_dish_does_not_get_into_the_cart():
    """A clear hit that is sold out is still a hit, and the format tells the
    model to take up what was found (Codex PR #237, P2). In the state it would
    stand like any other line, and the guest would hear of it only when
    draft_order refuses at the very end."""
    state = new_state()
    searched(state, PHO)
    searched(state, ENTE, sold_out=True)

    refused = take_cart(state, [line(PHO), line(ENTE)])

    assert refused is not None
    assert refused.hint == HINT_CART_SOLD_OUT
    assert state.cart == []

    # Back on the menu by the next search: usable again.
    searched(state, ENTE)
    assert take_cart(state, [line(PHO), line(ENTE)]) is None


@pytest.mark.parametrize(
    "options",
    [
        # Not on the card for this dish.
        [{"group": "Fleisch", "name": "Rind"}],
        # A group the dish does not have.
        [{"group": "Beilage", "name": "Reis"}],
        # Two from a group of which exactly one is chosen.
        [{"group": "Fleisch", "name": "Ente"}, {"group": "Fleisch", "name": "Huhn"}],
        # The same option twice, in two spellings.
        [{"group": "Sauce", "name": "Erdnuss"}, {"group": "sauce", "name": "erdnuss"}],
    ],
)
def test_cart_with_an_option_the_dish_does_not_have_is_refused(options):
    """Taken as it came, "Rind" would stand in the state as the choice for
    Fleisch: `open` disappears, the model treats the group as settled and may
    confirm it to the guest, and only draft_order says no at the very end
    (Codex PR #237, P2). The options of a line are checked against what the
    search delivered for the dish, the way draft_order checks them."""
    state = new_state()
    searched(state, ENTE, option_groups=[FLEISCH, SAUCE])

    refused = take_cart(state, [line(ENTE, options=options)])

    assert refused is not None
    assert refused.hint == HINT_CART_OPTION
    assert state.cart == []


def test_cart_with_options_of_the_dish_is_taken():
    state = new_state()
    searched(state, ENTE, option_groups=[FLEISCH, SAUCE])
    chosen = [
        {"group": "fleisch", "name": "huhn"},
        {"group": "Sauce", "name": "Erdnuss"},
    ]

    assert take_cart(state, [line(ENTE, options=chosen)]) is None
    assert "open" not in state.to_prompt_json()["cart"][0]


def test_option_on_a_dish_without_options_is_refused():
    state = new_state()
    searched(state, PHO)

    refused = take_cart(
        state, [line(PHO, options=[{"group": "Fleisch", "name": "Huhn"}])]
    )

    assert refused is not None
    assert refused.hint == HINT_CART_OPTION


# The extras of #1120 (c): Spiegelei +1.50 and extra Gemüse +2.00 on the 13.
EXTRAS = {
    "group": "Extras",
    "required": False,
    "options": [
        {"name": "Spiegelei", "price_delta_cents": 150, "default": False},
        {"name": "extra Gemüse", "price_delta_cents": 200, "default": False},
    ],
}
HEAT = {
    "group": "Schärfe",
    "required": False,
    "options": [{"name": "scharf", "price_delta_cents": 0, "default": False}],
}


@pytest.mark.parametrize(
    "note",
    [
        # The notes of the report on #1110 after "Nein danke.".
        "Spiegelei und Gemüse nicht vergessen",
        "kein Problem, mit Spiegelei und extra Gemüse",
        "WICHTIG !!! mit Spiegelei und extra Gemüse",
        "ohne Koriander, dafür mit Spiegelei",
        "SPIEGELEI dazu",
        # Deep review of #1120: an earlier removal or allergy shields nothing
        # that is added later, across a comma, a line break or a "statt".
        "ohne Koriander, extra Spiegelei",
        "kein Problem, Spiegelei und Gemüse nicht vergessen",
        "WICHTIG !!! Allergie: Erdnuss, Spiegelei drauf",
        "Ohne Koriander\nSpiegelei",
        "ohne Koriander … Spiegelei",
        "statt Reis bitte Spiegelei",
        "keine Zwiebeln und ein Spiegelei drauf",
        "ohne Zwiebeln Spiegelei bitte",
        "ohne Zwiebeln und extra Gemüse",
        "Gemüse nicht vergessen",
        # The gap sweep of the same review.
        "Ich habe eine Erdnussallergie und hätte gern ein Spiegelei",
        "Erdnussallergie und möchte Spiegelei",
        "Spiegelei darf nicht fehlen",
        "Ohne Koriander, gut durch, Spiegelei",
        "Spiegelei und keine Zwiebeln",
        "Spiegelei und nicht zu scharf",
    ],
)
def test_note_that_orders_an_option_of_the_dish_is_refused(note):
    """#1120 (c): a note that orders what the card sells as an option reaches
    the kitchen without its price; the total the core reads back lacks the
    surcharge (CLAUDE.md §2 rule 1). The option goes into `options`."""
    state = new_state()
    searched(state, PHO, option_groups=[EXTRAS])

    refused = take_cart(state, [line(PHO, note=note)])

    assert refused is not None
    assert refused.hint == HINT_NOTE_OPTION
    assert state.cart == []


@pytest.mark.parametrize(
    ("item_id", "groups", "options", "note"),
    [
        # A removal names the option to leave it off.
        (PHO, [EXTRAS], [], "ohne Spiegelei und Gemüse"),
        (PHO, [EXTRAS], [], "bitte kein Spiegelei"),
        # The guest's allergy names what the 47 sells as a sauce.
        (ENTE, [FLEISCH, SAUCE], [], "WICHTIG !!! Allergie: Erdnuss"),
        (ENTE, [FLEISCH, SAUCE], [], "WICHTIG !!! Allergie: Erdnuss, Huhn"),
        (ENTE, [FLEISCH, SAUCE], [], "WICHTIG !!! Erdnussallergie, Erdnuss"),
        # Chosen with its price already: the note adds nothing to pay.
        (
            PHO,
            [EXTRAS],
            [{"group": "Extras", "name": "Spiegelei"}],
            "Spiegelei bitte weich",
        ),
        # A word inside another is no option: "Erdnusssoße" is not "Erdnuss".
        (ENTE, [FLEISCH, SAUCE], [], "Erdnusssoße extra scharf"),
        (PHO, [EXTRAS], [], "nicht zu scharf"),
        # An option without a price costs nothing on a note.
        (PHO, [EXTRAS, HEAT], [], "bitte richtig scharf"),
        # Deep review of #1120: the guest's own words about their health,
        # the health word behind the name too.
        (ENTE, [FLEISCH, SAUCE], [], "WICHTIG !!! Erdnuss vertrage ich nicht"),
        (ENTE, [FLEISCH, SAUCE], [], "WICHTIG !!! Erdnuss-Allergie"),
        (ENTE, [FLEISCH, SAUCE], [], "WICHTIG !!! Allergie: Huhn, aber auch Erdnuss"),
        (ENTE, [FLEISCH, SAUCE], [], "WICHTIG !!! nichts mit Erdnuss"),
        # What the dish holds anyway, named without an add word.
        (PHO, [EXTRAS], [], "Gemüse bitte knackig"),
        (PHO, [EXTRAS], [], "Gemüse separat"),
        # The gap sweep: a removal right in front beats an add word behind,
        # "weder ... noch" is a removal, and so is one said behind the name.
        (PHO, [EXTRAS], [], "bitte kein Spiegelei dazu"),
        (PHO, [EXTRAS], [], "ohne Spiegelei obendrauf"),
        (PHO, [EXTRAS], [], "weder Koriander noch Spiegelei"),
        (PHO, [EXTRAS], [], "Spiegelei bitte weglassen"),
        (ENTE, [FLEISCH, SAUCE], [], "Erdnuss bitte nicht drauf"),
        (ENTE, [FLEISCH, SAUCE], [], "WICHTIG !!! Allergie: Huhn, Sesam, Erdnuss"),
    ],
    # The dish ids are random per process: ids by the note keep xdist's
    # workers on one collection.
    ids=lambda value: value if isinstance(value, str) and " " in value else "",
)
def test_note_that_orders_no_option_is_taken(item_id, groups, options, note):
    """Not refused for ordering an option. The note check of the allergens
    (`_claims_in`) may still want the guest's own words for an allergen the
    model wrote, which this state has none of."""
    state = new_state()
    searched(state, item_id, option_groups=groups)
    fields = {"note": note, **({"options": options} if options else {})}

    refused = take_cart(state, [line(item_id, **fields)])

    assert refused is None or refused.hint != HINT_NOTE_OPTION


# The register's deduction, and the same name in a free and a priced group.
TRIMS = {
    "group": "Extras",
    "required": False,
    "options": [
        {"name": "Spiegelei", "price_delta_cents": 150, "default": False},
        {"name": "Ohne Fleisch", "price_delta_cents": -100, "default": False},
        {"name": "Spiegelei m. Speck", "price_delta_cents": 250, "default": False},
    ],
}
SIDE = {
    "group": "Beilage",
    "required": False,
    "options": [{"name": "Reis", "price_delta_cents": 0, "default": False}],
}
MORE = {
    "group": "Mehr",
    "required": False,
    "options": [{"name": "Reis", "price_delta_cents": 200, "default": False}],
}


@pytest.mark.parametrize(
    ("options", "note", "taken"),
    [
        # A removal stays a note at the full price (docs/24): the search's own
        # wish for "mit Spiegelei ohne Fleisch".
        ([{"group": "Extras", "name": "Spiegelei"}], "ohne Fleisch", True),
        # The free side is chosen; the priced extra of the same name is not.
        ([{"group": "Beilage", "name": "Reis"}], "Reis bitte separat", True),
        ([{"group": "Beilage", "name": "Reis"}], "doppelt Reis bitte", False),
        ([{"group": "Beilage", "name": "Reis"}], "extra Reis", False),
        # A mark inside an option's name ends no clause.
        ([], "mit Spiegelei m. Speck", False),
    ],
    ids=["removal", "side", "double side", "extra side", "dot in a name"],
)
def test_note_against_deductions_groups_and_marks(options, note, taken):
    """Deep review of #1120: options are told apart by group, a deduction is
    no priced option a note could order."""
    state = new_state()
    searched(state, PHO, option_groups=[TRIMS, SIDE, MORE])
    fields = {"note": note, **({"options": options} if options else {})}

    assert (take_cart(state, [line(PHO, **fields)]) is None) is taken


def test_the_guests_words_that_order_an_option_go_to_the_team():
    """Deep review of #1120: the core writes the guest's health sentence onto
    the order; when that sentence orders a priced option the draft lacks, the
    team takes the call (`with_the_guests_words` None) instead of the kitchen
    making it for free."""
    state = new_state(
        allergy_said=["Die 13 mit Spiegelei bitte, ich habe eine Erdnussallergie."]
    )
    searched(state, PHO, option_groups=[EXTRAS])
    call = ToolCall(name="draft_order", args={"type": "pickup", "items": [line(PHO)]})

    assert with_the_guests_words(state, call) is None

    egg = [{"group": "Extras", "name": "Spiegelei"}]
    chosen = ToolCall(
        name="draft_order",
        args={"type": "pickup", "items": [line(PHO, options=egg)]},
    )
    noted = with_the_guests_words(state, chosen)
    assert noted is not None
    assert "Erdnussallergie" in noted.args["note"]


def test_draft_whose_order_note_orders_an_option_is_refused():
    """The note on the whole order reaches the kitchen the same way."""
    state = new_state()
    searched(state, PHO, option_groups=[EXTRAS])
    call = ToolCall(
        name="draft_order",
        args={
            "type": "pickup",
            "items": [line(PHO)],
            "note": "Spiegelei auf die Suppe",
        },
    )

    refused = refusal(state, begin_turn(state), "Nein danke.", call)

    assert refused is not None
    assert refused.hint == HINT_NOTE_OPTION


def test_order_note_orders_an_option_another_line_has_chosen():
    """The 12 has its Spiegelei with the surcharge; "auch auf die 13" orders a
    second one for free."""
    state = new_state()
    searched(state, PHO, option_groups=[EXTRAS])
    searched(state, SUPPE, option_groups=[EXTRAS])
    egg = [{"group": "Extras", "name": "Spiegelei"}]
    call = ToolCall(
        name="draft_order",
        args={
            "type": "pickup",
            "items": [line(SUPPE, options=egg), line(PHO)],
            "note": "Spiegelei auch auf die 13",
        },
    )

    refused = refusal(state, begin_turn(state), "Nein danke.", call)

    assert refused is not None
    assert refused.hint == HINT_NOTE_OPTION


def test_order_note_names_an_option_every_line_has_chosen():
    state = new_state()
    searched(state, PHO, option_groups=[EXTRAS])
    egg = [{"group": "Extras", "name": "Spiegelei"}]
    call = ToolCall(
        name="draft_order",
        args={
            "type": "pickup",
            "items": [line(PHO, options=egg)],
            "note": "Spiegelei bitte separat",
        },
    )

    assert refusal(state, begin_turn(state), "Ja.", call) is None


def test_draft_whose_line_note_orders_an_option_is_refused():
    state = new_state()
    searched(state, PHO, option_groups=[EXTRAS])
    call = ToolCall(
        name="draft_order",
        args={"type": "pickup", "items": [line(PHO, note="mit Spiegelei")]},
    )

    refused = refusal(state, begin_turn(state), "Nein danke.", call)

    assert refused is not None
    assert refused.hint == HINT_NOTE_OPTION


@pytest.mark.parametrize("cart", [False, 0, 7, "zwei"])
def test_cart_that_is_no_list_is_refused_not_ignored(cart):
    """`false` and `0` are no field left blank (Codex PR #237, P1). Read as
    "nothing said" they let the draft that was read back wait on, while the
    model may have meant "the order is empty now". Refused, the draft is
    dropped like after any failed correction."""
    turn = parse_turn(json.dumps({"say": "Sonst noch etwas?", "cart": cart}))
    state = new_state()
    searched(state, ENTE)
    order_read_back(state, line(ENTE))

    refused = take_cart(state, turn.cart)

    assert turn.cart is not None
    assert refused is not None
    assert refused.hint is not None
    assert refused.hint.startswith(HINT_CART_FORM)
    assert state.stage == "collecting"
    assert state.order_id is None


def test_refused_cart_after_the_readback_drops_the_draft():
    """The model tried to change the order and failed: as after a failed
    draft_order, a yes must not confirm what the guest just changed."""
    state = new_state()
    searched(state, ENTE)
    order_read_back(state, line(ENTE, 2))

    assert take_cart(state, [line(ENTE, 2), line(SUPPE)]) is not None

    assert state.stage == "collecting"
    assert state.order_id is None
    assert state.cart == [line(ENTE, 2)]


@pytest.mark.parametrize("cart", [[line(ENTE, 2)], [line(ENTE), line(SUPPE)]])
def test_cart_change_drops_a_reservation_that_was_read_back_too(cart):
    """The guest put an order together, switched to a table, heard the
    reservation read back and then goes on with the order (Codex PR #237, P1).
    The conversation has moved on, as with a menu search after a readback: a
    yes to a question about the order must not book the table. A refused cart
    counts the same, it is the same attempt."""
    state = new_state()
    searched(state, ENTE)
    take_cart(state, [line(ENTE)])
    reservation_id = uuid.uuid4()
    apply_tool_result(
        state,
        "create_reservation",
        ToolResult(ok=True, data={"reservation_id": str(reservation_id)}),
    )
    start = begin_turn(state)

    take_cart(state, cart)

    assert state.stage == "collecting"
    assert state.reservation_id is None
    confirm = ToolCall(
        "confirm", {"entity": "reservation", "entity_id": str(reservation_id)}
    )
    assert refusal(state, start, "Ja", confirm) is not None


def test_same_cart_keeps_a_reservation_that_was_read_back():
    state = new_state()
    searched(state, ENTE)
    take_cart(state, [line(ENTE)])
    apply_tool_result(
        state,
        "create_reservation",
        ToolResult(ok=True, data={"reservation_id": str(uuid.uuid4())}),
    )

    take_cart(state, [line(ENTE)])

    assert state.stage == "readback_pending"
    assert state.reservation_id is not None


def test_emptied_cart_after_the_readback_drops_the_draft():
    """The guest removes the only dish after the readback (Codex PR #237, P1):
    the order is empty, and the draft that still holds the dish must not be
    confirmable by the next yes."""
    state = new_state()
    searched(state, ENTE)
    order_id = order_read_back(state, line(ENTE))
    start = begin_turn(state)

    assert take_cart(state, []) is None

    assert state.cart == []
    assert state.stage == "collecting"
    assert state.order_id is None
    confirm = ToolCall("confirm", {"entity": "order", "entity_id": order_id})
    assert refusal(state, start, "Ja", confirm) is not None


def test_confirmed_order_empties_the_cart():
    state = new_state()
    searched(state, ENTE)
    order_read_back(state, line(ENTE))

    apply_tool_result(state, "confirm", ToolResult(ok=True, data={}))

    assert state.cart == []
    assert state.to_prompt_json()["cart"] == []


# --- The answer format ---------------------------------------------------------


def test_answer_carries_the_cart():
    turn = parse_turn(json.dumps({"say": "Gern.", "cart": [line(ENTE, 2)]}))

    assert turn.cart == [line(ENTE, 2)]


@pytest.mark.parametrize("absent", [None, {}, ""])
def test_absent_cart_in_an_answer_leaves_the_order_alone(absent):
    """A model fills unused fields with null, "" or {}; that says nothing
    about the order."""
    turn = parse_turn(json.dumps({"say": "Gern.", "cart": absent}))

    assert turn.cart is None


def test_empty_list_in_an_answer_is_an_empty_order():
    """`[]` is a statement, not a blank: the whole order as it stands is
    nothing (Codex PR #237, P1). Read as "unchanged" it left the draft with
    the removed dish waiting for a yes."""
    turn = parse_turn(json.dumps({"say": "Gern.", "cart": []}))

    assert turn.cart == []


def test_order_format_tells_the_model_about_the_cart():
    assert '"cart": null' in ORDER_FORMAT
    assert "- `cart`:" in ORDER_FORMAT
    assert "`open`" in ORDER_FORMAT
    # The rest of the contract is the same text, in the same order.
    assert ORDER_FORMAT.startswith(OUTPUT_FORMAT.split("\n")[0])
    assert ORDER_FORMAT.endswith(OUTPUT_FORMAT.split("\n")[-1])


def test_order_format_names_every_slot_the_core_takes():
    """Seen on a real model: it wrote the name as `customer_name`, the core
    dropped it as no guest slot, and the order had no name a turn later."""
    for name in GUEST_SLOTS:
        assert f"`{name}`" in ORDER_FORMAT


def test_call_about_a_table_gets_the_short_format_unchanged():
    """Measured on a real model (07.10.2026): the reservation cases passed 6
    of 6 with the short format, 4 with the slot names added, 3 with the cart
    text and 1 with both. A call without a menu search sends what it sent
    before the cart existed."""
    assert "cart" not in OUTPUT_FORMAT
    assert "guest_name" not in OUTPUT_FORMAT
    state = new_state(slots={"party_size": 4})

    assert "cart" not in state.to_prompt_json()


def test_state_carries_the_cart_from_the_first_search_on():
    """Also while it is empty: the answer to the search result is where the
    model writes the dish, so the rules for `cart` must go out with it."""
    state = new_state()
    searched(state, ENTE)

    assert state.to_prompt_json()["cart"] == []


@pytest.mark.parametrize(
    ("state", "sent", "not_sent"),
    [
        ({"stage": "start"}, OUTPUT_FORMAT, ORDER_FORMAT),
        ({"stage": "start", "cart": []}, ORDER_FORMAT, OUTPUT_FORMAT),
    ],
)
def test_client_sends_the_format_that_fits_the_state(state, sent, not_sent):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        answer = {"choices": [{"message": {"content": '{"say": "Gern."}'}}]}
        return httpx.Response(200, json=answer)

    client = ChatCompletionsLLM(
        "http://model.test/v1", "m", transport=httpx.MockTransport(handler)
    )
    client.next_turn("system", state, "Hallo")

    system = bodies[0]["messages"][0]["content"]
    assert system.endswith(sent)
    assert not system.endswith(not_sent)


# --- Through the loop, with a menu ---------------------------------------------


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


def item_id(session, tenant_id, number):
    return str(
        session.scalar(
            select(MenuItem.id).where(
                MenuItem.tenant_id == tenant_id, MenuItem.number == number
            )
        )
    )


class StatelessModel:
    """Like a real model behind `ChatCompletionsLLM`: it knows only the state
    and the input of this very request. Whatever it needs from an earlier
    turn has to stand in the state."""

    def __init__(self, answer):
        self._answer = answer
        self.states: list[dict] = []
        self.inputs: list[str] = []

    def next_turn(
        self, system_prompt, state_json, input_text, *, timeout: float | None = None
    ) -> LLMTurn:
        # A copy as the model would get it over the wire.
        seen = json.loads(json.dumps(state_json, default=str))
        self.states.append(seen)
        self.inputs.append(input_text)
        return self._answer(seen, input_text)


def tool_result(input_text):
    return json.loads(input_text) if input_text.startswith("{") else None


def pickup_order(state, said):
    """A pickup order over four turns, decided from state and input alone."""
    result = tool_result(said)
    if result and result["tool"] == "search_menu":
        cart = [
            line(part["results"][0]["menu_item_id"])
            for part in result["data"]["positions"]
        ]
        return LLMTurn(say=result.get("say") or "Gern.", cart=cart)
    if result and result["tool"] == "draft_order":
        return LLMTurn(say=result["data"]["readback"])
    if result and result["tool"] == "confirm":
        return LLMTurn(say="Vielen Dank, bis gleich.")
    if "47" in said:
        return LLMTurn(tool_call=ToolCall("search_menu", {"query": said}))
    if said == "Mit Huhn":
        # The group comes from `open` of the line: no search result is in
        # sight any more. The lines go back as they were read, labels included.
        cart = [dict(entry) for entry in state["cart"]]
        for entry in cart:
            for group in entry.pop("open", []):
                entry["options"] = [{"group": group["group"], "name": "Huhn"}]
        return LLMTurn(say="Auf welchen Namen?", cart=cart)
    if said == "Müller":
        return LLMTurn(
            tool_call=ToolCall(
                "draft_order",
                {
                    "type": "pickup",
                    "customer": {"name": said, "phone": state["slots"]["phone"]},
                    "items": state["cart"],
                },
            ),
            state_patch={"guest_name": said},
        )
    return LLMTurn(
        tool_call=ToolCall(
            "confirm", {"entity": "order", "entity_id": state["order_id"]}
        )
    )


def test_order_over_several_turns_survives_on_the_state_alone(
    session, tenant_id, state
):
    """The case this was built for: search in the first turn, an option in the
    second, the name in the third, the yes in the fourth."""
    model = StatelessModel(pickup_order)
    loop = ConversationLoop(session, model, "system", now=NOW)
    ente = item_id(session, tenant_id, "47")
    pho = item_id(session, tenant_id, "13")

    loop.run_turn(state, "die 47 und einmal Pho Bo")
    assert state.cart == [line(ente), line(pho)]

    loop.run_turn(state, "Mit Huhn")
    # What the model read at the start of the second turn.
    assert model.states[2]["cart"] == [
        {
            **line(ente),
            "number": "47",
            "name": "Ente knusprig",
            "open": [{"group": "Fleisch", "options": ["Ente", "Huhn"]}],
        },
        {**line(pho), "number": "13", "name": "Pho Bo"},
    ]

    loop.run_turn(state, "Müller")
    assert state.stage == "readback_pending"
    loop.run_turn(state, "Ja, passt so.")

    order = session.scalars(select(Order)).one()
    assert order.status == "confirmed"
    booked = {
        str(entry.menu_item_id): entry
        for entry in session.scalars(
            select(OrderItem).where(OrderItem.order_id == order.id)
        )
    }
    assert {key: entry.quantity for key, entry in booked.items()} == {ente: 1, pho: 1}
    assert [option["option"] for option in booked[ente].options] == ["Huhn"]
    assert state.cart == []


def test_refused_cart_stops_the_answer_and_tells_the_model(session, state):
    """An invented dish in the cart: the sentence that goes with it is not
    spoken, the model learns why, and the call log shows the attempt."""
    llm = FakeLLM(
        [
            LLMTurn(say="Die Ente habe ich notiert.", cart=[line(str(uuid.uuid4()))]),
            LLMTurn(say="Welches Gericht darf es sein?"),
        ]
    )
    loop = ConversationLoop(session, llm, "system", now=NOW)

    result = loop.run_turn(state, "Einmal die Ente bitte")

    assert result.say == ["Welches Gericht darf es sein?"]
    assert state.cart == []
    refused = json.loads(llm.calls[1][2])
    assert refused == {
        "tool": "cart",
        "ok": False,
        "error_code": "invalid_input",
        "hint": HINT_CART_ITEM,
    }
    logged = session.scalars(select(Call.tool_calls)).one()[-1]
    assert logged["name"] == "cart"
    assert logged["ok"] is False
    # The model sees on the next hop that it tried, as for a refused tool
    # call: otherwise it can repeat the same cart until the hop limit (Codex
    # PR #237, P2).
    assert llm.calls[1][1]["called"] == ["cart"]


@pytest.mark.parametrize(("drafted", "created"), [(1, 0), (2, 1)])
def test_draft_that_differs_from_the_cart_of_the_same_answer_is_refused(
    session, tenant_id, state, drafted, created
):
    """One answer says two in `cart` and one in the items of `draft_order`
    (Codex PR #237, P2). The draft would win, overwrite the cart and be read
    back with the wrong quantity. The model has to say one thing."""
    ente = item_id(session, tenant_id, "47")
    huhn = [{"group": "Fleisch", "name": "Huhn"}]
    llm = FakeLLM(
        [
            LLMTurn(tool_call=ToolCall("search_menu", {"query": "die 47"})),
            LLMTurn(
                tool_call=ToolCall(
                    "draft_order",
                    {
                        "type": "pickup",
                        "customer": {"name": "Müller", "phone": "+4972215551234"},
                        "items": [line(ente, drafted, options=huhn)],
                    },
                ),
                cart=[line(ente, 2, options=huhn)],
            ),
            LLMTurn(say="Einen Moment."),
        ]
    )

    ConversationLoop(session, llm, "system", now=NOW).run_turn(
        state, "zweimal die 47, auf Müller"
    )

    assert len(session.scalars(select(Order)).all()) == created
    assert state.cart == [line(ente, 2, options=huhn)]
    answer = json.loads(llm.calls[2][2])
    assert answer["tool"] == "draft_order"
    assert answer.get("hint") == (None if created else HINT_DRAFT_DIFFERS)


def test_tool_call_next_to_a_refused_cart_is_not_dispatched(session, tenant_id, state):
    llm = FakeLLM(
        [
            LLMTurn(
                tool_call=ToolCall("search_menu", {"query": "die 47"}),
                cart=[line(str(uuid.uuid4()))],
            ),
            LLMTurn(say="Einen Moment."),
        ]
    )
    loop = ConversationLoop(session, llm, "system", now=NOW)

    loop.run_turn(state, "die 47")

    names = [entry["name"] for entry in session.scalars(select(Call.tool_calls)).one()]
    assert names == ["cart"]
    assert state.known_item_ids == set()


@pytest.mark.parametrize("emptied", [False, True])
def test_yes_after_a_changed_cart_does_not_confirm_the_old_draft(
    session, tenant_id, state, emptied
):
    """The guest changes the quantity after the readback, or removes the only
    dish (Codex PR #237, P1). The model notes it without drafting again and
    asks on. The yes to that question is no yes to the order that was read
    out."""
    ente = item_id(session, tenant_id, "47")
    huhn = [{"group": "Fleisch", "name": "Huhn"}]
    changed = [] if emptied else [line(ente, 3, options=huhn)]
    llm = FakeLLM(
        [
            LLMTurn(tool_call=ToolCall("search_menu", {"query": "die 47"})),
            LLMTurn(
                tool_call=ToolCall(
                    "draft_order",
                    {
                        "type": "pickup",
                        "customer": {"name": "Müller", "phone": "+4972215551234"},
                        "items": [line(ente, 2, options=huhn)],
                    },
                )
            ),
            LLMTurn(say="Zweimal Ente knusprig mit Huhn. Passt das so?"),
        ]
    )
    ConversationLoop(session, llm, "system", now=NOW).run_turn(
        state, "zweimal die 47, auf Müller"
    )
    order = session.scalars(select(Order)).one()
    assert state.stage == "readback_pending"

    llm = FakeLLM([LLMTurn(say="Gern. Sonst noch etwas?", cart=changed)])
    ConversationLoop(session, llm, "system", now=NOW).run_turn(state, "Mach drei draus")
    llm = FakeLLM(
        [
            LLMTurn(
                tool_call=ToolCall(
                    "confirm", {"entity": "order", "entity_id": str(order.id)}
                )
            ),
            LLMTurn(say="Ich lese die Bestellung noch einmal vor."),
        ]
    )
    ConversationLoop(session, llm, "system", now=NOW).run_turn(state, "Ja, passt.")

    session.refresh(order)
    assert order.status == "draft"
    assert state.cart == changed


@pytest.mark.parametrize(
    "note",
    [
        "ohne Zwiebeln",
        "extra scharf",
        "Besteck dazu",
        # Maxi, 15.11.2026: the model writes the guest's allergy as a note.
        "WICHTIG !!! Kunde ist allergisch auf Nüsse",
        "WICHTIG !!! Allergie (Frau): Sesam",
    ],
)
def test_a_cart_note_is_taken_as_the_model_wrote_it(note):
    # The guest named both allergies (a note names no allergen the guest
    # did not, #798).
    state = new_state(
        allergy_said=["Ich habe eine Nussallergie, meine Frau eine Sesamallergie."]
    )
    searched(state, ENTE)

    assert take_cart(state, [line(ENTE, note=note)]) is None
    assert state.cart[0]["note"] == note


ERDNUSS = "WICHTIG !!! Allergie: Erdnuss"


def allergy_after_another_dish(state, said):
    """An order of two dishes over two turns, the allergy said with the second
    one, read from state and input alone. The allergy the core left on no dish
    goes on the dishes the guest's answer names (#1084)."""
    result = tool_result(said)
    if result and result["tool"] == "search_menu":
        data = result["data"]
        found = data.get("positions") or [data]
        cart = [
            *state.get("cart", []),
            *(line(part["results"][0]["menu_item_id"]) for part in found),
        ]
        return LLMTurn(say=result.get("say") or "Gern.", cart=cart)
    if result and result["tool"] == "draft_order":
        return LLMTurn(say=result["data"]["readback"])
    if result and result["tool"] == "confirm":
        return LLMTurn(say="Vielen Dank, bis gleich.")
    if result and result["tool"] == "say":
        # Its own sentence went back in an allergy turn.
        return LLMTurn(say=SAY_ALLERGY_NOTED, cart=state["cart"])
    if said.startswith("Die "):
        return LLMTurn(tool_call=ToolCall("search_menu", {"query": said}))
    if said in ("Nur für die 13.", "Für alle."):
        cart = [
            {**entry, "note": ERDNUSS}
            if said == "Für alle." or entry["number"] == "13"
            else entry
            for entry in state["cart"]
        ]
        return LLMTurn(say=SAY_ALLERGY_NOTED, cart=cart)
    if said == "Müller":
        return LLMTurn(
            tool_call=ToolCall(
                "draft_order",
                {
                    "type": "pickup",
                    "customer": {"name": said, "phone": state["slots"]["phone"]},
                    "items": state["cart"],
                },
            ),
            state_patch={"guest_name": said},
        )
    return LLMTurn(
        tool_call=ToolCall(
            "confirm", {"entity": "order", "entity_id": state["order_id"]}
        )
    )


@pytest.mark.parametrize(
    ("answer", "notes"),
    [
        ("Nur für die 13.", {"23": None, "13": ERDNUSS}),
        ("Für alle.", {"23": ERDNUSS, "13": ERDNUSS}),
    ],
)
def test_an_allergy_with_one_dish_is_asked_about_when_the_order_holds_another(
    session, tenant_id, state, answer, notes
):
    """#1084: an allergy said with one dish while another is already in the
    order was noted on that one dish without asking. With more than one dish
    in play the core asks whether it holds for all or one (Maxi, 27.11.2026,
    #1067), and the answer decides which dishes get the note."""
    loop = ConversationLoop(
        session, StatelessModel(allergy_after_another_dish), "system", now=NOW
    )
    loop.run_turn(state, "Die 23.")
    asked = loop.run_turn(state, "Die 13, ich habe eine Erdnussallergie.")
    assert SAY_ALLERGY_SCOPE in " ".join(asked.say)
    # The allergy waits for the answer: on no dish yet.
    assert [entry.get("note") for entry in state.cart] == [None, None]
    loop.run_turn(state, answer)
    loop.run_turn(state, "Müller")
    loop.run_turn(state, "Ja, passt so.")

    order = session.scalars(select(Order)).one()
    assert order.status == "confirmed"
    booked = session.execute(
        select(MenuItem.number, OrderItem.note)
        .join(MenuItem, MenuItem.id == OrderItem.menu_item_id)
        .where(OrderItem.order_id == order.id)
    )
    assert dict(booked.all()) == notes


def test_an_allergy_with_the_only_dish_of_the_order_stays_on_it(
    session, tenant_id, state
):
    """The dish of the order said again with the allergy is no other dish:
    nothing to ask, the allergy stays on it."""
    model = StatelessModel(allergy_after_another_dish)
    loop = ConversationLoop(session, model, "system", now=NOW)
    state.cart = [line(item_id(session, tenant_id, "13"))]
    found = loop.run_turn(state, "Die 13, ich habe eine Erdnussallergie.")
    assert SAY_ALLERGY_SCOPE not in " ".join(found.say)
    search = tool_result(model.inputs[1])
    assert search["data"]["wish"]["text"] == ERDNUSS


def asks_the_scope_again(state, said):
    """The guest says the allergy again after the scope question, and the
    model asks it again."""
    if said == "Ich habe eine Erdnussallergie.":
        return LLMTurn(say=SAY_ALLERGY_SCOPE, cart=state["cart"])
    return allergy_after_another_dish(state, said)


@pytest.mark.allergen_answers
def test_the_scope_question_asked_twice_keeps_the_order(session, tenant_id, state):
    """Review of #1084: the scope question left the peanut unexplained for the
    next turn, so asking it again handed the call to the team with the order
    not placed. It asks the guest about the allergy, like "Worauf genau soll
    die Küche achten?"."""
    loop = ConversationLoop(
        session, StatelessModel(asks_the_scope_again), "system", now=NOW
    )
    loop.run_turn(state, "Die 23.")
    loop.run_turn(state, "Die 13, ich habe eine Erdnussallergie.")
    assert state.allergen_question_codes == []
    again = loop.run_turn(state, "Ich habe eine Erdnussallergie.")
    assert not again.ended
    assert again.say == [SAY_ALLERGY_SCOPE]
    loop.run_turn(state, "Nur für die 13.")
    loop.run_turn(state, "Müller")
    loop.run_turn(state, "Ja, passt so.")
    assert session.scalars(select(Order)).one().status == "confirmed"


def paraphrases_the_scope(state, said):
    """A model that says the scope question in its own words, then follows
    the hint of the refusal: a hint without the cart case notes the allergy
    on the dish the guest named, as the guest's words read."""
    result = tool_result(said)
    if result and result["tool"] == "search_menu":
        data = result["data"]
        found = data.get("positions") or [data]
        cart = [
            *state.get("cart", []),
            *(line(part["results"][0]["menu_item_id"]) for part in found),
        ]
        return LLMTurn(say="Gern, die 13. Gilt das für alle Gerichte?", cart=cart)
    if result and result["tool"] == "say":
        if "im `cart`" in result["hint"]:
            return LLMTurn(say=SAY_ALLERGY_SCOPE, cart=state["cart"])
        cart = [
            {**entry, "note": ERDNUSS} if entry["number"] == "13" else entry
            for entry in state["cart"]
        ]
        return LLMTurn(say=SAY_ALLERGY_NOTED, cart=cart)
    return allergy_after_another_dish(state, said)


@pytest.mark.allergen_answers
def test_a_refused_scope_question_is_asked_on_the_retry(session, tenant_id, state):
    """Review of #1084: the retry of a refused sentence sees the state and the
    hint, not the search. The hint asked the scope question only for a
    sentence of several dishes, so the retry noted the allergy on the one
    dish named. It names the cart case too."""
    loop = ConversationLoop(
        session, StatelessModel(paraphrases_the_scope), "system", now=NOW
    )
    loop.run_turn(state, "Die 23.")
    asked = loop.run_turn(state, "Die 13, ich habe eine Erdnussallergie.")
    assert asked.say == [SAY_ALLERGY_SCOPE]
    assert [entry.get("note") for entry in state.cart] == [None, None]


@pytest.mark.parametrize("talked_over", [False, True])
def test_the_answer_to_the_scope_question_is_not_asked_again(
    session, tenant_id, state, talked_over
):
    """Review of #1084: the guest answers the scope question with the dish
    and the allergy again ("Die 13, wegen der Erdnussallergie."). Searched
    with the order, that sentence asked the same question again; it is the
    answer and its allergy goes on the dish it names."""
    model = StatelessModel(allergy_after_another_dish)
    loop = ConversationLoop(session, model, "system", now=NOW)
    loop.run_turn(state, "Die 23.")
    loop.run_turn(state, "Die 13, ich habe eine Erdnussallergie.")
    if talked_over:
        # The guest spoke into the question (`guards.note_unheard`).
        state.unheard_say, state.last_say = state.last_say, "Alles klar."
    seen = len(model.inputs)
    answer = loop.run_turn(state, "Die 13, wegen der Erdnussallergie.")
    assert SAY_ALLERGY_SCOPE not in " ".join(answer.say)
    [search] = [
        result
        for result in map(tool_result, model.inputs[seen:])
        if result and result["tool"] == "search_menu"
    ]
    assert "allergy" not in search["data"]
    assert search["data"]["wish"]["text"] == ERDNUSS
