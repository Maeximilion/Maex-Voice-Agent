"""Branches of the code behind hard rules 1 to 3 that no other test reaches (item 31, #1181).

Opening hours (a special day that borrows another weekday, no opening within the
look-ahead), the sentence for a closed house, the out-of-zone sentence, and the
paths of draft and confirm that end in a refusal or a quiet return.
"""

import uuid
from datetime import UTC, date, datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session

from api.core.errors import NotFound, OutOfZone
from api.domain.confirm import confirm
from api.domain.delivery.zones import (
    SAY_OUT_OF_ZONE,
    SAY_OUT_OF_ZONE_NO_PICKUP,
    check_delivery,
)
from api.domain.ordering import draft_order
from api.domain.status.hours import (
    HoursData,
    next_opening,
    open_window_at,
    windows_for_day,
)
from api.domain.status.service import _say_closed
from api.models import OpeningHours, Order
from api.schemas.confirm import ConfirmRequest
from api.tests.test_domain_draft_delivery import PHONE, _zone, delivery
from api.tests.test_domain_draft_order import NOW, _call, _tenant, request

BERLIN = ZoneInfo("Europe/Berlin")
MONDAY, TUESDAY, WEDNESDAY = 0, 1, 2


def _hours(*rows, special=None) -> HoursData:
    return HoursData(
        regular=tuple(
            OpeningHours(service=s, weekday=w, opens_at=o, closes_at=c)
            for s, w, o, c in rows
        ),
        special=special or {},
    )


def _special(**fields):
    base = {"closed": False, "opens_at": None, "closes_at": None, "like_weekday": None}
    return SimpleNamespace(**{**base, **fields})


# --- Opening hours (hard rule 1: hours come from the database) -------------------

TUESDAY_DATE = date(2026, 9, 15)  # a Tuesday


def test_a_special_day_without_hours_takes_the_hours_of_the_weekday_it_names():
    data = _hours(
        ("pickup", WEDNESDAY, time(11), time(14)),
        ("pickup", TUESDAY, time(17), time(22)),
        special={TUESDAY_DATE: _special(like_weekday=WEDNESDAY)},
    )
    [(opens, closes)] = windows_for_day(data, TUESDAY_DATE, "pickup", BERLIN)
    assert (opens.hour, closes.hour) == (11, 14)


def test_a_special_day_that_is_closed_has_no_window_whatever_the_weekday_says():
    data = _hours(
        ("pickup", TUESDAY, time(11), time(14)),
        special={TUESDAY_DATE: _special(closed=True)},
    )
    assert windows_for_day(data, TUESDAY_DATE, "pickup", BERLIN) == []


def test_no_opening_in_the_look_ahead_is_none_not_a_guess():
    now = datetime(2026, 9, 15, 12, 0, tzinfo=BERLIN)
    assert next_opening(_hours(), now, ["pickup"], BERLIN) is None


def test_a_window_past_midnight_is_still_open_after_midnight():
    data = _hours(("pickup", TUESDAY, time(18), time(1)))
    after_midnight = datetime(2026, 9, 16, 0, 30, tzinfo=BERLIN)
    assert open_window_at(data, after_midnight, "pickup", BERLIN) is not None
    assert (
        open_window_at(
            data, datetime(2026, 9, 16, 1, 30, tzinfo=BERLIN), "pickup", BERLIN
        )
        is None
    )


def test_the_closed_sentence_without_an_opening_makes_no_promise():
    assert _say_closed(None, NOW, BERLIN) == "Wir haben gerade zu."


@pytest.mark.parametrize(
    ("opening", "said"),
    [
        (datetime(2026, 9, 15, 19, 30, tzinfo=BERLIN), "heute um 19:30 Uhr"),
        (datetime(2026, 9, 16, 11, 0, tzinfo=BERLIN), "morgen um 11 Uhr"),
        (datetime(2026, 9, 18, 11, 30, tzinfo=BERLIN), "am Freitag um 11:30 Uhr"),
    ],
)
def test_the_closed_sentence_names_today_tomorrow_or_the_weekday(opening, said):
    assert _say_closed(opening, NOW, BERLIN).endswith(said + ".")


# --- Draft and confirm on the order path -----------------------------------------


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    tid = _tenant(session, "Testbetrieb")
    session.add(_zone(tid))
    session.commit()
    return tid


@pytest.fixture
def call_id(session, tenant_id) -> uuid.UUID:
    return _call(session, tenant_id, caller_id=PHONE)


def test_a_draft_for_an_unknown_tenant_is_refused_before_anything_is_written(
    session, tenant_id, call_id
):
    req = request(session, tenant_id, call_id)
    req = req.model_copy(update={"tenant_id": uuid.uuid4()})
    with pytest.raises(NotFound):
        draft_order(session, req, now=NOW)
    assert session.query(Order).count() == 0


def test_a_postal_code_outside_every_zone_offers_pickup_while_pickup_is_open(
    session, tenant_id
):
    with pytest.raises(OutOfZone) as refused:
        check_delivery(session, tenant_id, "99999", NOW)
    assert refused.value.say == SAY_OUT_OF_ZONE


def test_a_postal_code_outside_every_zone_offers_no_pickup_once_it_is_closed(
    session, tenant_id
):
    at_night = datetime(2026, 9, 15, 3, 0, tzinfo=BERLIN)
    with pytest.raises(OutOfZone) as refused:
        check_delivery(session, tenant_id, "99999", at_night)
    assert refused.value.say == SAY_OUT_OF_ZONE_NO_PICKUP


def test_an_unknown_tenant_gets_the_sentence_that_offers_no_pickup(session):
    with pytest.raises(OutOfZone) as refused:
        check_delivery(session, uuid.uuid4(), "12345", NOW.astimezone(UTC))
    assert refused.value.say == SAY_OUT_OF_ZONE_NO_PICKUP


def test_a_delivery_whose_address_was_erased_at_the_yes_is_not_zone_checked(
    session, tenant_id, call_id
):
    """The address is erased with its customer during the call (`address_id` is
    SET NULL): no postal code to check, so the yes goes through (confirm.py)."""
    order_id = draft_order(
        session, delivery(session, tenant_id, call_id), now=NOW
    ).order_id
    session.execute(update(Order).where(Order.id == order_id).values(address_id=None))
    session.commit()
    answer = confirm(
        session,
        ConfirmRequest(
            call_id=call_id,
            tenant_id=tenant_id,
            entity="order",
            entity_id=order_id,
            idempotency_key=uuid.uuid4().hex,
        ),
        NOW,
    )
    assert answer.status == "confirmed"


# --- Conversation state ----------------------------------------------------------


def test_a_dish_gone_that_the_guest_never_searched_still_leaves_the_cart():
    """`_dish_gone` for an id the state holds only in the cart: the line goes,
    no `seen_items` entry is invented, and the core asks once (#1184)."""
    from api.agent.state import ConversationState, _dish_gone

    state = ConversationState(call_id=uuid.uuid4(), tenant_id=uuid.uuid4())
    state.cart = [
        {"menu_item_id": "a", "quantity": 1},
        {"menu_item_id": "b", "quantity": 2},
    ]
    _dish_gone(state, "a")
    assert [line["menu_item_id"] for line in state.cart] == ["b"]
    assert "a" not in state.seen_items
    assert state.gone_dish_asked is True


# --- Guards: wishes that remove, and a draft the cart cannot judge -----------------


@pytest.mark.parametrize(
    "words",
    [
        ["ohne"],  # a removal word right before the name
        ["ohne", "spiegelei", "und"],  # over a list joined by "und"
        ["weder", "ei", "noch"],  # "weder ... noch"
        ["nichts", "mit"],  # "nichts mit Ei"
    ],
)
def test_a_name_read_behind_a_removal_word_is_a_removal(words):
    from api.agent.guards import _removed

    assert _removed(words) is True


@pytest.mark.parametrize(
    "words",
    [
        [],
        ["mit", "extra"],  # "mit" alone orders it
        ["bitte", "extra"],
        ["ohne", "zwiebeln", "aber", "extra"],  # a word that is no joiner ends the list
    ],
)
def test_a_name_with_no_removal_word_before_it_is_an_order(words):
    from api.agent.guards import _removed

    assert _removed(words) is False


def test_items_the_validation_cannot_read_count_as_drafting_the_cart():
    """Wrong-form items are left to the validation in dispatch; the guard must not
    wave a second order through meanwhile (Codex PR #237)."""
    from api.agent.guards import _drafts_the_cart
    from api.agent.llm import ToolCall
    from api.agent.state import ConversationState

    call = ToolCall("draft_order", {"items": "zwei Ente"})
    assert (
        _drafts_the_cart(
            ConversationState(call_id=uuid.uuid4(), tenant_id=uuid.uuid4()), call
        )
        is True
    )
