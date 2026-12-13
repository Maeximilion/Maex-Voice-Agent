"""The kept question (#1244, step 1 of design 1+ of #1110): the search's own
question about which dish was meant is kept once the guest heard it, with the
guest's words and the wish, and the guest's next sentence is read as its
answer before the model gets it. Unit tests without a database; whole turns
through the loop and the phone line are in `test_agent_kept_question_loop.py`.

The redo of #1245 (reverted by #1249): the findings of its deep review on
#1244 are named by their number where a test pins one."""

import unicodedata
import uuid
from typing import Any

import pytest

from api.agent.consent import kept_answer
from api.agent.dispatch import ToolResult
from api.agent.guards import note_said, note_unheard
from api.agent.loop import _HEARD, _answer_kept_question, _keep_question
from api.agent.recording import SAY_RECORDING_STOPPED
from api.agent.state import (
    ConversationState,
    apply_tool_result,
    order_dropped,
    replace_cart,
    search_question,
)

S7 = str(uuid.uuid4())
NOODLES = str(uuid.uuid4())
PHO = str(uuid.uuid4())
QUESTION = "Meinen Sie Nummer S7, Sushi Lachs?"
TWO = "Meinen Sie Nummer S7, Sushi Lachs oder Nummer 7, Gebratene Nudeln?"
SAID = "Die sieben, bitte."


def new_state():
    return ConversationState(call_id=uuid.uuid4(), tenant_id=uuid.uuid4())


def hit(item_id, number, name):
    return {"menu_item_id": item_id, "number": number, "name": name, "sold_out": False}


def unsure(*hits, say=QUESTION, wish=None) -> ToolResult:
    """The search's answer when it was unsure which dish was meant."""
    data: dict[str, Any] = {"match_type": "ambiguous", "results": list(hits)}
    if wish:
        data["wish"] = {"kind": "note", "text": wish}
    return ToolResult(ok=True, data=data, say=say)


def asked(state=None, *, result=None, say=QUESTION, said=SAID):
    """One turn: the search was unsure about "die sieben", the model said
    `say`, and the core kept the question if `say` asked it."""
    state = state or new_state()
    result = result or unsure(hit(S7, "S7", "Sushi Lachs"))
    apply_tool_result(state, "search_menu", result)
    staged = search_question(result, said)
    note_said(state, say)
    _keep_question(state, [staged] if staged else [], say, allergy=False)
    return state


# --- the answer reader -----------------------------------------------------


@pytest.mark.parametrize(
    "said",
    [
        "Ja.",
        "Ja, genau.",
        "Gerne.",
        "Ja gerne.",
        "Ja bitte.",
        "Genau.",
        "Richtig.",
        "Ach ja.",
        "Äh, ja.",
        # Review of this PR: the ear's other spellings of a sound
        # (`numberwords.hesitation`), and "danke schön" in two words.
        "Eh, ja.",
        "Ähh, ja.",
        "Ja, danke schön.",
    ],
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


def test_a_yes_is_read_only_for_one_dish():
    assert kept_answer("Ja.", 2) is None


@pytest.mark.parametrize(
    "said",
    [
        "Nein danke.",
        "Nein.",
        "Nee, lieber nicht.",
        "Nein, nein.",
        "Nein, das nicht.",
        # Finding 1003: a sound in front, as `escalation._AROUND` reads one.
        "Ach nein.",
        "Oh nein.",
        "Also nein.",
        "Äh, nein.",
        "Öhm nein.",
        "Hmmm, nein.",
        # Review of this PR: closing declines are a plain no.
        "Nein danke, das wars.",
        "Nein, sonst nichts.",
        "Nein, das ist alles.",
        "Nein, passt schon.",
        "Nein, gar nicht.",
        "Nein, auf keinen Fall.",
        "Nein, ich glaube nicht.",
    ],
)
def test_a_plain_no(said):
    assert kept_answer(said, 1) == "no"


@pytest.mark.parametrize(
    "said",
    [
        "Nein, die 17.",
        "Nee, die mit Lachs.",
        "Nein, ich meine die Ente.",
        "Ach nein, die 23.",
        "Nein, nicht die 13, die 23.",
        # Review of this PR: "gerne" behind a no begins a wish, no yes.
        "Nein, ich hätte gerne die 17.",
        "Nein, gerne die Ente.",
    ],
)
def test_a_no_with_more_is_a_correction(said):
    assert kept_answer(said, 1) == "correction"


@pytest.mark.parametrize(
    "said",
    [
        # Finding 2: a no taken back, a yes behind it, a question asked back.
        "Nein, doch.",
        "Nein, doch die S7.",
        "Nein, ja genau.",
        "Nein, ist das die mit Lachs",
        "Nein, ist das die mit Lachs?",
        "Nein. Haben Sie auch Ente?",
        # Finding 3: "ne" is the short "eine", no no.
        "Ne Ente bitte.",
        "Ne Pho Bo.",
        # A decline behind a yes, and a doubt.
        "Ja, lieber nicht.",
        "Ja, nicht.",
        "Na ja.",
    ],
)
def test_a_no_word_that_is_no_answer_is_left_to_the_model(said):
    assert kept_answer(said, 1) is None


@pytest.mark.parametrize(
    "said",
    [
        "Ja, dann noch die 13.",
        "Ist das die mit Lachs?",
        "Ja, 2.",
        "Die Ente bitte.",
        "Ja, aber ohne Zwiebeln.",
        "",
    ],
)
def test_any_other_sentence_is_left_to_the_model(said):
    assert kept_answer(said, 1) is None


# --- what the search asks ---------------------------------------------------


def test_the_search_question_holds_its_dishes_words_and_wish():
    question = search_question(
        unsure(hit(S7, "S7", "Sushi Lachs"), wish="ohne Zwiebeln"), SAID
    )

    assert question is not None
    assert question.choices == 1
    assert question.say == QUESTION
    assert question.said == SAID
    assert question.wish == "ohne Zwiebeln"


def test_a_clear_hit_asks_nothing():
    result = ToolResult(
        ok=True,
        data={"match_type": "exact_number", "results": [hit(PHO, "13", "Pho Bo")]},
        say="Die 13, Pho Bo.",
    )

    assert search_question(result, SAID) is None


def test_a_failed_search_asks_nothing():
    result = ToolResult(ok=False, data={}, say="Das habe ich nicht gefunden.")

    assert search_question(result, SAID) is None


def test_one_unclear_part_of_a_split_sentence_is_its_question():
    """Finding 1002: the core's split say tells first and asks last; the
    part's own question is the one kept."""
    result = ToolResult(
        ok=True,
        data={
            "match_type": "positions",
            "positions": [
                {
                    "query": "die 13",
                    "ok": True,
                    "match_type": "exact_number",
                    "results": [hit(PHO, "13", "Pho Bo")],
                    "say": None,
                },
                {
                    "query": "die sieben",
                    "ok": True,
                    "match_type": "ambiguous",
                    "results": [hit(S7, "S7", "Sushi Lachs")],
                    "wish": {"kind": "note", "text": "ohne Zwiebeln"},
                    "say": QUESTION,
                },
            ],
        },
        say=f"Die 13, Pho Bo. {QUESTION}",
    )

    question = search_question(result, "Die 13 und die sieben ohne Zwiebeln.")

    assert question is not None
    assert question.say == QUESTION
    assert question.choices == 1
    assert question.wish == "ohne Zwiebeln"


def test_two_unclear_parts_keep_no_question():
    """One question for the whole sentence is step 3's; step 1 keeps one."""
    part = {"ok": True, "match_type": "ambiguous", "say": QUESTION}
    result = ToolResult(
        ok=True,
        data={
            "match_type": "positions",
            "positions": [
                {**part, "query": "a", "results": [hit(S7, "S7", "Sushi Lachs")]},
                {**part, "query": "b", "results": [hit(PHO, "13", "Pho Bo")]},
            ],
        },
    )

    assert search_question(result, SAID) is None


# --- kept once asked -------------------------------------------------------


def test_the_question_is_kept_once_the_guest_heard_it():
    state = asked(result=unsure(hit(S7, "S7", "Sushi Lachs"), wish="ohne Zwiebeln"))

    assert state.kept_question is not None
    assert state.to_prompt_json()["kept_question"] == {
        "asked": QUESTION,
        "guest_said": SAID,
        "wish": "ohne Zwiebeln",
    }


def test_the_prompt_carries_no_id():
    state = asked()

    assert S7 not in str(state.to_prompt_json())


@pytest.mark.parametrize(
    "say",
    [
        "Unter welcher Nummer erreichen wir Sie?",
        # Finding 1: other questions that name the dish are not its question.
        "Wie viele Nummer S7, Sushi Lachs möchten Sie?",
        "Möchten Sie Nummer S7, Sushi Lachs mit Reis?",
        "Einmal Nummer S7, Sushi Lachs. Noch etwas?",
        # Its question in other words: kept only as the search said it.
        "Meinten Sie die Nummer S7, Sushi Lachs?",
        # Codex on #1265: its words as the head of a longer choice, with or
        # without the mark, ask about two dishes.
        "Meinen Sie Nummer S7, Sushi Lachs oder Nummer 7, Gebratene Nudeln.",
        "Meinen Sie Nummer S7, Sushi Lachs oder Nummer 7, Gebratene Nudeln?",
    ],
)
def test_a_sentence_that_does_not_ask_it_keeps_nothing(say):
    state = asked(say=say)

    assert state.kept_question is None


@pytest.mark.parametrize(
    "say",
    [
        # Finding 4: an abbreviation in front does not cut the question off.
        f"Die Nr. 23 haben wir leider nicht. {QUESTION}",
        # Finding 1002: the split say may tell after it.
        f"{QUESTION} Die 99 haben wir leider nicht auf der Karte.",
        # Spoken as the model spoke it: case and punctuation are not heard.
        "meinen sie nummer s7 sushi lachs?",
    ],
)
def test_a_sentence_that_holds_the_question_keeps_it(say):
    state = asked(say=say)

    assert state.kept_question is not None


def test_two_questions_in_one_turn_keep_none():
    """Findings 41 and 19: two unclear searches in one turn, and the guest
    hears more dishes than either question holds. Neither is the one a yes
    answers."""
    state = new_state()
    first = unsure(hit(S7, "S7", "Sushi Lachs"))
    second = unsure(hit(PHO, "13", "Pho Bo"), say="Meinen Sie Nummer 13, Pho Bo?")
    staged = [search_question(first, SAID), search_question(second, SAID)]
    say = f"{QUESTION} Und meinen Sie Nummer 13, Pho Bo?"
    note_said(state, say)
    _keep_question(state, [q for q in staged if q], say, allergy=False)

    assert state.kept_question is None


def test_the_same_question_twice_in_one_turn_is_one():
    """The model searched twice with the same words: one question."""
    state = new_state()
    result = unsure(hit(S7, "S7", "Sushi Lachs"))
    staged = [search_question(result, SAID), search_question(result, SAID)]
    note_said(state, QUESTION)
    _keep_question(state, [q for q in staged if q], QUESTION, allergy=False)

    assert state.kept_question is not None


def test_an_allergy_in_the_sentence_keeps_no_question():
    """The rule of design 1+: a sentence that speaks of an allergy and names
    a dish is one question for both, step 3's; this one is not kept."""
    state = new_state()
    staged = search_question(unsure(hit(S7, "S7", "Sushi Lachs")), SAID)
    note_said(state, QUESTION)
    _keep_question(state, [staged] if staged else [], QUESTION, allergy=True)

    assert state.kept_question is None


# --- the answer ------------------------------------------------------------


def test_yes_reaches_the_model():
    state = asked()

    _answer_kept_question(state, "Ja.")

    assert state.to_prompt_json()["kept_question"]["answer"] == "yes"


@pytest.mark.parametrize("said", ["Nein danke.", "Nein, die 17.", "Nein, die S7."])
def test_no_or_a_correction_takes_nothing_back(said):
    """Findings 9, 12, 14, 36, 6, 38, 1000, 5, 23: nothing shrinks the
    dishes the core knows. The answer is the model's information; the
    read-back and its yes stay the guard."""
    state = asked()
    known = set(state.known_item_ids)
    offered = dict(state.offered_items)

    _answer_kept_question(state, said)

    assert state.kept_question.answer in ("no", "correction")
    assert state.known_item_ids == known
    assert state.offered_items == offered


def test_a_yes_to_two_dishes_picks_none():
    state = asked(
        result=unsure(
            hit(S7, "S7", "Sushi Lachs"), hit(NOODLES, "7", "Gebratene Nudeln"), say=TWO
        ),
        say=TWO,
    )

    _answer_kept_question(state, "Ja.")

    assert state.kept_question.answer is None
    assert "answer" not in state.to_prompt_json()["kept_question"]


def test_a_yes_to_a_question_talked_over_answers_nothing():
    state = asked()
    note_unheard(state, QUESTION)

    _answer_kept_question(state, "Ja.")

    assert state.kept_question is not None
    assert state.kept_question.answer is None


@pytest.mark.parametrize(
    "core_said",
    # Finding 16: the phone line's own sentences between question and answer.
    ["Sind Sie noch da?", SAY_RECORDING_STOPPED],
)
def test_a_core_sentence_after_it_keeps_the_question_and_answers_nothing(core_said):
    """The guest's "Ja" answers the core's sentence. The question stays for
    the model, which asks it again; asked again, the answer counts."""
    state = asked()
    note_said(state, core_said)

    assert state.kept_question is not None
    _answer_kept_question(state, "Ja.")
    assert state.kept_question.answer is None
    assert state.to_prompt_json()["kept_question"]["asked"] == QUESTION

    note_said(state, QUESTION)
    _keep_question(state, [], QUESTION, allergy=False)
    _answer_kept_question(state, "Ja.")
    assert state.kept_question.answer == "yes"


@pytest.mark.parametrize(
    "say",
    [
        # Review of this PR: another question around it, in the core's split
        # say or the model's, and the guest's answer may be to that one.
        f"{QUESTION} Und darf es sonst noch etwas sein?",
        "Die Nummer 99 habe ich nicht auf der Karte. Können Sie das noch "
        f"einmal sagen? {QUESTION}",
        f"Meinen Sie Reis bei Beilage oder bei Extras? {QUESTION}",
    ],
)
def test_a_sentence_with_another_question_keeps_none(say):
    state = asked(say=say)

    assert state.kept_question is None


def test_an_old_question_asked_beside_a_new_one_keeps_none():
    """Review of this PR: the question of the turn before, unanswered, and a
    new search's question in one sentence: two questions."""
    state = asked()
    _answer_kept_question(state, "Wie bitte?")
    new = unsure(hit(PHO, "13", "Pho Bo"), say="Meinen Sie Nummer 13, Pho Bo?")
    staged = search_question(new, SAID)
    say = f"{QUESTION} Und meinen Sie Nummer 13, Pho Bo?"
    note_said(state, say)
    _keep_question(state, [staged] if staged else [], say, allergy=False)

    assert state.kept_question is None


def test_the_question_is_found_in_either_unicode_form():
    """Review of this PR: a name stored with a decomposed umlaut is the same
    name the model says composed."""
    said = "Meinen Sie Nummer 9, Käsespätzle?"
    result = unsure(hit(S7, "9", "Käsespätzle"), say=unicodedata.normalize("NFD", said))
    state = asked(result=result, say=said)

    assert state.kept_question is not None


def test_a_long_sentence_after_it_still_lets_the_answer_count():
    """Review of this PR: `last_say` keeps only the end of a long sentence;
    the answer is read against the whole sentence the guest heard."""
    told = " ".join(["Die Frühlingsrollen haben wir heute leider nicht."] * 8)
    state = asked(say=f"{QUESTION} {told}")

    _answer_kept_question(state, "Ja.")

    assert state.kept_question.answer == "yes"


def test_the_guest_sentence_is_kept_short():
    """Review of this PR: the state between turns stays of constant size."""
    long = "Die sieben, " + "und dann noch etwas ganz anderes, " * 40
    state = asked(said=long)

    kept = state.to_prompt_json()["kept_question"]
    assert kept["guest_said"].startswith("Die sieben")
    assert len(kept["guest_said"]) <= 300


def test_a_statement_after_it_in_the_same_sentence_leaves_the_yes():
    """Finding 1002: a told sentence behind the question asks nothing."""
    say = f"{QUESTION} Die 99 haben wir leider nicht auf der Karte."
    state = asked(say=say)

    _answer_kept_question(state, "Ja.")

    assert state.kept_question.answer == "yes"


# --- what ends it, and what does not ---------------------------------------


def test_an_answered_question_is_never_asked_again():
    """Findings 31 and 1: after the answer turn the question is over; the
    same words later are a new search's question or none."""
    state = asked()
    _answer_kept_question(state, "Ja.")
    note_said(state, QUESTION)
    _keep_question(state, [], QUESTION, allergy=False)

    assert state.kept_question is None


def test_an_unanswered_question_asked_again_is_kept():
    state = asked()
    _answer_kept_question(state, "Wie bitte?")
    note_said(state, f"Entschuldigung. {QUESTION}")
    _keep_question(state, [], f"Entschuldigung. {QUESTION}", allergy=False)

    assert state.kept_question is not None
    assert state.kept_question.answer is None


def test_a_turn_that_does_not_ask_again_ends_it():
    state = asked()
    _answer_kept_question(state, "Ja.")
    say = "Gerne. Darf es noch etwas sein?"
    note_said(state, say)
    _keep_question(state, [], say, allergy=False)

    assert state.kept_question is None


def test_a_cart_never_ends_it():
    """Finding 7: unrelated lines, and one of its own dishes, leave it to the
    turn that answers it."""
    state = asked()
    state.known_item_ids |= {PHO}
    replace_cart(state, [{"menu_item_id": PHO, "quantity": 1}])
    replace_cart(state, [{"menu_item_id": S7, "quantity": 1}])

    assert state.kept_question is not None


def test_a_later_search_in_the_answer_turn_leaves_it_for_the_turn():
    """Finding 34: a search while the guest answers stages nothing in the
    state; the question and its answer stay in sight for every hop."""
    state = asked()
    _answer_kept_question(state, "Nein, die 13.")
    apply_tool_result(
        state, "search_menu", unsure(hit(PHO, "13", "Pho Bo"), say="Meinen Sie 13?")
    )

    assert state.kept_question.say == QUESTION
    assert state.to_prompt_json()["kept_question"]["answer"] == "correction"


def test_a_read_back_ends_it():
    """Finding 15: the draft read out is what the guest answers next."""
    state = asked()
    apply_tool_result(
        state,
        "draft_order",
        ToolResult(
            ok=True,
            data={"order_id": str(uuid.uuid4()), "readback": "Einmal S7. Passt das?"},
        ),
        {"items": [{"menu_item_id": S7, "quantity": 1}]},
    )

    assert state.kept_question is None


def test_no_question_is_kept_while_a_draft_waits_for_its_yes():
    """Review of this PR (sweep): a search and a draft in one turn, and the
    model says the read-back and the search's question. The read-back is
    what the guest answers; the question is not kept."""
    state = new_state()
    # An order's read-back may close with its time, no question (#678).
    read_back = "Einmal Nummer 13, Pho Bo, abholbereit um 18:30 Uhr."
    state.readback = read_back
    staged = search_question(unsure(hit(S7, "S7", "Sushi Lachs")), SAID)
    for say in (f"{read_back} {QUESTION}", f"{QUESTION} {read_back}"):
        note_said(state, say)
        _keep_question(state, [staged] if staged else [], say, allergy=False)

        assert state.kept_question is None


def test_a_cancelled_order_takes_the_question_with_it():
    state = asked()
    order_dropped(state)

    assert state.kept_question is None


# --- the ladder ------------------------------------------------------------


def test_the_ladder_does_not_count_the_question():
    """Findings 9 and 1004: the ladder counts what the guest gave, and a
    question the core keeps is none of it. A yes counts through the dish it
    puts in the order, a correction through the dish found next."""
    assert "kept_question" not in _HEARD
    state = asked()
    before = state.model_dump(include=_HEARD)
    _answer_kept_question(state, "Nein.")

    assert state.model_dump(include=_HEARD) == before
