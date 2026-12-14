"""A complaint is resolved by a fixed rule from the database (T-10.11, D19).

The core matches the guest's sentence against the tenant's active rules, the
model never decides a remedy, and an empty catalogue, no match or any doubt
leave the handover as it was. The rule rows here are invented for these tests
and stay here: the catalogue is Maxi's, and nothing seeds one. Caller sentences
in German: the matching reads German.
"""

import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from api.agent.guards import SAY_ASK_ALLERGY, note_said
from api.agent.llm import FakeLLM, LLMTurn, ToolCall
from api.agent.loop import (
    SAY_ESCALATION,
    SAY_NOT_A_PERSON,
    SUMMARY_NOTE_TO_CLEAR,
    UNHEARD_TURNS,
    ConversationLoop,
)
from api.agent.recording import SAY_WHAT_CAN_I_DO
from api.agent.state import ConversationState
from api.domain.callbacks import matching_rule, remedy_order
from api.domain.callbacks.complaint_rules import ACTION_REMEDY_BOOKED
from api.domain.callbacks.create import SAY_NOTED
from api.models import (
    AuditLog,
    Call,
    Callback,
    ComplaintRule,
    ConsentLog,
    Order,
    Recording,
)
from scripts.seed import seed
from sim.session import SimCall, resolve_tenant

BERLIN = ZoneInfo("Europe/Berlin")
DAY = date(2026, 9, 15)
OPEN_NOW = datetime(2026, 9, 15, 18, 0, tzinfo=BERLIN)  # the team answers
CLOSED = datetime(2026, 9, 15, 8, 0, tzinfo=BERLIN)  # nobody answers
CALLER = "+4972215551234"
# Invented for these tests, no rule of any restaurant.
OFFER = "Testangebot, möchten Sie das?"
GRANTED = "Testzusage."
COMPLAINT = "Ich bin unzufrieden, das Essen war kalt."
# The caller's order the complaint is about, an hour before the earliest call.
ORDERED = CLOSED - timedelta(hours=1)


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session):
    return uuid.UUID(
        seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin").tenant_id
    )


def _call(session, tenant_id) -> uuid.UUID:
    call = Call(
        tenant_id=tenant_id,
        external_session_id=uuid.uuid4().hex,
        started_at=OPEN_NOW,
        delete_after=DAY,
    )
    session.add(call)
    session.commit()
    return call.id


def _state(session, tenant_id, **fields) -> ConversationState:
    return ConversationState(
        call_id=_call(session, tenant_id),
        tenant_id=tenant_id,
        caller_phone=CALLER,
        slots={"phone": CALLER},
        **fields,
    )


def ordered(
    session, tenant_id, *, phone=CALLER, at=ORDERED, status="confirmed", own=True
) -> Order:
    """An order of an earlier call of the line, the one a remedy can be for.
    `own` False: the order was booked under a number said in that call."""
    order = Order(
        tenant_id=tenant_id,
        call_id=_call(session, tenant_id),
        type="pickup",
        status=status,
        phone=phone,
        customer_name="Mueller",
        items_total_cents=1000,
        total_cents=1000,
        idempotency_key=uuid.uuid4().hex,
        pickup_code="A17",
        created_at=at,
        booked_on_own_line=own,
    )
    session.add(order)
    session.commit()
    return order


@pytest.fixture
def state(session, tenant_id):
    """A caller with an order of the last hours: a rule may be offered."""
    ordered(session, tenant_id)
    return _state(session, tenant_id)


def rule(session, tenant_id, **fields) -> ComplaintRule:
    row = ComplaintRule(
        tenant_id=tenant_id,
        **{
            "name": "Testregel",
            "phrases": ["kalt"],
            "remedy_cents": 345,
            "offer_say": OFFER,
            "granted_say": GRANTED,
            "active": True,
        }
        | fields,
    )
    session.add(row)
    session.commit()
    return row


def loop(session, turns=(), now=OPEN_NOW) -> ConversationLoop:
    return ConversationLoop(session, FakeLLM(list(turns)), "system", now=now)


def booked(session) -> list[AuditLog]:
    return list(
        session.scalars(
            select(AuditLog).where(AuditLog.action == ACTION_REMEDY_BOOKED)
        ).all()
    )


def cards(session, state) -> list[Callback]:
    return list(
        session.scalars(select(Callback).where(Callback.call_id == state.call_id)).all()
    )


def assert_went_to_the_team(result, session, state):
    assert result.ended is True
    assert state.stage == "transferred"
    assert state.remedy_offer is None
    assert session.get(Call, state.call_id).transfer_reason == "complaint"
    assert booked(session) == []


# -- an empty catalogue changes nothing -------------------------------------------


def test_nothing_seeds_a_rule(session, tenant_id):
    assert session.scalar(select(func.count()).select_from(ComplaintRule)) == 0


def test_with_an_empty_catalogue_the_team_takes_the_complaint(session, state):
    agent = loop(session)  # no model turn prepared: it is not asked

    result = agent.run_turn(state, COMPLAINT)

    assert result.say == [SAY_ESCALATION]
    assert_went_to_the_team(result, session, state)
    assert state.handoff_summary == (
        f"Kunde hat sich beschwert. Kunde sagte: {COMPLAINT}"
    )


def test_with_an_empty_catalogue_nobody_answering_leaves_a_callback(session, state):
    result = loop(session, now=CLOSED).run_turn(state, COMPLAINT)

    assert result.ended is True
    assert result.say == [SAY_NOTED]
    card = cards(session, state)[0]
    assert card.reason == "complaint"
    assert card.phone == CALLER
    assert card.summary == f"Kunde hat sich beschwert. Kunde sagte: {COMPLAINT}"


def test_with_an_empty_catalogue_the_models_handover_goes_through(session, state):
    call = ToolCall(name="transfer_to_team", args={"reason": "complaint"})
    result = loop(session, [LLMTurn(tool_call=call)]).run_turn(
        state, "Das Essen war gestern kalt."
    )

    assert_went_to_the_team(result, session, state)


# -- the normal case --------------------------------------------------------------


def test_a_matching_rule_is_offered_in_its_own_words_and_books_nothing_yet(
    session, tenant_id, state
):
    row = rule(session, tenant_id)
    agent = loop(session)  # no model turn prepared: it is not asked

    result = agent.run_turn(state, COMPLAINT)

    assert result.say == [OFFER]
    assert result.ended is False
    assert state.remedy_offer.rule_id == row.id
    assert state.stage == "start"
    assert session.get(Call, state.call_id).transfer_reason is None
    assert cards(session, state) == []
    assert booked(session) == []


# -- #888 S8: a remedy only for an order of the calling line ---------------------


@pytest.mark.parametrize(
    "order",
    [
        None,
        {"at": OPEN_NOW - timedelta(hours=25)},
        {"status": "draft"},
        {"status": "cancelled"},
        {"phone": "+4972215559999"},
        {"own": False},
    ],
    ids=[
        "no order",
        "older than a day",
        "a draft",
        "cancelled",
        "another line",
        "booked under a said number",
    ],
)
def test_without_a_recent_order_of_the_line_the_team_takes_the_complaint(
    session, tenant_id, order
):
    """#888 S8: a rule books money for whoever says its words. It is offered
    only to a caller whose line placed an order in the last day; any other
    complaint goes to the team, as with an empty catalogue."""
    rule(session, tenant_id)
    if order is not None:
        ordered(session, tenant_id, **order)
    state = _state(session, tenant_id)

    result = loop(session).run_turn(state, COMPLAINT)

    assert result.say != [OFFER]
    assert_went_to_the_team(result, session, state)
    assert booked(session) == []


@pytest.mark.parametrize("status", ["approved", "handed_over"])
def test_an_order_taken_on_or_handed_over_still_earns_the_offer(
    session, tenant_id, status
):
    """The kitchen took the order or the guest has it: it still stands, and a
    complaint about it is the common case."""
    rule(session, tenant_id)
    ordered(session, tenant_id, status=status)
    state = _state(session, tenant_id)

    result = loop(session).run_turn(state, COMPLAINT)

    assert result.say == [OFFER]


def test_a_number_said_in_the_call_earns_no_remedy(session, tenant_id):
    """Only the caller ID ties a call to an order: a number the guest says
    can be anyone's."""
    rule(session, tenant_id)
    ordered(session, tenant_id)
    state = _state(session, tenant_id)
    state.caller_phone = None

    result = loop(session).run_turn(state, COMPLAINT)

    assert result.say != [OFFER]
    assert_went_to_the_team(result, session, state)


def test_a_callback_number_other_than_the_line_earns_no_remedy(session, tenant_id):
    """The card's callback number is the slot, the order is the caller ID's:
    when the guest gave another number, the two would not match on the card,
    so the team takes the complaint."""
    rule(session, tenant_id)
    ordered(session, tenant_id)
    state = _state(session, tenant_id)
    state.slots["phone"] = "+4972215559999"

    result = loop(session).run_turn(state, COMPLAINT)

    assert result.say != [OFFER] and state.remedy_offer is None
    assert booked(session) == []


def test_an_order_gets_one_remedy(session, tenant_id, state):
    """A yes books the rule for the caller's order, and the audit row and the
    card say which; a second complaint about the same order goes to the team."""
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)
    agent.run_turn(state, "Ja")

    [row] = booked(session)
    order = session.scalars(select(Order).where(Order.phone == CALLER)).one()
    assert row.payload is not None and row.payload["order_id"] == str(order.id)
    assert (
        "Betrifft die letzte Bestellung der Nummer: Bestellung zur Abholung, Name Mueller, Code A17."
        in cards(session, state)[0].summary
    )

    again = _state(session, tenant_id)
    result = loop(session).run_turn(again, COMPLAINT)
    assert result.say != [OFFER] and result.ended
    assert again.stage == "transferred" and again.remedy_offer is None
    assert len(booked(session)) == 1


def test_a_remedied_order_leaves_no_older_order_to_remedy(session, tenant_id, state):
    """The complaint is about the line's newest order: once that one is
    remedied, an older order of the same day earns no second remedy."""
    ordered(session, tenant_id, at=ORDERED - timedelta(hours=2))
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)
    agent.run_turn(state, "Ja")

    again = _state(session, tenant_id)
    result = loop(session).run_turn(again, COMPLAINT)

    assert result.say != [OFFER] and again.remedy_offer is None
    assert len(booked(session)) == 1


@pytest.mark.parametrize("answer", ["Nein, das reicht mir nicht.", None])
def test_an_order_gets_one_offer_whatever_the_answer(session, tenant_id, state, answer):
    """A guest who declines the offer or hangs up on it is the team's, with a
    card: a second call about the same order is not offered the rule again,
    or the team's own answer and the rule could both be paid."""
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)
    session.rollback()  # the offer's row is committed when the guest hears it
    if answer is None:
        agent.offer_unanswered(state)
    else:
        agent.run_turn(state, answer)

    again = _state(session, tenant_id)
    result = loop(session).run_turn(again, COMPLAINT)

    assert result.say != [OFFER] and again.remedy_offer is None
    assert booked(session) == []


@pytest.mark.parametrize(
    ("card_before_order", "offered"),
    [(timedelta(0), False), (timedelta(hours=1), True)],
)
def test_a_complaint_the_team_has_on_a_card_earns_no_offer(
    session, tenant_id, card_before_order, offered
):
    """A first complaint about the order went to the team on a card; the team
    may have answered it by hand, so a second call is not offered the rule.
    A card from before the order says nothing about it."""
    rule(session, tenant_id)
    order = ordered(session, tenant_id)
    session.add(
        Callback(
            tenant_id=tenant_id,
            call_id=_call(session, tenant_id),
            phone=CALLER,
            reason="complaint",
            summary="Kunde hat sich beschwert.",
            created_at=order.created_at - card_before_order,
        )
    )
    session.commit()

    again = _state(session, tenant_id)
    result = loop(session).run_turn(again, COMPLAINT)

    assert (result.say == [OFFER]) is offered


def test_without_a_caller_id_there_is_no_order_to_remedy(session, tenant_id):
    ordered(session, tenant_id)

    assert remedy_order(session, tenant_id, None, OPEN_NOW) is None
    assert remedy_order(session, tenant_id, CALLER, OPEN_NOW) is not None


def test_the_model_never_reads_the_offer_in_the_state(session, tenant_id, state):
    rule(session, tenant_id)
    loop(session).run_turn(state, COMPLAINT)

    prompt = state.to_prompt_json()

    assert "remedy_offer" not in prompt
    assert "345" not in str(prompt)


def test_a_yes_books_the_amount_of_the_row_on_a_card_and_ends_the_call(
    session, tenant_id, state
):
    row = rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)

    result = agent.run_turn(state, "Ja, gerne.")

    assert result.say == [GRANTED]
    assert result.ended is True
    assert state.stage == "callback"
    assert state.remedy_offer is None
    card = cards(session, state)[0]
    assert card.reason == "complaint"
    assert card.phone == CALLER
    assert "Testregel" in card.summary
    assert "3 Euro 45" in card.summary
    assert COMPLAINT in card.summary
    entry = booked(session)[0]
    assert entry.tenant_id == state.tenant_id
    assert entry.entity_id == row.id
    order = session.scalars(select(Order).where(Order.phone == CALLER)).one()
    assert entry.payload == {
        "call_id": str(state.call_id),
        "remedy_cents": 345,
        "order_id": str(order.id),
    }


def test_an_offer_counts_as_heard_on_a_line_with_noise(session, tenant_id, state):
    """After turns the core took nothing from, the offer is what it took: the
    guest hears it, not the handover for a line nobody understood."""
    rule(session, tenant_id)
    call = ToolCall(name="transfer_to_team", args={"reason": "complaint"})
    turns = [LLMTurn(say="Wie bitte?")] * (UNHEARD_TURNS - 1)
    agent = loop(session, [*turns, LLMTurn(tool_call=call)])
    for _ in turns:
        agent.run_turn(state, "Rauschen")

    assert agent.run_turn(state, "Das Essen war gestern kalt.").say == [OFFER]


def test_a_complaint_only_the_model_heard_gets_the_same_offer(
    session, tenant_id, state
):
    """No trigger word: the model says it is a complaint, the core decides
    what follows, and the prompt stays as it is."""
    rule(session, tenant_id)
    call = ToolCall(name="transfer_to_team", args={"reason": "complaint"})
    agent = loop(session, [LLMTurn(tool_call=call)])

    result = agent.run_turn(state, "Das Essen war gestern kalt.")

    assert result.say == [OFFER]
    row = session.get(Call, state.call_id)
    assert row.transfer_reason is None
    assert [(c["name"], c["ok"]) for c in row.tool_calls] == [
        ("transfer_to_team", False)
    ]
    assert agent.run_turn(state, "Ja").say == [GRANTED]


def test_a_callback_the_model_chose_for_a_complaint_meets_the_rule_too(
    session, tenant_id, state
):
    rule(session, tenant_id)
    call = ToolCall(
        name="create_callback",
        args={"phone": CALLER, "reason": "complaint", "summary": "Essen kalt"},
    )

    result = loop(session, [LLMTurn(tool_call=call)]).run_turn(
        state, "Das Essen war gestern kalt."
    )

    assert result.say == [OFFER]
    assert cards(session, state) == []


def test_the_model_names_another_reason_and_no_rule_is_read(session, tenant_id, state):
    rule(session, tenant_id)
    call = ToolCall(name="transfer_to_team", args={"reason": "human_requested"})

    result = loop(session, [LLMTurn(tool_call=call)]).run_turn(
        state, "Das Essen war gestern kalt."
    )

    assert result.ended is True
    assert state.stage == "transferred"


def test_a_delivery_named_in_the_complaint_is_no_other_business(
    session, tenant_id, state
):
    """`note_intent` hears a delivery in this very sentence: that is what the
    complaint is about, not a wish the call still has to serve."""
    rule(session, tenant_id)
    call = ToolCall(name="transfer_to_team", args={"reason": "complaint"})

    result = loop(session, [LLMTurn(tool_call=call)]).run_turn(
        state, "Die Lieferung war gestern kalt."
    )

    assert result.say == [OFFER]


# -- anything but the yes ---------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        "Nein.",
        "Nein danke, das reicht mir nicht.",
        "Ja, und noch eine Cola.",
        "Ja, 2 bitte.",
        "Stimmt das so?",
        "Hm, ich weiß nicht.",
        "Moment.",
        # The yes in other words takes no word around it that limits it (#1298).
        "Nicht einverstanden.",
        "Natürlich nicht.",
        "Klar?",
        "Ja klar, aber nur die Hälfte.",
        "Ja, sehr.",
        "Sehr.",
        "Einverstanden, 2 bitte.",
        "Passt schon",
        # No word the check can read: no yes, and no crash (#1298 review).
        "...",
        "♪",
        # A letter the check cannot read is no yes either.
        "Ja, нет",
        "Klar 😡",
    ],
)
def test_anything_but_a_plain_yes_goes_to_the_team(session, tenant_id, state, answer):
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)

    result = agent.run_turn(state, answer)

    assert result.say == [SAY_ESCALATION]
    assert_went_to_the_team(result, session, state)


@pytest.mark.parametrize(
    "answer",
    [
        "Ja",
        "Ja, gerne",
        "Gerne",
        "Genau",
        "Ja bitte",
        "Danke, ja",
        # A clear yes in other words books too (Maxi, 14.12.2026, #1298).
        "Einverstanden",
        "Ja, klar",
        "Ja, natürlich",
        "Ja, sehr gerne",
        "Klar, danke.",
        "Natürlich, gerne.",
        "Sehr gern",
    ],
)
def test_a_plain_yes_books_the_remedy(session, tenant_id, state, answer):
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)

    result = agent.run_turn(state, answer)

    assert result.say == [GRANTED]
    assert len(booked(session)) == 1


# Behind "... Möchten Sie das?" these words decline or say nothing: "Danke,
# passt so." means "no need" (#1248). The read-back's yes (`is_yes`) takes all
# but "Danke" as assent. A sound in front hedges (G0 review #1130 finding 7),
# an article was cut off before its noun: the yes to a dish lets both pass.
DECLINES = [
    "Danke, passt so.",
    "Stimmt so.",
    "Passt so",
    "Danke",
    "Okay",
    "Ach ja",
    "Oh ja",
    "Äh, ja",
    "Ach genau",
    "Ja, die",
    "Ja, das",
]


@pytest.mark.parametrize("answer", DECLINES)
def test_what_closes_a_read_back_books_no_remedy(session, tenant_id, state, answer):
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)

    result = agent.run_turn(state, answer)

    assert result.say == [SAY_ESCALATION]
    assert_went_to_the_team(result, session, state)


@pytest.mark.parametrize("answer", DECLINES)
def test_what_closes_a_read_back_leaves_the_offer_on_the_card(
    session, tenant_id, state, answer
):
    rule(session, tenant_id)
    agent = loop(session, now=CLOSED)
    agent.run_turn(state, COMPLAINT)

    agent.run_turn(state, answer)

    card = cards(session, state)[0]
    assert card.summary.startswith("Kunde hat sich beschwert, Angebot nicht gebucht:")
    assert "Testregel" in card.summary
    assert "3 Euro 45" in card.summary
    assert answer in card.summary
    assert "Gast hat zugestimmt" not in card.summary
    assert booked(session) == []


def test_a_declined_offer_reaches_the_team_with_what_was_offered(
    session, tenant_id, state
):
    rule(session, tenant_id)
    agent = loop(session, now=CLOSED)
    agent.run_turn(state, COMPLAINT)

    result = agent.run_turn(state, "Nein, das reicht mir nicht.")

    assert result.say == [SAY_NOTED]
    assert result.ended is True
    card = cards(session, state)[0]
    assert card.reason == "complaint"
    assert "Testregel" in card.summary
    assert "3 Euro 45" in card.summary
    assert COMPLAINT in card.summary
    assert "das reicht mir nicht" in card.summary
    assert booked(session) == []


def test_an_allergy_named_in_the_answer_stays_off_the_card(session, tenant_id, state):
    rule(session, tenant_id)
    agent = loop(session, now=CLOSED)
    agent.run_turn(state, COMPLAINT)

    agent.run_turn(state, "Nein, ich habe eine Erdnussallergie.")

    summary = cards(session, state)[0].summary
    assert "allergie" not in summary.lower()
    assert "Testregel" in summary
    # Kept for the net like any sentence of the guest: the team asks about the
    # kitchen note when it calls back (#940).
    assert SUMMARY_NOTE_TO_CLEAR in summary
    assert state.allergy_said == ["Nein, ich habe eine Erdnussallergie."]


def test_a_yes_with_an_allergy_marks_the_card(session, tenant_id, state):
    """A yes with more behind it is no yes (`accepts_offer`): the complaint goes to
    the team, and its card tells the team to ask about the kitchen note,
    never which allergy (L13, #940). A plain yes carries no allergy, and an
    offer is made only in a call without one (`_offer_remedy`), so the card
    of a booked rule needs no marker."""
    rule(session, tenant_id)
    agent = loop(session, now=CLOSED)
    agent.run_turn(state, COMPLAINT)

    agent.run_turn(state, "Ja, gerne. Ich habe übrigens eine Erdnussallergie.")

    summary = cards(session, state)[0].summary
    assert summary.count(SUMMARY_NOTE_TO_CLEAR) == 1
    assert "allergie" not in summary.lower()


def test_an_allergy_said_into_the_offer_hands_the_complaint_to_the_team(
    session, tenant_id, state
):
    """#1003: said into the offer, a sentence that may not be interrupted,
    an allergy is its answer all the same: a rule is offered only in a call
    that never spoke of health, so nothing is booked, the complaint goes to
    the team, and its card leads with the kitchen marker, never the allergy
    (L13). The yes said after it answers nothing any more."""
    rule(session, tenant_id)
    agent = loop(session, now=CLOSED)
    agent.run_turn(state, COMPLAINT)
    said = "Ich habe übrigens eine Erdnussallergie."

    assert agent.heard_over(state, said) is True
    agent.run_turn(state, said)

    assert booked(session) == []
    summary = cards(session, state)[0].summary
    assert summary.startswith(SUMMARY_NOTE_TO_CLEAR)
    assert "allergie" not in summary.lower()
    # What the guest complained about stays on the card, only the allergy goes.
    assert COMPLAINT in summary
    assert state.remedy_offer is None


def test_an_allergy_said_into_the_farewell_marks_the_open_offer_card(
    session, tenant_id, state
):
    """#1003: the call ends on the offer, and the guest names an allergy into
    its last sentence. No turn any more, but the core keeps it, so the card
    written when the call closes leads with the kitchen marker (L13)."""
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)

    said = "Ich habe übrigens eine Erdnussallergie."
    assert agent.heard_over(state, said, ending=True) is False
    agent.offer_unanswered(state)

    summary = cards(session, state)[0].summary
    assert summary.startswith(SUMMARY_NOTE_TO_CLEAR)
    assert "allergie" not in summary.lower()


def test_an_answer_to_the_allergy_question_said_into_it_is_kept(session, state):
    """#1003: the core's question about the allergy may be protected (a dish
    was found in its turn). "Gegen Erdnüsse." said into it names no health
    word, yet it answers the question and is kept as the core keeps it in a
    turn; a bare "Nein" said into it takes nothing back."""
    agent = loop(session)
    state.allergy_said = ["Ich habe eine Allergie."]
    note_said(state, SAY_ASK_ALLERGY)

    assert agent.heard_over(state, "Nein.") is False
    assert state.allergy_said == ["Ich habe eine Allergie."]
    assert agent.heard_over(state, "Gegen Erdnüsse.") is False
    assert state.allergy_said[-1] == "Gegen Erdnüsse."


def test_a_yes_to_another_sentence_books_nothing(session, tenant_id, state):
    """The phone line's "Sind Sie noch da?": a "Ja" answers that one."""
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)
    note_said(state, "Sind Sie noch da?")

    result = agent.run_turn(state, "Ja.")

    assert_went_to_the_team(result, session, state)


def test_the_truthful_answer_comes_first_in_the_answer_turn(session, tenant_id, state):
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)

    result = agent.run_turn(state, "Sind Sie ein Mensch?")

    assert result.say[0] == SAY_NOT_A_PERSON
    assert_went_to_the_team(result, session, state)


def test_addressed_as_a_person_in_the_answer_turn_hears_the_truth_first(
    session, tenant_id, state
):
    """Codex PR #643: the answer to an offer leaves the turn before its own
    check for a guest who takes the agent for a person (#638)."""
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)

    result = agent.run_turn(state, "Nein danke, junge Frau.")

    assert result.say[0] == SAY_NOT_A_PERSON
    assert_went_to_the_team(result, session, state)


def test_a_card_that_cannot_be_written_books_nothing(session, tenant_id, state):
    """The guest's yes then moves no money, the audit row goes with the card,
    and the team takes the call."""
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)
    state.slots["phone"] = "keine Nummer"

    result = agent.run_turn(state, "Ja")

    assert result.say == [SAY_ESCALATION]
    assert_went_to_the_team(result, session, state)


def test_the_yes_keeps_what_the_guest_heard_when_the_row_changes(
    session, tenant_id, state
):
    row = rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)
    row.remedy_cents = 9999
    row.active = False
    session.commit()

    result = agent.run_turn(state, "Ja")

    assert result.say == [GRANTED]
    payload = booked(session)[0].payload
    assert payload is not None
    assert payload["remedy_cents"] == 345


# -- a call that ends on the offer ------------------------------------------------


def test_a_call_that_ends_on_the_offer_leaves_the_complaint_on_a_card(
    session, tenant_id, state
):
    rule(session, tenant_id)
    agent = loop(session)
    agent.run_turn(state, COMPLAINT)

    agent.offer_unanswered(state)
    agent.offer_unanswered(state)

    card = cards(session, state)
    assert len(card) == 1
    assert card[0].reason == "complaint"
    assert COMPLAINT in card[0].summary
    assert state.stage == "callback"
    assert booked(session) == []


def test_a_call_without_an_offer_leaves_no_card(session, state):
    loop(session).offer_unanswered(state)

    assert cards(session, state) == []
    assert state.stage == "start"


def test_the_text_phone_closes_an_open_offer_with_its_call(session, tenant_id):
    rule(session, tenant_id)
    ordered(session, tenant_id, phone="+497215551234")
    tenant = resolve_tenant(session, "Testbetrieb")
    call = SimCall(
        session, tenant, llm=FakeLLM([]), now=OPEN_NOW, caller_id="0721 5551234"
    )
    assert call.say(COMPLAINT).say == [OFFER]

    assert call.finish().outcome == "callback"


# -- after the recording question (#526) ------------------------------------------


def asked(session, tenant_id) -> ConversationState:
    """The first sentence of the phone line asked for the recording (L2)."""
    ordered(session, tenant_id)
    return _state(session, tenant_id, recording="asked")


def consents(session) -> list[str]:
    return list(session.scalars(select(ConsentLog.answer)).all())


@pytest.mark.parametrize(
    ("answer", "logged"),
    [
        ("Nein,", "unclear"),
        ("Ja,", "unclear"),
        ("Nein danke, nicht aufnehmen.", "no"),
        # Without its comma, as speech recognition may leave it.
        ("Nein", "unclear"),
    ],
)
def test_the_answer_to_the_recording_question_leaves_the_complaint_to_its_rule(
    session, tenant_id, answer, logged
):
    """The same offer as without the question: the rules read what the
    sentence holds besides the answer. More than the answer is no explicit
    yes, so nothing is recorded."""
    rule(session, tenant_id)
    state = asked(session, tenant_id)

    result = loop(session).run_turn(
        state, f"{answer} ich bin unzufrieden, das Essen war kalt."
    )

    assert result.say == [OFFER]
    assert state.remedy_offer is not None
    assert state.remedy_offer.complaint == "ich bin unzufrieden, das Essen war kalt."
    assert state.recording == "off"
    assert session.scalars(select(Recording)).all() == []
    assert consents(session) == [logged]


def test_the_same_sentence_without_the_question_keeps_its_no_a_doubt(
    session, tenant_id, state
):
    """Only the answer to the recording question is cut off: a no the core
    cannot place still leaves the complaint with the team."""
    rule(session, tenant_id)

    result = loop(session).run_turn(
        state, "Nein, ich bin unzufrieden, das Essen war kalt."
    )

    assert_went_to_the_team(result, session, state)


def test_a_negation_in_front_of_the_complaint_is_no_answer_to_cut(session, tenant_id):
    """Codex PR #532, P1: "Nicht" alone would be a refusal of the recording,
    but here it rules out what the rule names, and the doubt stands."""
    rule(session, tenant_id)
    state = asked(session, tenant_id)

    result = loop(session).run_turn(
        state, "Nicht kalt, sondern versalzen. Ich bin unzufrieden."
    )

    assert_went_to_the_team(result, session, state)


def test_a_bare_no_is_answered_alone_and_the_complaint_comes_next(session, tenant_id):
    rule(session, tenant_id)
    state = asked(session, tenant_id)
    agent = loop(session)  # no model turn prepared: it is not asked

    assert agent.run_turn(state, "Nein.").say == [SAY_WHAT_CAN_I_DO]
    assert state.remedy_offer is None
    assert consents(session) == ["no"]

    assert agent.run_turn(state, COMPLAINT).say == [OFFER]


@pytest.mark.parametrize(
    ("phrases", "offered"), [(["nicht warm"], True), (["warm"], False)]
)
def test_a_negation_of_the_complaint_stays_behind_the_answer(
    session, tenant_id, phrases, offered
):
    """The no answers the question, the "nicht" belongs to the complaint: the
    rules still read it, inside a phrase or as a doubt."""
    rule(session, tenant_id, phrases=phrases)
    state = asked(session, tenant_id)

    result = loop(session).run_turn(
        state, "Nein, ich bin unzufrieden, das Essen war nicht warm."
    )

    if offered:
        assert result.say == [OFFER]
    else:
        assert_went_to_the_team(result, session, state)


# -- no guessing ------------------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    [
        "Das Essen war kalt",
        "DAS ESSEN WAR KALT!",
        "Das Essen war, ähm, kalt.",
    ],
)
def test_a_phrase_matches_as_whole_words(session, tenant_id, said):
    row = rule(session, tenant_id)

    found = matching_rule(session, tenant_id, said)
    assert found is not None
    assert found.id == row.id


def test_a_rule_matches_on_any_of_its_phrases(session, tenant_id):
    row = rule(session, tenant_id, phrases=["kalt", "viel zu spät"])

    found = matching_rule(session, tenant_id, "Das kam viel zu spät")
    assert found is not None
    assert found.id == row.id


@pytest.mark.parametrize(
    "said",
    [
        "Das Essen war eiskalt",
        "Die Kalte Platte war zu klein",
        "Das Essen war lauwarm",
        "",
    ],
)
def test_no_part_of_a_word_is_a_match(session, tenant_id, said):
    rule(session, tenant_id)

    assert matching_rule(session, tenant_id, said) is None


@pytest.mark.parametrize(
    "said",
    [
        "Das Essen war nicht kalt, aber zu salzig.",
        "Kalt war es nie.",
        "Das Essen war kalt und es gab keine Serviette.",
        "Wenn das Essen kalt ist, beschwere ich mich.",
        "Das Essen war vielleicht kalt.",
        # A no the core cannot place: only the answer to the recording question
        # is cut off before the rules read the sentence (#526).
        "Nein, das Essen war kalt.",
    ],
)
def test_a_sentence_that_rules_something_out_or_only_supposes_is_no_match(
    session, tenant_id, said
):
    rule(session, tenant_id)

    assert matching_rule(session, tenant_id, said) is None


def test_a_negation_inside_the_phrase_of_the_row_counts(session, tenant_id):
    row = rule(session, tenant_id, phrases=["nicht warm"])

    found = matching_rule(session, tenant_id, "Das war nicht warm")
    assert found is not None
    assert found.id == row.id


def test_two_rules_that_match_are_a_doubt(session, tenant_id):
    rule(session, tenant_id, name="Eins", phrases=["kalt"])
    rule(session, tenant_id, name="Zwei", phrases=["spät"])

    assert matching_rule(session, tenant_id, "Kalt und spät") is None
    found = matching_rule(session, tenant_id, "Viel zu spät")
    assert found is not None
    assert found.name == "Zwei"


def test_a_rule_switched_off_does_not_match(session, tenant_id):
    rule(session, tenant_id, active=False)

    assert matching_rule(session, tenant_id, "Das war kalt") is None


def test_a_new_row_stays_off_until_someone_switches_it_on(session, tenant_id):
    row = ComplaintRule(
        tenant_id=tenant_id,
        name="Testregel",
        phrases=["kalt"],
        remedy_cents=345,
        offer_say=OFFER,
        granted_say=GRANTED,
    )
    session.add(row)
    session.commit()
    session.refresh(row)

    assert row.active is False


@pytest.mark.parametrize("blank", ["", "   ", "?!"])
def test_a_phrase_without_a_word_never_matches(session, tenant_id, blank):
    rule(session, tenant_id, phrases=[blank])

    assert matching_rule(session, tenant_id, "Das Essen war kalt") is None


def test_a_rule_of_another_tenant_is_not_read(session, tenant_id):
    other = uuid.UUID(
        seed(session, tenant_name="Anderer Betrieb", timezone="Europe/Berlin").tenant_id
    )
    rule(session, other)

    assert matching_rule(session, tenant_id, "Das Essen war kalt") is None
    assert matching_rule(session, other, "Das Essen war kalt") is not None


def test_a_call_of_one_tenant_never_hears_the_rule_of_another(
    session, tenant_id, state
):
    other = uuid.UUID(
        seed(session, tenant_name="Anderer Betrieb", timezone="Europe/Berlin").tenant_id
    )
    rule(session, other)

    result = loop(session).run_turn(state, COMPLAINT)

    assert_went_to_the_team(result, session, state)


@pytest.mark.parametrize(
    "said",
    [
        # Something else the team has to hear.
        "Ich bin unzufrieden, das Essen war kalt, ich möchte stornieren.",
        "Ich bin unzufrieden, das Essen war kalt, ich will mit einem Menschen sprechen.",
        # Health: no fixed sentence answers it.
        "Ich bin unzufrieden, das Essen war kalt, ich habe eine Erdnussallergie.",
        "Ich bin unzufrieden, das Essen war kalt, und Erdnüsse waren drin.",
        "Ich bin unzufrieden, das Essen war kalt, mir wurde danach übel.",
        "Ich bin unzufrieden, das Essen war kalt, Spuren von Nüssen auch noch.",
        "Ich bin unzufrieden, das Essen war kalt und auch noch kontaminiert.",
        "Ich bin unzufrieden, das Essen war kalt, ich darf kein Gluten.",
        "Ich bin unzufrieden, das Essen war kalt, ich habe Zöliakie.",
        # A legal step.
        "Ich bin unzufrieden, das Essen war kalt, mein Anwalt meldet sich.",
        # Asked, not said.
        "Ich bin unzufrieden, war das Essen kalt?",
        # A wish of its own: the call ends with the remedy, and it would be
        # lost (Codex PR #479). Speech recognition sets no comma to rely on.
        "Ich bin unzufrieden, das Essen war kalt und ich möchte zwei Suppen "
        "zum Abholen bestellen.",
        "ich bin unzufrieden das essen war kalt ich möchte zwei suppen bestellen",
        "Ich möchte mich beschweren, das Essen war kalt, und zwei Suppen bestellen.",
        "ich möchte mich beschweren das essen war kalt und zwei suppen mitnehmen",
        "ich möchte suppe bestellen und mich beschweren das essen war kalt",
        "Ich bin unzufrieden, das Essen war kalt, ich hätte gern einen Tisch.",
        "Ich bin unzufrieden, das Essen war kalt, bitte einmal die 23.",
        "Ich bin unzufrieden, das Essen war kalt, ich will mein Geld zurück.",
        # The order's own verb within four words of the complaint is no part
        # of it: the dish stands between them (#744 follow-up).
        "Ich möchte die 23, beschweren muss ich mich aber auch, die Pizza war kalt.",
        "Ich nehme die 23, aber beschweren muss ich mich auch, die Pizza war kalt.",
        "ich möchte eine margherita beschweren muss ich mich auch die pizza war kalt",
        # A bare "bitte" or "gern" closes the order in front of the complaint
        # (ledger #764).
        "Die 23 bitte, beschweren muss ich mich auch, die Pizza gestern war kalt.",
        "Zwei Pizza gerne, dann noch eine Beschwerde: die Pizza war kalt.",
        "die 23 gerne möchte ich mich auch beschweren die pizza war kalt",
    ],
)
def test_a_sentence_with_more_in_it_goes_to_the_team(session, tenant_id, state, said):
    rule(session, tenant_id)

    result = loop(session).run_turn(state, said)

    assert result.say == [SAY_ESCALATION]
    assert result.ended is True
    assert state.remedy_offer is None
    assert booked(session) == []


@pytest.mark.parametrize(
    "said",
    [
        # The only wish in these is the complaint itself.
        "Ich möchte mich beschweren, das Essen war kalt.",
        "ich möchte mich beschweren das essen war kalt",
        "Ich will mich über die Lieferung beschweren, das Essen war kalt.",
        "Ich möchte das reklamieren, das Essen war kalt.",
        "Ich möchte die Pizza reklamieren, die war kalt.",
        "Ich hätte gerne eine Beschwerde, das Essen war kalt.",
        # Filler, a person or a reason between the wish and the complaint
        # keep it the complaint's own wish (#744 follow-up).
        "Ich möchte mich bei Ihnen beschweren, das Essen war kalt.",
        "Ich möchte mich wegen der Lieferung beschweren, das Essen war kalt.",
        "Gerne würde ich mich beschweren, das Essen war kalt.",
        "Ich möchte eine Reklamation machen, das Essen war kalt.",
        "Wir möchten uns jetzt mal beschweren, das Essen war kalt.",
        # What already happened is no wish.
        "Die Lieferung war kalt, ich bin unzufrieden.",
        "Die Bestellung war gestern kalt, ich bin unzufrieden.",
        "Ich habe gestern bestellt, das Essen war kalt, ich bin unzufrieden.",
        "Ich habe vorhin abgeholt, das Essen war kalt, das war ärgerlich.",
    ],
)
def test_a_complaint_that_only_tells_what_happened_gets_the_offer(
    session, tenant_id, state, said
):
    rule(session, tenant_id)

    assert loop(session).run_turn(state, said).say == [OFFER]


@pytest.mark.parametrize(
    "said",
    [
        "Ich möchte die 23, außerdem beschwere ich mich, die Pizza war kalt.",
        "Ich bestelle die 23, außerdem reklamiere ich die Pizza, die war kalt.",
        "Ich hätte gern eine Cola, außerdem beschwere ich mich, die Pizza war kalt.",
    ],
)
def test_an_order_in_front_of_the_models_complaint_handover_goes_to_the_team(
    session, tenant_id, state, said
):
    """The order's verb in front of the complaint must not be read as the
    complaint's wish, or the remedy ends the call and the 23 is never ordered
    (#744 follow-up, P1). Since #861 the core reads "beschwere" and
    "reklamiere" itself and hands these over before the model; the same guard
    (`_offer_remedy`) on the model's handover is covered by
    `test_a_wish_only_the_model_saw_keeps_its_handover`."""
    rule(session, tenant_id)
    call = ToolCall(name="transfer_to_team", args={"reason": "complaint"})

    result = loop(session, [LLMTurn(tool_call=call)] * 3).run_turn(state, said)

    assert result.say != [OFFER]
    assert_went_to_the_team(result, session, state)


def test_a_dish_to_reclaim_gets_the_offer_and_a_no_goes_to_the_team(
    session, tenant_id, state
):
    """A plain complaint about a dish meets the rule first; only a guest the
    offer does not satisfy goes to the team (Maxi, 15.11.2026)."""
    rule(session, tenant_id, phrases=["pizza"])
    agent = loop(session)

    assert agent.run_turn(state, "Ich möchte die Pizza reklamieren").say == [OFFER]

    result = agent.run_turn(state, "nein, das reicht mir nicht")

    assert result.say == [SAY_ESCALATION]
    assert_went_to_the_team(result, session, state)


def test_a_wish_only_the_model_saw_keeps_its_handover(session, tenant_id, state):
    rule(session, tenant_id)
    call = ToolCall(name="transfer_to_team", args={"reason": "complaint"})

    result = loop(session, [LLMTurn(tool_call=call)]).run_turn(
        state, "Das Essen war gestern kalt, ich möchte zwei Suppen abholen."
    )

    assert result.ended is True
    assert state.stage == "transferred"
    assert state.remedy_offer is None


def test_the_question_for_a_person_keeps_its_truthful_answer(session, tenant_id, state):
    rule(session, tenant_id)

    result = loop(session).run_turn(
        state, "Sind Sie ein Roboter? Ich bin unzufrieden, das Essen war kalt."
    )

    assert result.say[0] == SAY_NOT_A_PERSON
    assert_went_to_the_team(result, session, state)


@pytest.mark.parametrize(
    "said",
    [
        f"{COMPLAINT} Sind da Konservierungsstoffe drin",
        "Ich bin unzufrieden, das Essen war kalt und voller Glutamat.",
    ],
)
def test_a_complaint_that_names_an_additive_gets_no_offer(
    session, tenant_id, state, said
):
    """Codex PR #643: the offer came before the check for an additive, and a
    "Ja" to it ended the call with the question about the additive open."""
    rule(session, tenant_id)

    result = loop(session).run_turn(state, said)

    assert_went_to_the_team(result, session, state)


def test_a_withheld_number_goes_to_the_team(session, tenant_id):
    """Nobody could carry the remedy out."""
    rule(session, tenant_id)
    state = ConversationState(
        call_id=_call(session, tenant_id), tenant_id=tenant_id, caller_phone=None
    )

    result = loop(session).run_turn(state, COMPLAINT)

    assert_went_to_the_team(result, session, state)


@pytest.mark.parametrize(
    "open_business",
    [
        {"intent": "pickup"},
        {"intent": "reservation"},
        {"stage": "readback_pending"},
        {"stage": "confirmed"},
        {"stage": "callback"},
        {"cart": [{"menu_item_id": str(uuid.uuid4()), "quantity": 1}]},
        {"seen_items": {"x": {"number": "23", "name": "Suppe"}}},
        {"allergy_talk": True},
    ],
)
def test_a_call_with_other_business_goes_to_the_team(session, tenant_id, open_business):
    """The call ends with the remedy: an order or a table of the same call
    would be lost without a word."""
    rule(session, tenant_id)
    ordered(session, tenant_id)
    state = _state(session, tenant_id, **open_business)

    result = loop(session).run_turn(state, COMPLAINT)

    assert result.ended is True
    assert state.remedy_offer is None
    assert booked(session) == []


def test_a_slot_the_guest_gave_is_other_business(session, tenant_id, state):
    rule(session, tenant_id)
    state.slots["party_size"] = 4

    result = loop(session).run_turn(state, COMPLAINT)

    assert_went_to_the_team(result, session, state)


def test_a_wish_from_before_keeps_the_models_handover(session, tenant_id, state):
    rule(session, tenant_id)
    state.intent = "reservation"
    call = ToolCall(name="transfer_to_team", args={"reason": "complaint"})

    result = loop(session, [LLMTurn(tool_call=call)]).run_turn(
        state, "Das Essen war gestern kalt."
    )

    assert_went_to_the_team(result, session, state)


def test_a_null_phrase_left_in_a_row_matches_nothing_and_breaks_nothing(
    session, tenant_id
):
    """#692: a row written by hand before migration 037 can hold a NULL among
    its phrases. The matcher skips it: the other phrases still match, and a
    complaint is not turned into an outage."""
    session.execute(
        text("ALTER TABLE complaint_rules DROP CONSTRAINT ck_complaint_rules_phrases")
    )
    row = rule(session, tenant_id, phrases=["kalt", None])

    found = matching_rule(session, tenant_id, "Das Essen war kalt")

    assert found is not None and found.id == row.id
    assert matching_rule(session, tenant_id, "Das Essen war zu salzig") is None


@pytest.mark.parametrize(
    "said",
    [
        "Ich möchte mich beschweren, die Lieferung kam eine Stunde zu spät, "
        "das Essen war aber weder kalt noch matschig.",
        "Das Essen war kaum kalt.",
        "Das Essen war alles andere als kalt.",
    ],
)
def test_neither_hardly_and_anything_but_rule_the_phrase_out(session, tenant_id, said):
    """A remedy for a complaint nobody made is money promised (#657, P1)."""
    rule(session, tenant_id)

    assert matching_rule(session, tenant_id, said) is None


@pytest.mark.parametrize("said", ["Nein, junge Frau.", "Ja, junger Mann."])
def test_a_bare_answer_with_an_address_still_hears_the_truthful_sentence(
    session, tenant_id, said
):
    """Codex PR #745: the address is cut for the reader, but the guest who takes
    the agent for a person still hears that it is an AI (docs/05 section 3)."""
    state = asked(session, tenant_id)

    say = loop(session).run_turn(state, said).say

    assert say[0] == SAY_NOT_A_PERSON
    assert SAY_WHAT_CAN_I_DO in say


@pytest.mark.parametrize("answer", ["Nein junge Frau,", "Ja, junger Mann,"])
def test_an_answer_with_an_address_and_a_request_hears_the_truthful_sentence(
    session, tenant_id, answer
):
    """Codex PR #745: the clause with the address is cut off with the answer;
    the sentence of the AI still comes first."""
    rule(session, tenant_id)
    state = asked(session, tenant_id)

    say = (
        loop(session)
        .run_turn(state, f"{answer} ich bin unzufrieden, das Essen war kalt.")
        .say
    )

    assert say == [SAY_NOT_A_PERSON, OFFER]
