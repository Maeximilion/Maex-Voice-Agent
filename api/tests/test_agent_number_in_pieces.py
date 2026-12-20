"""A phone number the ear cuts into several turns (#1104 L4, 19.12.2026): the
core puts the pieces together, only where they can be nothing else, and the model
reads the turns as the one sentence they were."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.agent import guards
from api.agent.guest_details import (
    SAY_NUMBER_AGAIN,
    SAY_NUMBER_DONE,
    SAY_NUMBER_GOES_ON,
    SAY_NUMBER_NEXT,
    SAY_NUMBER_WHOLE,
)
from api.agent.llm import FakeLLM, LLMTurn
from api.agent.loop import (
    CALLBACK_NUMBER_ASKS,
    SAY_HUMAN_ANSWER,
    SAY_NOT_A_PERSON,
    UNHEARD_TURNS,
    ConversationLoop,
    TurnResult,
)
from api.agent.state import initial_state, note_guest_details, note_hole

CALLER = "+4972215559999"
ASK = "Unter welcher Telefonnummer mit Vorwahl erreichen wir Sie?"
NOW = datetime(2026, 9, 15, 16, 0, tzinfo=UTC)


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


def call(*sentences, caller=None, ask=ASK):
    """The core asked for the number, and the guest says these turns. Each is
    answered with the core's question about the number, where it has one."""
    state = initial_state(uuid.uuid4(), uuid.uuid4(), caller_id=caller)
    guards.note_said(state, ask)
    for sentence in sentences:
        say(state, sentence)
    return state


def say(state, sentence):
    note_guest_details(state, sentence)
    if (question := state.number_question) is not None:
        guards.note_said(state, question)


# --- Pieces that follow each other are one number ---


@pytest.mark.parametrize(
    ("pieces", "number"),
    [
        (["Meine Nummer ist 0721.", "5551234."], "+497215551234"),
        (["0721.", "555.", "1234."], "+497215551234"),
        (["0721", "und dann 555 1234, bitte"], "+497215551234"),
        (["0721", "Ja, 5551234"], "+497215551234"),
        (["0721", "mit 5551234"], "+497215551234"),
        (["0721 und dann", "5551234"], "+497215551234"),
        (["0721 äh", "5551234"], "+497215551234"),
        (["0721 ist die Vorwahl", "5551234"], "+497215551234"),
        (
            ["Null sieben zwei eins", "fünf fünf fünf eins zwei drei vier"],
            "+497215551234",
        ),
        # As the workbench ear writes digits said one by one, and a group the
        # voice goes up behind.
        (["Meine Nummer ist 0721.", "555?", "1, 2, 3, 4"], "+497215551234"),
        (["0, 7, 2, 1", "5-5-5", "1 2 3 4"], "+497215551234"),
        (["0721", "5.551.234."], "+497215551234"),
        (["+49 721", "5551234"], "+497215551234"),
        (["0049 721", "5551234"], "+497215551234"),
        # A pair with a zero in front is a pair, not a number begun anew.
        (["0151", "23", "05", "67", "89"], "+4915123056789"),
        (["0721", "Weiter mit 5551234."], "+497215551234"),
        (["0721", "Die Nummer ist 5551234"], "+497215551234"),
        (["0721", "555, 1, 2, 3, 4."], "+497215551234"),
        # The last two digits of a three-digit area code begin the number.
        (["030", "30123456"], "+493030123456"),
        # The French number is whole at its nine digits, also with the trunk zero
        # behind the country code.
        # The trunk zero in a turn of its own (Codex PR #1328, P1).
        (["+49", "0", "721", "5551234"], "+497215551234"),
        (["0049", "0", "721", "5551234"], "+497215551234"),
        (["0033 6 12 34", "56 78"], "+33612345678"),
        (["0033", "06 12 34 56 78"], "+33612345678"),
        (["+33", "06 12 34 56 78"], "+33612345678"),
        (["Null null drei drei", "06 12 34 56 78"], "+33612345678"),
    ],
)
def test_pieces_are_joined_in_the_order_they_were_said(pieces, number):
    state = call(*pieces)

    assert state.slots["phone"] == number
    assert state.said_numbers == {number}
    assert state.phone_begun is None and state.number_question is None


def test_a_piece_is_no_number_of_guests():
    assert not call("0721", "55512", "4").said_counts & {4, 55512}


@pytest.mark.parametrize(
    "ask",
    [
        # The sentences of the measured model end in a pronoun.
        "Ich habe die Telefonnummer noch nicht. Können Sie mir diese bitte nennen?",
        "Die Rufnummer habe ich nicht verstanden. Können Sie sie noch einmal sagen?",
    ],
)
def test_the_question_for_the_number_may_end_in_a_pronoun(ask):
    assert call("0721", "5551234", ask=ask).slots["phone"] == "+497215551234"


# --- Never an incomplete number ---


@pytest.mark.parametrize(
    ("pieces", "question"),
    [
        (["0721"], SAY_NUMBER_GOES_ON),
        (["07221 5"], SAY_NUMBER_GOES_ON),
        (["0721", "555"], SAY_NUMBER_NEXT),
        (["0171", "234"], SAY_NUMBER_NEXT),
    ],
)
def test_a_number_that_is_not_whole_is_not_kept(pieces, question):
    state = call(*pieces)

    assert "phone" not in state.slots and state.said_numbers == set()
    assert state.number_question == question


@pytest.mark.parametrize(
    "pieces",
    [
        ["030 555", "1234"],  # whole as it is, or the first half of "... 56"
        ["07221", "55512"],
        ["0176 123", "4567"],  # a mobile number has ten or eleven digits
        ["0043 664", "1234567"],
        # Ten digits, and a guest who dictates in short groups: many have eleven.
        ["07221", "12", "34", "56"],
        ["07221", "555 123"],
    ],
)
def test_a_joined_number_that_may_go_on_waits_for_a_yes(pieces):
    state = call(*pieces)

    assert "phone" not in state.slots and state.said_numbers == set()
    assert state.number_question == SAY_NUMBER_WHOLE


@pytest.mark.parametrize(
    "heard",
    ["von von von", "Sehr schön.", "Verpfiffen. 1-2-3-4", "von 55", "Also.", "Ja, ja."],
)
def test_a_group_the_ear_did_not_hear_leaves_no_hole(heard):
    """What the workbench ear made of "fünf fünf fünf" between two groups: the next
    group must not be joined over it."""
    state = call("0721", heard, "1234")

    assert "phone" not in state.slots and state.said_numbers == set()
    assert state.phone_begun is None


@pytest.mark.parametrize(
    "answer",
    [
        "Ja.",
        "Ja, genau.",
        "Ja, das ist die ganze Nummer.",
        "Ja, das war's.",
        "Ja, ist es.",
        "Äh, ja.",
        "Das stimmt.",
        "Das ist die ganze Nummer.",
        "Das war's.",
        "Das ist alles, danke.",
        "Mehr nicht.",
        # The last digits again, or the whole number: no more digits.
        "Ja, 1234.",
        "030 5551234",
        "Ja, 030 5551234.",
    ],
)
def test_a_yes_in_any_words_keeps_the_number(answer):
    state = call("030 555", "1234", answer)

    assert state.slots["phone"] == "+49305551234"
    assert state.number_question is None


@pytest.mark.parametrize(
    ("answers", "number"),
    [
        (["Nein.", "56"], "+4930555123456"),
        (["Nein, da fehlt noch was.", "56"], "+4930555123456"),
        (["Nein, da kommt noch 56.", "56"], "+4930555123456"),
        (["Nein, 56."], "+4930555123456"),
        (["56"], "+4930555123456"),
    ],
)
def test_a_no_waits_for_the_rest(answers, number):
    assert call("030 555", "1234", *answers).slots["phone"] == number


@pytest.mark.parametrize(
    "answer",
    [
        "Moment.",
        "Wie bitte?",
        "von von von",
        "Für vier Personen",
        "Äh.",
        "Und dann",
        # A yes that takes itself back.
        "Ja, noch 56",
        "Ja, Moment.",
        "Ja, ich bin noch da.",
        "Ja, da kommt noch was.",
        "Stimmt nicht.",
        # Codex PR #1328, P1: asked back without its mark, and a yes to a no.
        "Ist das die ganze Nummer",
        "Ja, das ist die falsche Nummer",
        # Words beside the answer may take it back: only a plain one counts.
        "Ja. Auf den Namen Müller.",
        "Auf den Namen Müller, aber bitte nicht am Fenster.",
    ],
)
def test_without_an_answer_the_whole_number_is_asked_for(answer):
    """It may have been a group the ear did not hear, and the yes to the same
    question once more would close a number with a hole."""
    state = call("030 555", "1234", answer)

    assert "phone" not in state.slots
    assert state.number_question == SAY_NUMBER_AGAIN


def test_behind_an_early_yes_only_a_yes_counts():
    for then, phone, question in (
        ("Ja.", "+49305551234", None),
        ("56", None, SAY_NUMBER_AGAIN),
        ("Nein.", None, SAY_NUMBER_AGAIN),
    ):
        state = call("030 555", "1234")
        guards.note_unheard(state, SAY_NUMBER_WHOLE)
        say(state, "Ja.")
        assert state.number_question == SAY_NUMBER_DONE

        say(state, then)

        assert state.slots.get("phone") == phone
        assert state.number_question == question


@pytest.mark.parametrize(
    ("answer", "question"),
    [
        ("Ja.", SAY_NUMBER_DONE),
        # Still dictating: more digits, or a group the ear did not hear.
        ("von von von", SAY_NUMBER_AGAIN),
        ("Nein, 56", SAY_NUMBER_AGAIN),
        ("Nein", SAY_NUMBER_AGAIN),
    ],
)
def test_words_said_before_the_question_was_heard_answer_nothing(answer, question):
    state = call("030 555", "1234")
    guards.note_unheard(state, SAY_NUMBER_WHOLE)

    say(state, answer)

    assert "phone" not in state.slots
    assert state.number_question == question


def test_a_piece_said_before_the_question_was_heard_is_joined():
    """The ear cuts at half a second: the next piece is on its way before the
    core has said a word."""
    state = call("0721")
    guards.note_unheard(state, SAY_NUMBER_GOES_ON)

    say(state, "5551234")

    assert state.slots["phone"] == "+497215551234"


@pytest.mark.parametrize(
    "pieces",
    [
        # More digits than a number has.
        ["0721 555", "123456789"],
        ["0171 2345", "678901"],
        # The last group again, as after a question that cut the guest short.
        ["0721 55", "55 12 34"],
        ["0721 5", "5551234"],
        ["030 555", "1234", "1234"],
        ["030 555", "1234", "Nein, 1234 56"],
        # Digits that make no row.
        ["0171", "drei und zwanzig"],
        ["0721", "5551 äh 5552"],
        ["0721", "zwei hundert dreißig"],
        ["0721", "5551234, 4"],
        ["0721", "555. 555."],
        ["0721 555 12", "3", "3"],
        ["0721 555 12", "3", "Nein, 4"],
        # The last group put right, or another one.
        ["0721 5551", "Nein, 5552"],
        ["030", "8759", "8758"],
        # The rest, or another number.
        ["0721 5", "0123"],
        ["0721", "0722"],
        # Other digits than the ones the yes is about, or one that may be more.
        ["030 555", "1234", "Ja, 56."],
        ["030 555", "1234", "Ja, 586?"],
        ["030 555", "1234", "Ja, 34."],
        # A correction, or nothing more to come.
        ["0721", "Nein, 5551234"],
        ["0721", "Nein."],
    ],
)
def test_where_the_digits_are_in_doubt_the_whole_number_is_asked_for(pieces):
    state = call(*pieces)

    assert "phone" not in state.slots and state.said_numbers == set()
    assert state.number_question == SAY_NUMBER_AGAIN and state.phone_begun is None
    say(state, "0171 2345678")
    assert state.slots["phone"] == "+491712345678"


@pytest.mark.parametrize("over", [True, False])
def test_digits_behind_a_sound_the_ear_had_no_word_for_are_not_joined(over):
    """ "acht" is as short as a click: the workbench ear reported it as one in 3 of
    12 dictations (20.12.2026)."""
    for pieces in (["0721", "55"], ["030 555", "1234"]):
        state = call(*pieces)
        note_hole(state, over=over)

        say(state, "56")

        assert "phone" not in state.slots
        assert state.number_question == SAY_NUMBER_AGAIN


def test_a_yes_closes_no_number_with_a_sound_before_its_question():
    """The last group was said while the core put the question: the guest takes it
    for heard and says yes."""
    state = call("030 555", "1234")
    note_hole(state, over=True)

    say(state, "Ja.")

    assert "phone" not in state.slots
    assert state.number_question == SAY_NUMBER_AGAIN


def test_behind_a_sound_that_answers_a_yes_and_the_whole_number_count():
    """ "Ja", too short for the ear, and once more."""
    state = call("030 555", "1234")
    note_hole(state, over=False)
    say(state, "Ja.")
    assert state.slots["phone"] == "+49305551234"

    state = call("0721")
    note_hole(state, over=True)
    say(state, "0721 5551234")
    assert state.slots["phone"] == "+497215551234"


def test_a_sound_outside_a_number_is_nothing():
    state = call()
    note_hole(state, over=True)
    assert state.phone_begun is None and state.number_question is None


# --- A number said in one go ---


@pytest.mark.parametrize(
    "sentence",
    [
        "Meine Nummer ist 0171 2345678",
        "030 5551234",
        "0721 5551 bitte",
        "0721 5551 ist meine Nummer",
        "0033 6 12 34 56 78",
    ],
)
def test_a_number_of_the_usual_length_is_taken_without_a_question(sentence):
    state = call(sentence)

    assert state.slots["phone"] and state.number_question is None


@pytest.mark.parametrize(
    ("sentence", "number"),
    [
        ("Meine Nummer ist 07221 555.", "+497221555"),
        ("0721 5551 und dann", "+497215551"),
        ("Null sieben zwei zwei eins, fünf fünf fünf.", "+497221555"),
        ("Die Vorwahl ist 0721 und die Nummer 5551", "+497215551"),
        ("0043 664 123", "+43664123"),
        ("0151 1234567", "+491511234567"),  # 015 has eleven digits
    ],
)
def test_a_short_number_is_kept_at_once_and_asked_about(sentence, number):
    """As likely the first half of a longer one. Kept all the same: a call that ends
    here has it on the team's card."""
    state = call(sentence, caller=CALLER)

    assert state.slots["phone"] == number
    assert state.number_question == SAY_NUMBER_WHOLE
    say(state, "Ja.")
    assert state.slots["phone"] == number and state.number_question is None


def test_the_rest_of_a_short_number_replaces_it():
    """Neither a tool nor the model may take the first half any more."""
    state = call("Meine Nummer ist 07221 555.", "1234")

    assert state.slots["phone"] == "+4972215551234"
    assert state.said_numbers == {"+4972215551234"}


@pytest.mark.parametrize("caller", [None, CALLER])
def test_a_no_takes_the_short_number_back(caller):
    state = call("Meine Nummer ist 07221 555.", "Nein.", caller=caller)

    assert state.slots.get("phone") == caller
    assert state.said_numbers == set()
    assert state.number_question == SAY_NUMBER_GOES_ON


# --- Digits that answer something else ---


@pytest.mark.parametrize(
    "question",
    [
        "Für wie viele Personen darf ich reservieren?",
        "Um wie viel Uhr möchten Sie kommen?",
        "Welche Nummer hat das Gericht auf der Karte?",
        "Ihre Telefonnummer fängt mit 0721 an. Für wie viele Personen?",
    ],
)
@pytest.mark.parametrize("answer", ["4", "19", "5551234", "vier"])
def test_the_answer_to_another_question_is_not_joined(question, answer):
    state = call("0721")
    guards.note_said(state, question)

    note_guest_details(state, answer)

    assert "phone" not in state.slots
    assert state.phone_begun is None and state.number_question is None


@pytest.mark.parametrize(
    "answer",
    ["Für 4 Personen", "Um 19 Uhr", "19:30", "Die 23", "Und noch die 23 bitte."],
)
def test_digits_next_to_something_else_are_not_joined(answer):
    state = call("0721", answer, "5551234")

    assert "phone" not in state.slots and state.said_numbers == set()


@pytest.mark.parametrize(
    "sentence",
    [
        "0900 Uhr",
        "Am 07.10.",
        "0721 und für 4 Personen",
        "0721, 4",
        "0721, 5551234",
        "0171 2345678-19",
        "Die 07",
        "Die Nummer 23 und ein Wasser 0,75.",
        "Eine Cola 0,33",
        "5551234",
        "Um 19 Uhr",
    ],
)
def test_what_begins_like_no_number_is_no_first_piece(sentence):
    state = call(sentence)

    assert state.phone_begun is None and state.number_question is None


def test_digits_nobody_asked_for_are_no_first_piece():
    assert call("Müller, 0721", ask="Auf welchen Namen?").phone_begun is None


def test_a_postal_code_of_a_delivery_is_no_first_piece():
    state = call(ask="Ihre Telefonnummer habe ich. Wie ist Ihre Postleitzahl?")
    state.intent = "delivery"

    note_guest_details(state, "01234")

    assert state.phone_begun is None


# --- A corrected number replaces the old one ---


@pytest.mark.parametrize(
    "pieces",
    [
        ["0721", "Nein, 0171 2345678"],
        ["0721 555", "0171 2345678"],
        ["0721 5551", "Nein, meine Nummer ist 0171 2345678"],
        ["0721", "Nein, meine Nummer ist 0171", "2345", "678"],
        ["0721", "Nein, 0171", "2345678"],
        # The guest begins again.
        ["0171", "0171", "2345678"],
        ["0171", "0171 234", "5678"],
        ["0171 234", "0171", "2345678"],
        ["+49 171", "0171 234", "5678"],
        ["+49 721 555", "0171 2345678"],
    ],
)
def test_a_number_said_anew_is_not_appended(pieces):
    state = call(*pieces)
    if state.number_question == SAY_NUMBER_WHOLE:
        say(state, "Ja.")

    assert state.said_numbers == {"+491712345678"}
    assert state.slots["phone"] == "+491712345678"


# --- The turn the model reads ---


def in_loop(session, *says, caller=None, ask=ASK, clock=lambda: 0.0):
    """A call in the loop, the model answering with these sentences."""
    state = initial_state(uuid.uuid4(), uuid.uuid4(), caller_id=caller)
    guards.note_said(state, ask)
    llm = FakeLLM([LLMTurn(say=sentence) for sentence in says])
    loop = ConversationLoop(session, llm, "system", now=NOW, clock=clock)
    return state, llm, loop


def test_the_model_reads_the_cut_turn_as_one_sentence(session):
    """Asked once, with all the guest said and in answer to what they had heard
    before the first piece: the party size is not lost behind the number."""
    state, llm, loop = in_loop(
        session, "Danke.", ask="Für wie viele Personen darf ich reservieren?"
    )

    pieces = ["Für vier, meine Nummer ist 0721.", "555", "1234."]
    says = [loop.run_turn(state, piece).say for piece in pieces]

    assert says == [[SAY_NUMBER_GOES_ON], [SAY_NUMBER_NEXT], ["Danke."]]
    (asked,) = llm.calls
    assert asked[2] == "Für vier, meine Nummer ist 0721 555 1234"
    assert asked[1]["last_say"] == "Für wie viele Personen darf ich reservieren?"
    assert asked[1]["slots"]["phone"] == "+497215551234"
    assert state.held_turn is None and 4 in state.said_counts


def test_the_answers_about_the_number_do_not_reach_the_model(session):
    """Next to the older `last_say` a "Ja." would confirm what that one asked."""
    read_back = "Ein Tisch für vier. Passt das so?"
    state, llm, loop = in_loop(session, "Danke.", caller=CALLER, ask=read_back)

    for turn in ("Meine Nummer ist 07221 555.", "Nein.", "1234"):
        loop.run_turn(state, turn)
    assert llm.calls[0][2] == "Meine Nummer ist 07221 555 1234"
    assert llm.calls[0][1]["last_say"] == read_back

    state, llm, loop = in_loop(session, "Danke.", caller=CALLER, ask=read_back)
    for turn in ("Meine Nummer ist 07221 5551.", "Ja, das ist die ganze Nummer."):
        loop.run_turn(state, turn)
    assert llm.calls[0][2] == "Meine Nummer ist 07221 5551."


def test_what_the_core_answers_itself_it_reads_in_the_last_turn_alone(session):
    """ "Sind Sie ein Mensch?" asks nothing else, whatever was held before it, and
    the held turn still reaches the model behind it."""
    state, llm, loop = in_loop(session, "Um wie viel Uhr?")
    loop.run_turn(state, "Für vier, meine Nummer ist 0721.")

    assert loop.run_turn(state, "Sind Sie ein Mensch?").say == [SAY_HUMAN_ANSWER]
    assert llm.calls == []
    loop.run_turn(state, "Nein, schon gut.")

    said = "Für vier, meine Nummer ist 0721. Nein, schon gut."
    assert llm.calls[0][2] == said


def test_a_known_caller_is_asked_for_the_rest_too(session):
    """With the caller ID in the state the model has nothing to ask: it read the
    table back under that number, and the rest came to nothing."""
    state, llm, loop = in_loop(session, "Danke.", caller=CALLER, ask="Guten Tag.")

    loop.run_turn(state, "Meine Nummer ist 0171.")
    assert llm.calls == [] and state.slots["phone"] == CALLER
    loop.run_turn(state, "23456789")

    assert state.slots["phone"] == "+4917123456789"


def test_a_guest_who_says_something_else_gets_an_answer_to_all_of_it(session):
    state, llm, loop = in_loop(session, "Ja, hinter dem Haus.")

    loop.run_turn(state, "Meine Nummer ist 0721.")
    result = loop.run_turn(state, "Haben Sie Parkplätze?")

    assert result.say == ["Ja, hinter dem Haus."]
    assert llm.calls[0][2] == "Meine Nummer ist 0721. Haben Sie Parkplätze?"
    assert "phone" not in state.slots and state.phone_begun is None


def outages(loop):
    """The handovers of the loop, without the team's side of them."""
    taken = []

    def handed_over(state, *args, **kwargs):
        taken.append((args, kwargs, dict(state.slots)))
        return TurnResult(state=state, say=["Team."], ended=True)

    loop._handoff = loop._outage = handed_over  # type: ignore[method-assign]
    return taken


@pytest.mark.parametrize("caller", [None, CALLER])
def test_the_wish_for_a_person_goes_first_and_the_number_with_it(session, caller):
    """A short number is on the card at once, as it was before the core asked about
    it, in the same turn and behind its question."""
    wish = "Ich möchte mit einem Menschen sprechen"
    for turns in (
        [f"{wish}, meine Nummer ist 07221 5551."],
        ["Meine Nummer ist 07221 5551.", f"{wish}."],
    ):
        state, llm, loop = in_loop(session, caller=caller)
        taken = outages(loop)
        for turn in turns:
            loop.run_turn(state, turn)

        assert llm.calls == []
        assert [slots["phone"] for *_, slots in taken] == ["+4972215551"]


def test_a_short_number_survives_a_turn_that_goes_to_the_team(session):
    """Also when the guest goes on before the question about it was heard: the
    number is dropped only where the core asks for it anew."""
    state, _, loop = in_loop(session, caller=CALLER)
    taken = outages(loop)
    loop.run_turn(state, "Meine Nummer ist 07221 5551.")
    guards.note_unheard(state, SAY_NUMBER_WHOLE)

    loop.run_turn(state, "Ich möchte bitte mit einem Menschen sprechen.")

    assert [slots["phone"] for *_, slots in taken] == ["+4972215551"]


def test_an_allergy_is_not_kept_waiting(session):
    state, llm, loop = in_loop(session, "Das gebe ich der Küche weiter.")

    loop.run_turn(state, "Ich habe eine Erdnussallergie, meine Nummer ist 0721.")

    assert len(llm.calls) == 1 and state.allergy_said
    assert state.number_question is None


def test_the_greeting_is_not_skipped(session):
    state, _, loop = in_loop(session, "Guten Tag, hier ist der KI-Assistent.")
    state.greeted = False

    result = loop.run_turn(state, "Meine Nummer ist 0721.")

    assert result.say == ["Guten Tag, hier ist der KI-Assistent."]


def test_a_guest_who_takes_the_agent_for_a_person_hears_the_truth_first(session):
    state, _, loop = in_loop(session)

    result = loop.run_turn(state, "Junge Frau, meine Nummer ist 0721.")

    assert result.say == [SAY_NOT_A_PERSON, SAY_NUMBER_GOES_ON]


@pytest.mark.parametrize(
    ("turns", "most"),
    [
        (["0721"], UNHEARD_TURNS + 1),  # a line that repeats one piece
        (["0171", "23", "055"], UNHEARD_TURNS),  # a rhythm the core cannot join
        (["030 555", "1234", "von von von"], UNHEARD_TURNS + 1),
        (["0721", "Weißt du das?"], UNHEARD_TURNS),
        # Each round gives a number and takes it back.
        (["07221 555", "Nein."], UNHEARD_TURNS + 1),
    ],
)
def test_a_guest_who_gets_no_further_reaches_the_team(session, turns, most):
    """As without the core's questions: the turns of the ladder's budget."""
    state, _, loop = in_loop(session, *["Wie ist Ihre Telefonnummer?"] * 9)
    taken = outages(loop)

    for at in range(most):
        if loop.run_turn(state, turns[at % len(turns)]).ended:
            break

    assert len(taken) == 1


def test_a_slow_dictation_is_not_held_against_the_guest(session):
    """More pieces than the budget has turns, and an answer that is none: the
    number is asked for anew."""
    state, _, loop = in_loop(session, "Danke.")
    taken = outages(loop)

    for piece in ["0721", *"5551234", "Moment.", "0721 5551234"]:
        loop.run_turn(state, piece)

    assert taken == [] and state.slots["phone"] == "+497215551234"


def test_a_short_number_behind_side_questions_is_progress(session):
    """A number not heard before starts the count anew, as on any other detail."""
    state, _, loop = in_loop(session, *["Ja."] * UNHEARD_TURNS)
    taken = outages(loop)
    for _ in range(UNHEARD_TURNS - 1):
        loop.run_turn(state, "Haben Sie Parkplätze?")

    loop.run_turn(state, "Meine Nummer ist 07221 5551.")
    loop.run_turn(state, "Ja.")

    assert taken == []


def test_a_call_past_its_limit_ends_with_the_team_on_a_piece_too(session):
    ticks = iter([0.0])
    state, llm, loop = in_loop(session, clock=lambda: next(ticks, 10_000.0))
    taken = outages(loop)

    loop.run_turn(state, "0721")

    assert len(taken) == 1 and llm.calls == []


# --- The number for the callback ---


def callback_call(session):
    state, _, loop = in_loop(session)
    state.callback_waits = "Frage"
    return state, loop, outages(loop)


def test_the_number_for_the_callback_is_joined_too(session):
    state, loop, cards = callback_call(session)
    state.callback_asks = CALLBACK_NUMBER_ASKS  # a piece costs none of the tries

    assert loop.run_turn(state, "030 555").say == [SAY_NUMBER_GOES_ON]
    assert loop.run_turn(state, "1234").say == [SAY_NUMBER_WHOLE]
    assert cards == []
    loop.run_turn(state, "Ja, das war's.")

    assert [slots["phone"] for *_, slots in cards] == ["+49305551234"]


def test_a_whole_number_makes_the_callback_at_once(session):
    """The guest may hang up behind it: nothing is asked first."""
    state, loop, cards = callback_call(session)

    loop.run_turn(state, "07221 5551")

    assert [slots["phone"] for *_, slots in cards] == ["+4972215551"]


def test_a_no_costs_no_try_of_the_callback_question(session):
    state, loop, cards = callback_call(session)
    state.callback_asks = CALLBACK_NUMBER_ASKS

    for turn in ("030 555.", "1234.", "Nein."):
        assert not loop.run_turn(state, turn).ended
    loop.run_turn(state, "56")

    assert [slots["phone"] for *_, slots in cards] == ["+4930555123456"]


def test_the_question_for_the_callback_number_ends(session):
    state, loop, cards = callback_call(session)

    turns = [loop.run_turn(state, "0721").ended for _ in range(4)]

    assert turns == [False, False, False, True] and len(cards) == 1
