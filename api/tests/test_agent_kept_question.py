"""The kept question (#1244, step 1 of design 1+ of #1110): the search's own
question about which dish was meant is kept with what was read, the model asks
it, and the guest's next sentence is read as its answer before the model gets
it. Unit tests without a database; the turn through the loop is in
`test_agent_kept_question_loop.py`."""

import uuid
from typing import Any

import pytest

from api.agent.consent import kept_answer
from api.agent.dispatch import ToolResult
from api.agent.guards import note_said, note_unheard
from api.agent.loop import _HEARD, _answer_kept_question
from api.agent.state import (
    ConversationState,
    apply_tool_result,
    order_dropped,
    replace_cart,
)

S7 = str(uuid.uuid4())
SIEBEN = str(uuid.uuid4())
PHO = str(uuid.uuid4())
QUESTION = "Meinen Sie Nummer S7, Sushi Lachs?"
TWO = "Meinen Sie Nummer S7, Sushi Lachs, oder Nummer 7, Gebratene Nudeln?"


def new_state():
    return ConversationState(call_id=uuid.uuid4(), tenant_id=uuid.uuid4())


def hit(item_id, number, name):
    return {"menu_item_id": item_id, "number": number, "name": name, "sold_out": False}


def searched(state, data, said="Die sieben, bitte."):
    apply_tool_result(state, "search_menu", ToolResult(ok=True, data=data), said=said)


def asked_s7(state=None, *, wish=None):
    """The search was unsure about "die sieben" and offered S7; the model
    asked about it."""
    state = state or new_state()
    data: dict[str, Any] = {
        "match_type": "ambiguous",
        "results": [hit(S7, "S7", "Sushi Lachs")],
    }
    if wish:
        data["wish"] = {"kind": "note", "text": wish}
    searched(state, data)
    note_said(state, QUESTION)
    return state


# --- the answer reader -----------------------------------------------------


@pytest.mark.parametrize(
    "said",
    ["Ja.", "Ja, genau.", "Gerne.", "Ja gerne.", "Ja bitte.", "Genau.", "Richtig."],
)
def test_a_plain_yes_picks_the_one_dish(said):
    assert kept_answer(said, 1) == "yes"


@pytest.mark.parametrize(
    "said",
    # #1110 item 47a: these close a read-back or decline an offer, they
    # choose no dish.
    ["Danke, passt so.", "Passt.", "Stimmt so.", "Danke.", "Bitte.", "Okay.", "Gut."],
)
def test_words_that_close_a_read_back_answer_nothing(said):
    assert kept_answer(said, 1) is None


def test_a_yes_to_two_dishes_picks_none():
    assert kept_answer("Ja.", 2) is None


@pytest.mark.parametrize("said", ["Nein danke.", "Nein.", "Nee, lieber nicht."])
def test_a_plain_no(said):
    assert kept_answer(said, 1) == "no"


@pytest.mark.parametrize(
    "said", ["Nein, die 17.", "Nee, die mit Lachs.", "Nein, ich meine die Ente."]
)
def test_a_no_with_more_is_a_correction(said):
    assert kept_answer(said, 1) == "correction"


@pytest.mark.parametrize(
    "said",
    [
        "Ja, dann noch die 13.",
        "Ist das die mit Lachs?",
        "Ja, 2.",
        "Die Ente bitte.",
        "Ja, aber ohne Zwiebeln.",
    ],
)
def test_any_other_sentence_is_left_to_the_model(said):
    assert kept_answer(said, 1) is None


# --- kept, asked, ended ----------------------------------------------------


def test_the_question_is_kept_once_the_guest_heard_it():
    state = asked_s7(wish="ohne Zwiebeln")

    kept = state.kept_question
    assert kept is not None
    assert kept.say == QUESTION
    assert kept.said == "Die sieben, bitte."
    assert kept.wish == "ohne Zwiebeln"
    assert S7 in state.known_item_ids
    assert state.to_prompt_json()["kept_question"] == {
        "dishes": ["Nummer S7 Sushi Lachs"],
        "said": "Die sieben, bitte.",
        "wish": "ohne Zwiebeln",
    }


def test_a_staged_question_is_not_sent_before_it_is_asked():
    state = new_state()
    searched(
        state, {"match_type": "ambiguous", "results": [hit(S7, "S7", "Sushi Lachs")]}
    )

    assert state.kept_question is not None
    assert "kept_question" not in state.to_prompt_json()


def test_a_sentence_that_does_not_ask_it_ends_it():
    """The model asks for something else: nobody was asked to choose."""
    state = new_state()
    searched(
        state, {"match_type": "ambiguous", "results": [hit(S7, "S7", "Sushi Lachs")]}
    )
    note_said(state, "Unter welcher Nummer erreichen wir Sie?")

    assert state.kept_question is None
    assert S7 not in state.known_item_ids


def test_a_sentence_that_names_the_dish_but_asks_nothing_ends_it():
    state = asked_s7()
    note_said(state, "Einmal Nummer S7, Sushi Lachs. Noch etwas?")

    assert state.kept_question is None


def test_a_clear_hit_is_never_kept():
    state = new_state()
    searched(
        state, {"match_type": "exact_number", "results": [hit(PHO, "13", "Pho Bo")]}
    )

    assert state.kept_question is None


def test_a_dish_already_known_is_not_asked_about_again():
    state = new_state()
    searched(
        state, {"match_type": "exact_number", "results": [hit(S7, "S7", "Sushi Lachs")]}
    )
    searched(
        state, {"match_type": "ambiguous", "results": [hit(S7, "S7", "Sushi Lachs")]}
    )

    assert state.kept_question is None


def test_a_dish_known_before_still_counts_as_a_choice():
    """Codex PR #1245, P1: the 7 was found before, the search now offers the 7
    and S7, and the guest hears both. A bare "Ja" chooses neither, and a no
    takes back only S7, never the 7 known before."""
    state = new_state()
    searched(
        state,
        {
            "match_type": "exact_number",
            "results": [hit(SIEBEN, "7", "Gebratene Nudeln")],
        },
    )
    searched(
        state,
        {
            "match_type": "ambiguous",
            "results": [
                hit(S7, "S7", "Sushi Lachs"),
                hit(SIEBEN, "7", "Gebratene Nudeln"),
            ],
        },
    )
    note_said(state, TWO)

    _answer_kept_question(state, "Ja.", allergy=False)
    assert state.kept_question.answer is None

    _answer_kept_question(state, "Nein danke.", allergy=False)
    assert state.kept_question.answer == "no"
    assert SIEBEN in state.known_item_ids
    assert S7 not in state.known_item_ids


def test_two_unclear_parts_keep_no_question():
    """A sentence with two unclear dishes is step 3's (one question for the
    whole sentence); step 1 keeps only one."""
    state = new_state()
    searched(
        state,
        {
            "match_type": "positions",
            "positions": [
                {"match_type": "ambiguous", "results": [hit(S7, "S7", "Sushi Lachs")]},
                {"match_type": "ambiguous", "results": [hit(PHO, "13", "Pho Bo")]},
            ],
        },
    )

    assert state.kept_question is None


def test_a_later_clear_search_keeps_the_question():
    """A drink looked up while the guest answers takes nothing back
    (#1110 item 47a, 4)."""
    state = asked_s7()
    searched(
        state, {"match_type": "exact_number", "results": [hit(PHO, "13", "Pho Bo")]}
    )

    assert state.kept_question is not None
    assert state.kept_question.say == QUESTION


def test_a_cancelled_order_takes_the_question_with_it():
    state = asked_s7()
    order_dropped(state)

    assert state.kept_question is None


# --- the answer in the turn ------------------------------------------------


def test_yes_reaches_the_model_and_keeps_the_dish():
    state = asked_s7()

    _answer_kept_question(state, "Ja.", allergy=False)

    assert state.kept_question.answer == "yes"
    assert state.to_prompt_json()["kept_question"]["answer"] == "yes"
    assert S7 in state.known_item_ids


@pytest.mark.parametrize("said", ["Nein danke.", "Nein, die 17."])
def test_no_or_a_correction_takes_the_dish_back(said):
    state = asked_s7()

    _answer_kept_question(state, said, allergy=False)

    assert state.kept_question.answer in ("no", "correction")
    assert S7 not in state.known_item_ids
    assert S7 not in state.offered_items


def test_a_correction_that_names_an_asked_dish_keeps_it():
    """ "Nein, die 7" to a question about S7 and the 7 chooses the 7."""
    state = new_state()
    searched(
        state,
        {
            "match_type": "ambiguous",
            "results": [
                hit(S7, "S7", "Sushi Lachs"),
                hit(SIEBEN, "7", "Gebratene Nudeln"),
            ],
        },
    )
    note_said(state, TWO)

    _answer_kept_question(state, "Nein, die 7.", allergy=False)

    assert state.kept_question.answer == "correction"
    assert SIEBEN in state.known_item_ids
    assert S7 not in state.known_item_ids


def test_an_order_with_an_asked_dish_ends_the_question():
    """Answered: the dish is in the order, the other one leaves the model's
    sight (`test_agent_cart`)."""
    state = new_state()
    searched(
        state,
        {
            "match_type": "ambiguous",
            "results": [
                hit(S7, "S7", "Sushi Lachs"),
                hit(SIEBEN, "7", "Gebratene Nudeln"),
            ],
        },
    )
    note_said(state, TWO)

    replace_cart(state, [{"menu_item_id": SIEBEN, "quantity": 1}])

    assert state.kept_question is None
    assert S7 not in str(state.to_prompt_json())


def test_the_prompt_carries_no_id():
    state = asked_s7()

    assert S7 not in str(state.to_prompt_json())


def test_an_allergy_said_into_the_question_ends_it():
    """#1110 item 47a, 5: the dish is chosen again with the allergy in mind."""
    state = asked_s7()

    _answer_kept_question(
        state, "Ja, aber ich habe eine Erdnussallergie.", allergy=True
    )

    assert state.kept_question is None


def test_a_yes_to_a_question_talked_over_answers_nothing():
    state = asked_s7()
    note_unheard(state, QUESTION)

    _answer_kept_question(state, "Ja.", allergy=False)

    assert state.kept_question is not None
    assert state.kept_question.answer is None


def test_a_yes_to_another_sentence_answers_nothing():
    """The guest heard "Sind Sie noch da?" after the question (the phone line
    keeps the question over it, `telephony/handler.py`): their "Ja" answers
    that one, and the model asks again."""
    state = asked_s7()
    kept = state.kept_question
    note_said(state, "Sind Sie noch da?")
    state.kept_question = kept

    _answer_kept_question(state, "Ja.", allergy=False)

    assert state.kept_question.answer is None
    assert state.to_prompt_json()["kept_question"]["asked"] == QUESTION
    note_said(state, QUESTION)
    _answer_kept_question(state, "Ja.", allergy=False)
    assert state.kept_question.answer == "yes"


def test_a_yes_to_two_dishes_picks_none_and_keeps_both():
    state = new_state()
    searched(
        state,
        {
            "match_type": "ambiguous",
            "results": [
                hit(S7, "S7", "Sushi Lachs"),
                hit(SIEBEN, "7", "Gebratene Nudeln"),
            ],
        },
    )
    note_said(state, TWO)

    _answer_kept_question(state, "Ja.", allergy=False)

    assert state.kept_question.answer is None
    assert {S7, SIEBEN} <= state.known_item_ids


# --- the ladder ------------------------------------------------------------


def test_the_same_question_asked_again_is_no_progress():
    """A model that asks the same question in other words has understood
    nothing new (`UNHEARD_TURNS`)."""
    state = asked_s7()
    before = state.model_dump(include=_HEARD)
    note_said(state, "Also, meinen Sie Nummer S7, Sushi Lachs?")

    assert state.model_dump(include=_HEARD) == before


def test_a_new_question_is_progress():
    state = new_state()
    before = state.model_dump(include=_HEARD)
    asked_s7(state)

    assert state.model_dump(include=_HEARD) != before
