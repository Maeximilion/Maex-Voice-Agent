"""A phone number the ear cuts into several turns (#1104 L4, 19.12.2026): the
core puts the pieces together, and only where they can be nothing else."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.agent import guards
from api.agent.guest_details import SAY_NUMBER_GOES_ON, SAY_NUMBER_WHOLE
from api.agent.llm import FakeLLM, LLMTurn
from api.agent.loop import CALLBACK_NUMBER_ASKS, ConversationLoop
from api.agent.state import initial_state, note_guest_details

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
    answered as the loop answers a piece."""
    state = initial_state(uuid.uuid4(), uuid.uuid4(), caller_id=caller)
    guards.note_said(state, ask)
    for sentence in sentences:
        note_guest_details(state, sentence)
        if (question := state.number_question) is not None:
            guards.note_said(state, question)
    return state


def in_loop(session, *says):
    """A call in the loop, the model answering with these sentences."""
    state = initial_state(uuid.uuid4(), uuid.uuid4())
    guards.note_said(state, ASK)
    llm = FakeLLM([LLMTurn(say=say) for say in says])
    loop = ConversationLoop(session, llm, "system", now=NOW, clock=lambda: 0.0)
    return state, llm, loop


# --- Pieces that follow each other are one number ---


@pytest.mark.parametrize(
    ("pieces", "number"),
    [
        (["Meine Nummer ist 0721.", "5551234."], "+497215551234"),
        (["0721.", "555.", "1234."], "+497215551234"),
        (["0721", "und dann 555 1234, bitte"], "+497215551234"),
        (["0721", "Ja, 5551234"], "+497215551234"),
        (["Null sieben zwei eins", "fünf fünf fünf eins zwei drei vier"], None),
        (["+49 721", "5551234"], "+497215551234"),
        (["0049 721", "5551234"], "+497215551234"),
        # A first piece as long as a short number.
        (["07221 555", "1234"], "+4972215551234"),
        (["0721 5551", "234"], "+497215551234"),
        (["0151 1234", "5678"], "+4915112345678"),
        # The French number is whole at its nine digits.
        (["0033 6 12 34", "56 78"], "+33612345678"),
    ],
)
def test_pieces_are_joined_in_the_order_they_were_said(pieces, number):
    state = call(*pieces)

    assert state.slots["phone"] == (number or "+497215551234")
    assert state.said_numbers == {state.slots["phone"]}
    assert state.phone_begun is None


def test_a_piece_is_no_number_of_guests():
    assert not call("0721", "55512", "4").said_counts & {4, 55512}


# --- Never an incomplete number ---


@pytest.mark.parametrize(
    "pieces", [["0721"], ["0721", "555"], ["0171", "234"], ["07221 5"]]
)
def test_a_number_that_is_not_whole_is_not_kept(pieces):
    state = call(*pieces)

    assert "phone" not in state.slots and state.said_numbers == set()
    assert state.number_question == SAY_NUMBER_GOES_ON


@pytest.mark.parametrize(
    "pieces",
    [
        ["030 555", "1234"],  # whole as it is, or the first half of "... 56"
        ["07221", "55512"],
        ["0176 123", "4567"],  # a mobile number has ten or eleven digits
        ["0721 5551"],
        ["07221 555"],
        # Two groups: the second may be something else.
        ["0721 55", "5123, 4"],
    ],
)
def test_where_the_number_may_go_on_the_core_asks(pieces):
    state = call(*pieces)

    assert "phone" not in state.slots and state.said_numbers == set()
    assert state.number_question == SAY_NUMBER_WHOLE


def test_the_yes_to_the_question_takes_the_number():
    state = call("030 555", "1234", "Ja, genau.")

    assert state.slots["phone"] == "+49305551234"


def test_a_no_to_the_question_waits_for_the_rest():
    state = call("030 555", "1234", "Nein.")
    assert "phone" not in state.slots
    assert state.number_question == SAY_NUMBER_GOES_ON

    note_guest_details(state, "56")
    assert state.slots["phone"] == "+4930555123456"


def test_a_yes_to_a_question_not_heard_takes_nothing():
    state = call("030 555", "1234")
    guards.note_unheard(state, SAY_NUMBER_WHOLE)

    note_guest_details(state, "Ja.")

    assert "phone" not in state.slots


def test_a_piece_said_before_the_question_was_heard_is_joined():
    """The ear cuts at half a second: the next piece is on its way before the
    core has said a word."""
    state = call("0721")
    guards.note_unheard(state, SAY_NUMBER_GOES_ON)

    note_guest_details(state, "5551234")

    assert state.slots["phone"] == "+497215551234"


@pytest.mark.parametrize("pieces", [["0721 555", "123456789"], ["0171 2345", "678901"]])
def test_more_digits_than_a_number_has_are_none(pieces):
    state = call(*pieces)

    assert "phone" not in state.slots and state.phone_begun is None


# --- Digits that answer something else ---


@pytest.mark.parametrize(
    "say",
    [
        "Für wie viele Personen darf ich reservieren?",
        "Um wie viel Uhr möchten Sie kommen?",
        "Welche Nummer hat das Gericht auf der Karte?",
        # Names the number and asks for something else.
        "Ihre Telefonnummer fängt mit 0721 an. Für wie viele Personen?",
    ],
)
@pytest.mark.parametrize("answer", ["4", "19", "5551234", "vier"])
def test_the_answer_to_another_question_is_not_joined(say, answer):
    state = call("0721")
    guards.note_said(state, say)

    note_guest_details(state, answer)

    assert "phone" not in state.slots
    assert state.phone_begun is None


@pytest.mark.parametrize(
    "answer",
    [
        "Für 4 Personen",
        "Um 19 Uhr",
        "19:30",
        "Die 23",
        "Moment, ich schaue nach.",
        "Nein, 5551234",
        "Ist das 5551234?",
    ],
)
def test_a_turn_that_is_more_than_digits_is_not_joined(answer):
    state = call("0721", answer, "5551234")

    assert "phone" not in state.slots and state.said_numbers == set()


@pytest.mark.parametrize(
    "sentence",
    [
        "0900 Uhr",
        "Am 07.10.",
        "0721 und für 4 Personen",
        "0721, 4",
        "Die 07",
        "5551234",
        "Um 19 Uhr",
    ],
)
def test_what_begins_like_no_number_is_no_first_piece(sentence):
    assert call(sentence).phone_begun is None


@pytest.mark.parametrize("answer", ["01234", "09721555"])
def test_a_postal_code_behind_a_word_about_the_number_is_no_first_piece(answer):
    state = call(answer, ask="Ihre Telefonnummer habe ich. Wie ist Ihre Postleitzahl?")

    assert state.phone_begun is None


def test_a_question_next_to_another_sentence_takes_the_yes():
    state = call("030 555")
    note_guest_details(state, "1234")
    guards.note_said(state, f"Vielen Dank. {SAY_NUMBER_WHOLE}")

    note_guest_details(state, "Ja.")

    assert state.slots["phone"] == "+49305551234"


def test_digits_nobody_asked_for_are_no_first_piece():
    assert call("Müller, 0721", ask="Auf welchen Namen?").phone_begun is None


# --- A corrected number replaces the old one ---


@pytest.mark.parametrize(
    "pieces",
    [
        ["0721", "Nein, 0171 2345678"],
        ["0721 555", "0171 2345678"],
        ["0721", "Nein, meine Nummer ist 0171", "2345", "678"],
        # The agent's question heard, the guest begins again.
        ["0171", "0171", "2345678"],
        ["0171", "0171 234", "5678"],
    ],
)
def test_a_number_said_anew_is_not_appended(pieces):
    state = call(*pieces)
    if state.number_question == SAY_NUMBER_WHOLE:
        note_guest_details(state, "Ja.")

    assert state.said_numbers == {"+491712345678"}


def test_a_piece_with_a_zero_in_front_is_not_guessed():
    """The rest of the number, or another number: the core asks anew, and what
    comes behind it is joined to neither."""
    state = call("0721 5", "0123")
    assert state.phone_begun is None and state.number_question is None

    note_guest_details(state, "4567")

    assert "phone" not in state.slots


def test_a_number_in_pieces_replaces_the_one_the_guest_calls_from():
    state = call("Meine Nummer ist 0171", caller=CALLER, ask="Guten Tag.")
    assert state.slots["phone"] == CALLER

    note_guest_details(state, "2345")
    guards.note_said(state, state.number_question)
    note_guest_details(state, "6789")

    assert state.slots["phone"] == "+4917123456789"


# --- What the guest hears ---


def test_a_piece_alone_is_answered_by_the_core(session):
    state, llm, loop = in_loop(session, "Danke.")

    assert loop.run_turn(state, "0721.").say == [SAY_NUMBER_GOES_ON]
    assert loop.run_turn(state, "555").say == [SAY_NUMBER_GOES_ON]
    assert llm.calls == []
    assert loop.run_turn(state, "1234").say == ["Danke."]
    assert state.slots["phone"] == "+497215551234"


def test_a_no_is_answered_by_the_core(session):
    state, llm, loop = in_loop(session)

    assert loop.run_turn(state, "07221 555").say == [SAY_NUMBER_WHOLE]
    assert loop.run_turn(state, "Nein.").say == [SAY_NUMBER_GOES_ON]
    assert llm.calls == []


@pytest.mark.parametrize(
    ("say", "heard"),
    [
        (
            "Vielen Dank. Habe ich das richtig verstanden: 0721?",
            f"Vielen Dank. {SAY_NUMBER_GOES_ON}",
        ),
        ("Wie lautet Ihre Telefonnummer?", SAY_NUMBER_GOES_ON),
        (f"Ein Tisch ist frei. {ASK}", f"Ein Tisch ist frei. {SAY_NUMBER_GOES_ON}"),
    ],
)
def test_the_models_question_about_a_piece_becomes_the_cores(session, say, heard):
    state, llm, loop = in_loop(session, say)

    result = loop.run_turn(state, "Meine Nummer ist 0721.")

    assert len(llm.calls) == 1
    assert result.say == [heard]
    assert state.last_said == heard
    assert state.phone_begun == "0721"


def test_another_question_of_the_model_stands_and_ends_the_number(session):
    say = "Um 19 Uhr ist leider nichts frei. Passt Ihnen 20 Uhr?"
    state, _, loop = in_loop(session, say)

    result = loop.run_turn(state, "Meine Nummer ist 0721.")

    assert result.say == [say]
    assert state.phone_begun is None


def test_a_call_past_its_limit_ends_with_the_team_on_a_piece_too(session):
    state, _, _ = in_loop(session)
    ticks = iter([0.0])
    loop = ConversationLoop(
        session, FakeLLM([]), "system", now=NOW, clock=lambda: next(ticks, 10_000.0)
    )
    outage = []
    loop._outage = lambda *args: outage.append(args)  # type: ignore[assignment, method-assign]

    loop.run_turn(state, "0721")

    assert len(outage) == 1


def test_the_number_for_the_callback_is_joined_too(session):
    """The question for the number to call back (L17) is the core's own: a
    piece costs none of its tries."""
    state, _, loop = in_loop(session)
    state.callback_waits, state.callback_asks = "Frage", CALLBACK_NUMBER_ASKS
    cards = []
    loop._handoff = lambda *args, **kwargs: cards.append(args)  # type: ignore[assignment, method-assign]

    assert loop.run_turn(state, "07221 555").say == [SAY_NUMBER_WHOLE]
    assert loop.run_turn(state, "Nein").say == [SAY_NUMBER_GOES_ON]
    loop.run_turn(state, "1234")

    assert len(cards) == 1 and state.slots["phone"] == "+4972215551234"
