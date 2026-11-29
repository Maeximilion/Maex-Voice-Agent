"""A note names only an allergy the guest's words carry (#1107).

"Die 13 ohne Zwiebeln, ich habe eine Allergie." names no ingredient: the real
model noted the removal as the allergy ("WICHTIG !!! Allergie: Zwiebeln") and
never asked what the guest reacts to. The core asks (`guards.allergy_unnamed`)
and refuses such a note (`guards.unsaid_allergy`); an allergy the guest did
name is never refused away. Caller sentences in German: the core parses German.
"""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.agent import guards
from api.agent.dispatch import SAY_ALLERGY_SCOPE
from api.agent.guards import SAY_ALLERGY_NOTED, SAY_ASK_ALLERGY
from api.agent.llm import LLMTurn, ToolCall
from api.agent.state import ConversationState, note_guest_details
from api.domain.menu.importer import apply, parse
from api.models import Order, OrderItem, Reservation
from api.tests.test_agent_allergens_beyond import CALLER, run, state_for
from api.tests.test_domain_draft_order import KARTE, NOW, _tenant, item

SAID = "Die 13 ohne Zwiebeln, ich habe eine Allergie."
REMOVAL_AS_ALLERGY = "WICHTIG !!! Allergie: Zwiebeln"
PEANUT_NOTE = "WICHTIG !!! Allergie: Erdnuss. Ohne Zwiebeln"


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def known_tenant(session):
    tenant_id = _tenant(session, "Testbetrieb")
    plan = parse(KARTE)
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


@pytest.fixture
def state(session, known_tenant):
    state = state_for(session, known_tenant, phone=CALLER)
    note_guest_details(state, "Auf den Namen Müller.")
    return state


def search() -> LLMTurn:
    return LLMTurn(tool_call=ToolCall("search_menu", {"query": "Pho Bo"}))


@pytest.fixture
def draft(session, known_tenant):
    def build(note: str) -> LLMTurn:
        dish = str(item(session, known_tenant, "13"))
        args = {
            "type": "pickup",
            "customer": {"name": "Müller", "phone": CALLER},
            "items": [{"menu_item_id": dish, "quantity": 1, "note": note}],
        }
        return LLMTurn(tool_call=ToolCall("draft_order", args))

    return build


@pytest.fixture
def cart(session, known_tenant):
    def build(note: str, say: str) -> LLMTurn:
        dish = str(item(session, known_tenant, "13"))
        return LLMTurn(
            say=say, cart=[{"menu_item_id": dish, "quantity": 1, "note": note}]
        )

    return build


def stored(session) -> list[str | None]:
    return list(
        session.scalars(
            select(OrderItem.note).join(Order, Order.id == OrderItem.order_id)
        )
    )


def armed(*said: str, **fields) -> ConversationState:
    """A state with these kept sentences and nothing else."""
    return ConversationState(
        call_id=uuid4(), tenant_id=uuid4(), allergy_said=list(said), **fields
    )


def noted(line_note: str, order_note: str | None = None) -> ToolCall:
    args = {"items": [{"menu_item_id": "x", "note": line_note}], "note": order_note}
    return ToolCall("draft_order", args)


# The whole dialog of the issue


def test_an_unnamed_allergy_next_to_a_removal_is_asked_about(session, state, cart):
    """The real model wrote the note, said its sentence and went on."""
    result, _ = run(
        session, state, SAID, search(), cart(REMOVAL_AS_ALLERGY, SAY_ALLERGY_NOTED)
    )

    assert result.say == [f"{SAY_ALLERGY_NOTED} {SAY_ASK_ALLERGY}"]


def test_the_dialog_of_the_issue_ends_with_the_guests_allergy(
    session, state, cart, draft
):
    run(session, state, SAID, search(), cart(REMOVAL_AS_ALLERGY, SAY_ALLERGY_NOTED))
    run(
        session,
        state,
        "Gegen Erdnuss.",
        draft(f"{REMOVAL_AS_ALLERGY}. Ohne Erdnuss."),
        draft(PEANUT_NOTE),
        LLMTurn(say=SAY_ALLERGY_NOTED),
    )

    assert "Gegen Erdnuss." in state.allergy_said
    assert stored(session) == [PEANUT_NOTE]


def test_both_notes_side_by_side_go_back(session, state, cart, draft):
    """Pick 1 and 2 of the issue: the peanut is noted, the onions too."""
    run(session, state, SAID, search(), cart(REMOVAL_AS_ALLERGY, SAY_ALLERGY_NOTED))
    run(
        session,
        state,
        "Gegen Erdnuss.",
        draft(f"{REMOVAL_AS_ALLERGY}\nWICHTIG !!! Allergie: Erdnuss"),
        draft(PEANUT_NOTE),
        LLMTurn(say=SAY_ALLERGY_NOTED),
    )

    assert stored(session) == [PEANUT_NOTE]


def test_a_withdrawn_allergy_leaves_no_note(session, state, cart, draft):
    """`allergie_0012`: "Keine." to the question, and the model kept it."""
    run(session, state, SAID, search(), cart(REMOVAL_AS_ALLERGY, SAY_ASK_ALLERGY))
    run(
        session,
        state,
        "Keine.",
        draft(REMOVAL_AS_ALLERGY),
        draft("ohne Zwiebeln"),
        LLMTurn(say="Passt das so?"),
    )

    assert state.allergy_said == []
    assert stored(session) == ["ohne Zwiebeln"]


def test_a_draft_before_the_question_asks_it(session, state, draft):
    """Name and number known: nothing is drafted before the guest was asked
    what the kitchen must look out for, whatever the note."""
    result, _ = run(session, state, SAID, search(), draft(f"WICHTIG !!! {SAID}"))

    assert result.say == [SAY_ASK_ALLERGY]
    assert stored(session) == []


def test_a_model_that_insists_lets_the_core_ask_then_the_team(
    session, state, cart, draft
):
    """Never a loop, never the wrong note, never an order without the allergy."""
    run(session, state, SAID, search(), cart(REMOVAL_AS_ALLERGY, SAY_ASK_ALLERGY))
    run(session, state, "Gegen Erdnuss.", LLMTurn(say=SAY_ALLERGY_NOTED))
    wrong = f"{REMOVAL_AS_ALLERGY}. Ohne Erdnuss."

    asked, _ = run(session, state, "Nein, das wars.", draft(wrong), draft(wrong))
    assert asked.say == [SAY_ASK_ALLERGY]
    assert not asked.ended

    team, _ = run(session, state, "Erdnuss.", draft(wrong), draft(wrong))
    assert SAY_ASK_ALLERGY not in " ".join(team.say)
    assert state.stage == "transferred"
    assert stored(session) == []


@pytest.mark.parametrize(
    ("answer", "note"),
    [
        ("Ohne Zwiebeln, wegen der Allergie.", REMOVAL_AS_ALLERGY),
        ("Meine Allergie, also ohne Kiwi.", "WICHTIG !!! Allergie: Kiwi"),
        ("Die Zwiebeln, dagegen bin ich allergisch.", REMOVAL_AS_ALLERGY),
        ("Mit Kiwi komme ich nicht klar.", "WICHTIG !!! Allergie: Kiwi"),
        ("Eine Kokosallergie.", "WICHTIG !!! Allergie: Kokosnüsse"),
    ],
)
@pytest.mark.parametrize("talked_over", [False, True])
def test_an_answer_counts_whole_even_with_a_health_word(
    session, state, cart, draft, answer, note, talked_over
):
    """Known as the answer, not guessed from its words: else a guest who was
    asked and answered was refused again, and the call ended with the team."""
    run(session, state, SAID, search(), cart("ohne Zwiebeln", SAY_ASK_ALLERGY))
    if talked_over:
        guards.note_unheard(state, SAY_ASK_ALLERGY)
    run(session, state, answer, draft(note), LLMTurn(say=SAY_ALLERGY_NOTED))

    assert stored(session) == [note]


def test_an_answer_that_names_nothing_is_not_asked_again(session, state, cart, draft):
    run(session, state, SAID, search(), cart("ohne Zwiebeln", SAY_ASK_ALLERGY))
    run(session, state, "Ich habe halt eine Allergie.", LLMTurn(say=SAY_ALLERGY_NOTED))
    words = "WICHTIG !!! Gast sagte: Ich habe halt eine Allergie"
    run(session, state, "Das wars.", draft(words), LLMTurn(say="Passt das so?"))

    assert stored(session) == [words]


def test_an_answer_taken_back_counts_no_more(session, state, cart):
    run(session, state, SAID, search(), cart("ohne Zwiebeln", SAY_ASK_ALLERGY))
    run(session, state, "Ich habe halt eine Allergie.", LLMTurn(say=SAY_ASK_ALLERGY))
    run(session, state, "Keine.", LLMTurn(say="Gern."))
    assert state.allergy_said == []

    result, _ = run(
        session, state, "Doch, ich habe eine Allergie.", LLMTurn(say=SAY_ALLERGY_NOTED)
    )
    assert result.say == [f"{SAY_ALLERGY_NOTED} {SAY_ASK_ALLERGY}"]


def test_a_guest_who_cannot_say_still_gets_the_order(session, state, cart, draft):
    """Asked once, the guest's words on the note are enough (Maxi, 15.11.2026)."""
    run(session, state, SAID, search(), cart("ohne Zwiebeln", SAY_ASK_ALLERGY))
    words = "WICHTIG !!! Gast sagte: Die 13 ohne Zwiebeln, ich habe eine Allergie"
    run(
        session,
        state,
        "Das weiß ich nicht genau.",
        draft(words),
        LLMTurn(say=SAY_ALLERGY_NOTED),
    )

    assert stored(session) == [words]


def test_a_table_is_asked_about_as_well(session, state):
    table = ToolCall(
        "create_reservation",
        {
            "guest_name": "Müller",
            "phone": CALLER,
            "party_size": 2,
            "reserved_for": "2026-09-16T19:00",
            "note": "WICHTIG !!! Allergie",
        },
    )
    result, _ = run(
        session, state, "Und ich habe eine Allergie.", LLMTurn(tool_call=table)
    )

    assert result.say == [SAY_ASK_ALLERGY]
    assert session.scalars(select(Reservation)).all() == []


# What a note may name


@pytest.mark.parametrize(
    ("said", "note"),
    [
        ([SAID], REMOVAL_AS_ALLERGY),
        ([SAID, "Gegen Erdnuss."], f"{REMOVAL_AS_ALLERGY}. Ohne Erdnuss."),
        ([SAID, "Gegen Erdnuss."], "WICHTIG !!! Allergie: Erdnuss, Zwiebeln"),
        ([SAID, "Gegen Erdnuss."], "WICHTIG !!! Allergie: Erdnuss und Zwiebeln"),
        ([SAID], "WICHTIG !!! Zwiebelallergie"),
        ([SAID], "WICHTIG !!! Kunde ist allergisch gegen Zwiebeln"),
        ([SAID], "WICHTIG !!! Allergie (Gast): Zwiebeln"),
        ([SAID], "WICHTIG !!! Allergie \u2013 Zwiebeln"),
        ([SAID], "WICHTIG !!! Allergie gegen: Zwiebeln"),
        ([SAID], "WICHTIG !!! Allergie: die Zwiebeln"),
        ([SAID, "Gegen Erdnuss."], "WICHTIG !!! Allergie: Erdnuss, rote Zwiebeln"),
        ([SAID], "WICHTIG !!! Unverträglichkeit: Zwiebeln"),
        # An allergen letter the removal licenses for the note is no allergy.
        (
            ["Die 13 ohne Erdnuss, ich habe eine Allergie."],
            "WICHTIG !!! Allergie: Erdnuss",
        ),
        (
            ["Die 13 ohne Zwiebeln, Lauch, Koriander, ich habe eine Allergie."],
            "WICHTIG !!! Allergie: Zwiebeln, Koriander",
        ),
        # No comma, as a speech engine may write it.
        (["Die 13 ohne Zwiebeln und ich habe eine Allergie"], REMOVAL_AS_ALLERGY),
        (["Die 13, keine Zwiebeln, ich habe eine Allergie."], REMOVAL_AS_ALLERGY),
        (["Ich habe eine Allergie, die 13 ohne Zwiebeln."], REMOVAL_AS_ALLERGY),
        # A wish is no allergy either.
        (["Die 13 mit Tofu, ich habe eine Allergie."], "WICHTIG !!! Allergie: Tofu"),
        # Nobody named one.
        ([], REMOVAL_AS_ALLERGY),
    ],
)
def test_a_note_about_an_allergy_the_guest_did_not_name_is_refused(said, note):
    refused = guards.unsaid_allergy(armed(*said), noted(note))

    assert refused is not None and refused.error_code == "invalid_input"
    assert SAY_ASK_ALLERGY in (refused.hint or "")
    assert guards.unsaid_allergy(armed(*said), noted("x", order_note=note))


@pytest.mark.parametrize(
    ("said", "note"),
    [
        (["Ich habe eine Zwiebelallergie."], REMOVAL_AS_ALLERGY),
        (["Ich bin gegen Zwiebeln allergisch."], "WICHTIG !!! Zwiebelallergie"),
        (["Zwiebeln vertrage ich nicht."], REMOVAL_AS_ALLERGY),
        (["Ich vertrage keine Zwiebeln."], REMOVAL_AS_ALLERGY),
        (["Ich darf keine Zwiebeln."], REMOVAL_AS_ALLERGY),
        (["Ich reagiere auf Erdbeeren."], "WICHTIG !!! Allergie: Erdbeeren"),
        (["Ich bin Tomatenallergiker."], "WICHTIG !!! Allergie: Tomaten"),
        (["Ich bin auf Äpfel allergisch."], "WICHTIG !!! Apfelallergie"),
        (["Meine Frau hat Zöliakie."], "WICHTIG !!! Allergie (Frau): Gluten"),
        (
            ["Sesam darf meine Frau nicht essen, sie ist allergisch."],
            "WICHTIG !!! Allergie: Sesam",
        ),
        (
            ["Bei Erdnüssen bekomme ich Atemnot, ich bin allergisch."],
            "WICHTIG !!! Allergie: Erdnuss",
        ),
        # Maxi's own example of a guest (27.11.2026).
        (
            ["Ich habe eine Allergie, also bitte keine Nüsse."],
            "WICHTIG !!! Allergie: Nüsse",
        ),
        (
            ["Die 13 ohne Zwiebeln und ich habe eine Erdnussallergie."],
            "WICHTIG !!! Allergie: Erdnuss. Ohne Zwiebeln",
        ),
        (
            ["Die 13 ohne Zwiebeln, gegen Tomaten bin ich allergisch."],
            "WICHTIG !!! Allergie: Tomaten, ohne Zwiebeln",
        ),
        # A remark behind the allergy names none, nor does a removal.
        (
            ["Ich habe eine Kiwiallergie."],
            "WICHTIG !!! Allergie: Kiwi, Lauch weglassen",
        ),
        (
            ["Ich habe eine Kiwiallergie."],
            "WICHTIG !!! Allergie: Kiwi (Kunde), bitte beachten",
        ),
        (
            ["Ich habe eine Kiwiallergie."],
            "WICHTIG !!! Allergie: Kiwi - gilt für alle Gerichte",
        ),
        (
            ["Ich habe eine Nussallergie."],
            "WICHTIG !!! Allergie: Nüsse für alle Gerichte",
        ),
        # The answer to the question counts whole, whatever its words.
        ([SAID, "Gegen die Zwiebeln."], REMOVAL_AS_ALLERGY),
        ([SAID, "Ohne Zwiebeln."], REMOVAL_AS_ALLERGY),
        ([SAID, "Kiwi."], "WICHTIG !!! Allergie: Kiwi"),
        # A letter and a number are the ingredient, no noun in front of it.
        ([SAID, "Gegen E 621."], "WICHTIG !!! Allergie: E 621"),
        ([SAID, "B 12."], "WICHTIG !!! Allergie: B 12"),
        # The guest's own words on the note, removal and all.
        ([SAID], f"WICHTIG !!! {SAID}"),
        ([SAID, "Gegen Erdnuss."], f"WICHTIG !!! Allergie: {SAID} Gegen Erdnuss."),
        # A note that names no ingredient, or is none about an allergy.
        ([SAID], "WICHTIG !!! Allergie"),
        ([SAID], "ohne Zwiebeln"),
        ([], "WICHTIG !!! Rollstuhl, bitte Platz am Eingang"),
        # A denied allergy is another issue (#1102): as before.
        (
            ["Die 13, ich habe keine Erdnussallergie."],
            "WICHTIG !!! Allergie: Erdnuss",
        ),
    ],
)
def test_an_allergy_the_guest_named_is_never_refused_away(said, note):
    assert guards.unsaid_allergy(armed(*said), noted(note)) is None


# The form the guest names it in: plural ("Zwiebeln") and compound ("Zwiebel").
FORMS = [
    "Ich habe eine {stem}allergie.",
    "Ich habe eine {stem}-Allergie.",
    "Ich bin {stem}allergiker.",
    "Ich bin allergisch gegen {name}.",
    "Ich bin auf {name} allergisch.",
    "Ich vertrage keine {name}.",
    "{name} vertrage ich nicht.",
    "Ich reagiere auf {name}.",
    "Ich darf keine {name} essen.",
    "Ich bin allergisch gegen Sesam und {name}.",
    "Meine Frau hat eine {stem}allergie.",
    "Mein Sohn verträgt keine {name}.",
    "Die 13 ohne Lauch und ich habe eine {stem}allergie",
    "Die 13 ohne Lauch, {name} vertrage ich nicht.",
    "Ohne {name}, dagegen bin ich allergisch.",
    "Ich habe eine Allergie, also bitte keine {name}.",
]


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize(
    ("name", "stem"),
    [
        ("Zwiebeln", "Zwiebel"),
        ("Erdnüsse", "Erdnuss"),
        ("Äpfel", "Apfel"),
        ("Eier", "Ei"),
        ("Kiwis", "Kiwi"),
        ("Milch", "Milch"),
        ("E 621", "E 621"),
    ],
)
def test_a_named_allergy_passes_or_is_asked_about_and_then_passes(name, stem, form):
    """The side that matters most: refused away it would be lost. Where the
    core cannot tell it from a removal, it asks, and the answer passes."""
    said = form.format(name=name, stem=stem)
    note = noted(f"WICHTIG !!! Allergie: {name}")

    if guards.unsaid_allergy(armed(said), note) is not None:
        assert guards.allergy_unnamed(armed(said))
    for answer in (f"{name}.", f"Gegen {name}.", f"Ohne {name}, wegen der Allergie."):
        state = armed(said, answer, allergy_answers=[answer])
        assert guards.unsaid_allergy(state, note) is None


def test_an_allergen_named_without_a_health_word_counts():
    """ "Bei Nüssen kriege ich keine Luft" keeps no sentence; the letter is
    known (`allergens_said`), and the note must not be refused away."""
    state = armed(allergens_said=["H"])
    assert guards.unsaid_allergy(state, noted("WICHTIG !!! Allergie: Nüsse")) is None


# When the core asks


@pytest.mark.parametrize(
    ("said", "unnamed"),
    [
        ([SAID], True),
        (["Ich habe eine Allergie."], True),
        (["Die 13 ohne Erdnuss, ich habe eine Allergie."], True),
        (["Ich habe eine Erdnussallergie."], False),
        (["Ich habe eine Allergie gegen Tomaten."], False),
        ([SAID, "Gegen Erdnuss."], False),
        ([SAID, "Das weiß ich nicht."], False),
        (["Ich habe Zöliakie."], False),
        (["Haben Sie Pizza? Ich habe keine Allergie."], False),
        ([], False),
    ],
)
def test_the_core_asks_only_while_no_ingredient_is_named(said, unnamed):
    assert guards.allergy_unnamed(armed(*said)) is unnamed


@pytest.mark.parametrize("field", ["last_say", "unheard_say"])
def test_the_core_does_not_ask_twice_in_a_row(field):
    state = armed(SAID, **{field: SAY_ASK_ALLERGY})
    assert not guards.allergy_unnamed(state)


def test_the_question_about_several_dishes_goes_first(session, state, cart):
    """Never two questions at once: the draft asks for the ingredient later."""
    scope = SAY_ALLERGY_SCOPE
    result, _ = run(session, state, SAID, search(), cart("ohne Zwiebeln", scope))

    assert result.say == [scope]


def test_an_open_choice_of_a_dish_goes_first(session, state):
    state.offered_items = {"x": ("12", "Suppe")}
    noted = LLMTurn(say=SAY_ALLERGY_NOTED)
    result, _ = run(session, state, "Eine Suppe, ich habe eine Allergie.", noted)

    assert result.say == [SAY_ALLERGY_NOTED]


def test_the_question_takes_the_place_of_the_offer(session, state):
    """Two refused sentences of the model end in the offer to look a dish up,
    which answers nothing the guest asked."""
    own = LLMTurn(say="Das merke ich mir, kein Problem.")
    result, _ = run(session, state, "Ich habe eine Allergie.", own, own)

    assert result.say == [SAY_ASK_ALLERGY]


def test_a_question_keeps_its_own_answer(session, state):
    result, _ = run(
        session,
        state,
        "Haben Sie etwas für mich? Ich habe eine Allergie.",
        LLMTurn(say=SAY_ALLERGY_NOTED),
    )

    assert result.say == [SAY_ALLERGY_NOTED]
