"""Staff changes and their check cards (#570 part b, D34 point 4): a team number
for today, a date's hours that hold at once when they shorten or are for today
and otherwise wait for the owner, the owner's keep and undo, and the readers of
the team number."""

import json
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from api.config import settings
from api.core.errors import Conflict, InvalidInput
from api.core.time import business_day
from api.domain.callbacks import transfer_to_team
from api.domain.calls.routing import call_routing
from api.domain.reservations.spoken import WEEKDAYS
from api.domain.status import holidays, weekly
from api.domain.status import staff_changes as staff
from api.domain.status.hours import load_hours, windows_for_day
from api.domain.status.staff_changes import DayHours
from api.events.types import DAY_HOURS_CHANGED, TEAM_PHONE_CHANGED
from api.gui import sse
from api.models import (
    AuditLog,
    Call,
    OpeningHours,
    OutboxEvent,
    Reservation,
    ServiceConfig,
    SpecialDay,
    StaffChange,
    Tenant,
)
from api.schemas.transfer import TransferToTeamRequest
from scripts.seed import seed

BERLIN = ZoneInfo("Europe/Berlin")
# Seed: Monday closed, every other day 11:30-14:00 and 17:00-22:00.
TUESDAY = date(2026, 11, 10)
SATURDAY = date(2026, 11, 14)
MONDAY = date(2026, 11, 16)
NOW = datetime.combine(TUESDAY, time(10, 0), tzinfo=BERLIN)
NUMBER = "+497215551234"
PHONE = "+491701234567"


@pytest.fixture(autouse=True)
def dialable(monkeypatch):
    """The dialplan's other numbers (TRANSFER_TARGETS): the only ones staff may set."""
    monkeypatch.setattr(settings, "transfer_targets", f" {NUMBER}, +4972215550000,")


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    return uuid.UUID(
        seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin").tenant_id
    )


def _config(session, tenant_id) -> ServiceConfig:
    return session.get(ServiceConfig, tenant_id, populate_existing=True)


def _cards(session, tenant_id) -> list[StaffChange]:
    return list(
        session.scalars(
            select(StaffChange)
            .where(StaffChange.tenant_id == tenant_id)
            .order_by(StaffChange.created_at)
            .execution_options(populate_existing=True)
        )
    )


def _windows(session, tenant_id, day, service="pickup") -> list[tuple[str, str]]:
    data = load_hours(session, tenant_id, day, days=0)
    return [
        (a.strftime("%H:%M"), b.strftime("%H:%M"))
        for a, b in windows_for_day(data, day, service, BERLIN)
    ]


# --- the team number ---------------------------------------------------------


def test_a_team_number_for_today_holds_to_the_end_of_the_business_day(
    session, tenant_id
):
    standard = _config(session, tenant_id).team_phone
    card = staff.change_team_phone(session, tenant_id, "0721 555-1234", NOW)
    assert card is not None and card.held and card.day == TUESDAY
    assert (card.before, card.after) == ({"number": standard}, {"number": NUMBER})
    config = _config(session, tenant_id)
    assert config.team_phone == standard
    assert staff.team_phone_at(config, NOW) == NUMBER
    assert call_routing(session, tenant_id, NOW).team_phone == NUMBER
    # The business day ends at 05:00: from then on the standard again, and no card.
    next_morning = datetime.combine(TUESDAY + timedelta(days=1), time(5), BERLIN)
    assert staff.team_phone_at(config, next_morning - timedelta(seconds=1)) == NUMBER
    assert staff.team_phone_at(config, next_morning) == standard
    assert call_routing(session, tenant_id, next_morning).team_phone == standard
    assert staff.open_cards(session, tenant_id, TUESDAY + timedelta(days=1)) == []


def test_a_second_change_keeps_the_first_before_and_back_to_standard_ends_the_card(
    session, tenant_id
):
    standard = _config(session, tenant_id).team_phone
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    staff.change_team_phone(session, tenant_id, "+4972215550000", NOW)
    (card,) = _cards(session, tenant_id)
    assert card.before == {"number": standard}
    assert card.after == {"number": "+4972215550000"}
    staff.change_team_phone(session, tenant_id, standard, NOW)
    (card,) = _cards(session, tenant_id)
    assert card.status == "undone"
    config = _config(session, tenant_id)
    assert (config.team_phone_today, config.team_phone_today_until) == (None, None)


def test_a_number_the_dialplan_does_not_dial_is_refused(session, tenant_id):
    """The dialplan dials TEAM_PHONE and TRANSFER_TARGETS only (T-10.13): any
    other number would ring the standard instead, unnoticed."""
    with pytest.raises(InvalidInput) as refused:
        staff.change_team_phone(session, tenant_id, "+4930123456", NOW)
    assert "Betreiber" in (refused.value.say or "")
    assert _cards(session, tenant_id) == []
    assert staff.sheet_numbers() == [settings.team_phone, NUMBER, "+4972215550000"]


@pytest.mark.parametrize("raw", ["", "abc", "12"])
def test_a_number_that_is_none_changes_nothing(session, tenant_id, raw):
    with pytest.raises(InvalidInput):
        staff.change_team_phone(session, tenant_id, raw, NOW)
    assert _cards(session, tenant_id) == []
    assert _config(session, tenant_id).team_phone_today is None


def test_the_same_number_again_is_no_change(session, tenant_id):
    standard = _config(session, tenant_id).team_phone
    assert staff.change_team_phone(session, tenant_id, standard, NOW) is None
    assert _cards(session, tenant_id) == []


def test_the_owner_keeps_the_number_as_the_standard(session, tenant_id):
    card = staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    assert card is not None
    staff.decide(session, tenant_id, card.id, keep=True, now=NOW)
    config = _config(session, tenant_id)
    assert (config.team_phone, config.team_phone_today) == (NUMBER, None)
    assert _cards(session, tenant_id)[0].status == "kept"
    assert staff.open_cards(session, tenant_id, TUESDAY) == []


def test_the_owner_undoes_the_number(session, tenant_id):
    standard = _config(session, tenant_id).team_phone
    card = staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    assert card is not None
    staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    config = _config(session, tenant_id)
    assert staff.team_phone_at(config, NOW) == standard
    assert _cards(session, tenant_id)[0].status == "undone"
    actions = session.scalars(
        select(AuditLog.action).where(AuditLog.entity == "staff_change")
    ).all()
    assert sorted(actions) == ["staff_change.team_phone", "staff_change.undone"]


def test_a_decided_card_is_no_error_on_a_second_tablet(session, tenant_id):
    card = staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    assert card is not None
    staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    staff.decide(session, tenant_id, card.id, keep=True, now=NOW)
    assert _cards(session, tenant_id)[0].status == "undone"
    assert _config(session, tenant_id).team_phone != NUMBER


# --- a date's hours ------------------------------------------------------------


def test_today_closed_holds_at_once(session, tenant_id):
    card = staff.change_day_hours(
        session, tenant_id, TUESDAY, DayHours(closed=True), NOW
    )
    assert card is not None
    assert card.held and card.after["closed"] is True
    assert _windows(session, tenant_id, TUESDAY) == []


def test_today_longer_hours_hold_at_once(session, tenant_id):
    longer = DayHours(opens=time(10), closes=time(23))
    card = staff.change_day_hours(session, tenant_id, TUESDAY, longer, NOW)
    assert card is not None
    assert card.held
    assert _windows(session, tenant_id, TUESDAY) == [("10:00", "23:00")]


def test_shorter_hours_for_a_later_date_hold_at_once(session, tenant_id):
    shorter = DayHours(opens=time(12), closes=time(13, 30))
    card = staff.change_day_hours(session, tenant_id, SATURDAY, shorter, NOW)
    assert card is not None
    assert card.held and card.before == DayHours().as_dict()
    assert _windows(session, tenant_id, SATURDAY) == [("12:00", "13:30")]


def test_longer_or_extra_hours_for_a_later_date_wait_for_the_owner(session, tenant_id):
    before = _windows(session, tenant_id, SATURDAY)
    longer = DayHours(opens=time(11), closes=time(23))
    card = staff.change_day_hours(session, tenant_id, SATURDAY, longer, NOW)
    assert card is not None
    assert not card.held
    assert _windows(session, tenant_id, SATURDAY) == before
    # Monday is closed in the seed: any hours are extra.
    extra = staff.change_day_hours(
        session, tenant_id, MONDAY, DayHours(opens=time(17), closes=time(22)), NOW
    )
    assert extra is not None
    assert not extra.held and _windows(session, tenant_id, MONDAY) == []
    staff.decide(session, tenant_id, card.id, keep=True, now=NOW)
    assert _windows(session, tenant_id, SATURDAY) == [("11:00", "23:00")]
    staff.decide(session, tenant_id, extra.id, keep=False, now=NOW)
    assert _windows(session, tenant_id, MONDAY) == []


def test_the_owner_undoes_a_held_change_back_to_what_held_before(session, tenant_id):
    before = _windows(session, tenant_id, SATURDAY)
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(closed=True), NOW
    )
    assert card is not None
    staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    assert _windows(session, tenant_id, SATURDAY) == before
    assert session.scalars(select(SpecialDay)).all() == []


def test_staff_taking_back_their_own_change_needs_no_owner(session, tenant_id):
    before = _windows(session, tenant_id, SATURDAY)
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    # Normal again is longer than closed, but it is what held before the staff came.
    card = staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(), NOW)
    assert card is not None
    assert card.held and card.status == "undone"
    assert _windows(session, tenant_id, SATURDAY) == before
    assert staff.open_cards(session, tenant_id, TUESDAY) == []


def test_a_holiday_row_keeps_its_name_and_comes_back_on_undo(session, tenant_id):
    session.add(
        SpecialDay(
            tenant_id=tenant_id,
            date=SATURDAY,
            closed=True,
            note="Feiertag",
            status="set",
        )
    )
    session.commit()
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(opens=time(12), closes=time(14)), NOW
    )
    assert card is not None
    assert not card.held  # closed before: any hours are extra
    staff.decide(session, tenant_id, card.id, keep=True, now=NOW)
    row = session.scalars(select(SpecialDay)).one()
    assert (row.closed, row.note) == (False, "Feiertag")
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(opens=time(12), closes=time(13)), NOW
    )
    assert card is not None
    staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    row = session.scalars(
        select(SpecialDay).execution_options(populate_existing=True)
    ).one()
    assert (row.opens_at, row.closes_at, row.note) == (time(12), time(14), "Feiertag")


@pytest.mark.parametrize(
    "hours",
    [DayHours(opens=time(12), closes=time(12)), DayHours(opens=time(12))],
)
def test_hours_without_a_span_are_refused(session, tenant_id, hours):
    with pytest.raises(InvalidInput):
        staff.change_day_hours(session, tenant_id, SATURDAY, hours, NOW)
    assert _cards(session, tenant_id) == []


def test_a_past_date_is_refused(session, tenant_id):
    with pytest.raises(InvalidInput):
        staff.change_day_hours(
            session, tenant_id, TUESDAY - timedelta(days=1), DayHours(closed=True), NOW
        )


def test_open_cards_by_date_from_today_on(session, tenant_id):
    staff.change_day_hours(session, tenant_id, MONDAY, DayHours(closed=True), NOW)
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    assert [c.day for c in staff.open_cards(session, tenant_id, TUESDAY)] == [
        TUESDAY,
        SATURDAY,
        MONDAY,
    ]
    token = staff.cards_change_token(session, tenant_id, TUESDAY, "Europe/Berlin")
    later = staff.open_cards(session, tenant_id, SATURDAY + timedelta(days=1))
    assert [c.day for c in later] == [MONDAY]
    assert (
        staff.cards_change_token(session, tenant_id, TUESDAY, "Europe/Berlin") == token
    )
    staff.decide(session, tenant_id, later[0].id, keep=True, now=NOW)
    assert (
        staff.cards_change_token(session, tenant_id, TUESDAY, "Europe/Berlin") != token
    )


def test_asking_for_what_holds_withdraws_a_waiting_request(session, tenant_id):
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    longer = DayHours(opens=time(10), closes=time(23))
    withdrawn = staff.change_day_hours(session, tenant_id, SATURDAY, longer, NOW)
    assert withdrawn is not None
    assert not withdrawn.held
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(closed=True), NOW
    )
    assert card is not None
    # The closing still holds and still waits for the owner's look.
    assert card.held and card.status == "open" and card.after["closed"] is True
    assert _windows(session, tenant_id, SATURDAY) == []


def test_a_transfer_goes_to_todays_number(session, tenant_id):
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    call = Call(
        tenant_id=tenant_id,
        external_session_id=uuid.uuid4().hex,
        started_at=NOW,
        delete_after=TUESDAY,
    )
    session.add(call)
    session.commit()
    request = TransferToTeamRequest(
        tenant_id=tenant_id, call_id=call.id, reason="human_requested"
    )
    assert transfer_to_team(session, request, NOW).transfer_to == NUMBER


def test_hours_a_service_never_had_wait_even_inside_another_services_hours(
    session, tenant_id
):
    """A date's hours hold for every service: delivery closed at noon on a
    Saturday gains noon hours, so the change waits for the owner."""
    for row in session.scalars(
        select(OpeningHours).where(
            OpeningHours.tenant_id == tenant_id,
            OpeningHours.service == "delivery",
            OpeningHours.weekday == SATURDAY.weekday(),
            OpeningHours.opens_at < time(15),
        )
    ):
        session.delete(row)
    session.commit()
    noon = DayHours(opens=time(12), closes=time(13))
    narrowed = staff.change_day_hours(session, tenant_id, SATURDAY, noon, NOW)
    assert narrowed is not None
    assert not narrowed.held
    assert _windows(session, tenant_id, SATURDAY, "delivery") == [("17:00", "22:00")]


def test_the_same_request_again_writes_nothing(session, tenant_id):
    closed = DayHours(closed=True)
    staff.change_day_hours(session, tenant_id, SATURDAY, closed, NOW)
    assert staff.change_day_hours(session, tenant_id, SATURDAY, closed, NOW) is None
    entries = session.scalars(
        select(AuditLog).where(AuditLog.action == "staff_change.day_hours")
    ).all()
    assert len(entries) == 1


def test_a_card_of_a_past_day_changes_nothing_today(session, tenant_id):
    """Codex on #589: a stale tablet answers yesterday's card after 05:00; today's
    number and its card must stay."""
    yesterday = NOW - timedelta(days=1)
    old = staff.change_team_phone(session, tenant_id, "+4972215550000", yesterday)
    assert old is not None
    today = staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    assert today is not None
    assert old.id != today.id
    for keep in (False, True):
        staff.decide(session, tenant_id, old.id, keep=keep, now=NOW)
    config = _config(session, tenant_id)
    assert staff.team_phone_at(config, NOW) == NUMBER
    assert config.team_phone == settings.team_phone
    assert [c.status for c in _cards(session, tenant_id)] == ["open", "open"]


# --- the push to the owner and ops (#588, D34 point 4, T12) ----------------------


def _events(session, tenant_id) -> list[tuple[str, dict]]:
    rows = session.scalars(
        select(OutboxEvent)
        .where(OutboxEvent.tenant_id == tenant_id)
        .order_by(OutboxEvent.created_at)
    )
    return [(row.event_type, row.payload) for row in rows]


def _by_content(events):
    """These changes share one transaction, so `created_at` (the transaction
    start) ties and the row order is arbitrary: compare as a sorted multiset."""
    return sorted(events, key=lambda e: json.dumps(e, sort_keys=True))


def test_each_team_number_change_pushes_once(session, tenant_id):
    standard = _config(session, tenant_id).team_phone
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    staff.change_team_phone(session, tenant_id, "+4972215550000", NOW)
    staff.change_team_phone(session, tenant_id, standard, NOW)
    day = TUESDAY.isoformat()
    # The day, the numbers and the team as who changed it: no device, no name.
    assert _by_content(_events(session, tenant_id)) == _by_content(
        [
            (
                TEAM_PHONE_CHANGED,
                {"day": day, "from": standard, "to": NUMBER, "by": "team"},
            ),
            (
                TEAM_PHONE_CHANGED,
                {"day": day, "from": NUMBER, "to": "+4972215550000", "by": "team"},
            ),
            (
                TEAM_PHONE_CHANGED,
                # Back to what held before: the card closes, nothing to check (#877).
                {
                    "day": day,
                    "from": "+4972215550000",
                    "to": standard,
                    "by": "team",
                    "undone": True,
                },
            ),
        ]
    )


def test_a_date_change_pushes_in_the_tablets_words_and_says_when_it_waits(
    session, tenant_id
):
    staff.change_day_hours(session, tenant_id, TUESDAY, DayHours(closed=True), NOW)
    longer = DayHours(opens=time(11), closes=time(23))
    staff.change_day_hours(session, tenant_id, SATURDAY, longer, NOW)
    assert _by_content(_events(session, tenant_id)) == _by_content(
        [
            (
                DAY_HOURS_CHANGED,
                {
                    "day": TUESDAY.isoformat(),
                    "from": "normale Zeiten der Woche",
                    "to": "geschlossen",
                    "held": True,
                },
            ),
            (
                DAY_HOURS_CHANGED,
                {
                    "day": SATURDAY.isoformat(),
                    "from": "normale Zeiten der Woche",
                    "to": "11:00 bis 23:00 Uhr",
                    "held": False,
                },
            ),
        ]
    )


def test_a_withdrawn_request_pushes_from_the_request_not_from_what_held(
    session, tenant_id
):
    """Otherwise the owner reads 'geschlossen, vorher geschlossen'."""
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    longer = DayHours(opens=time(10), closes=time(23))
    staff.change_day_hours(session, tenant_id, SATURDAY, longer, NOW)
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    assert (
        DAY_HOURS_CHANGED,
        {
            "day": SATURDAY.isoformat(),
            "from": "10:00 bis 23:00 Uhr",
            "to": "geschlossen",
            "held": True,
        },
    ) in _events(session, tenant_id)


def test_a_date_back_to_what_held_pushes_as_undone(session, tenant_id):
    """#877: the staff take back their closure, the card closes as undone, so
    the push carries `undone` and asks for no check on the tablet."""
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(), NOW)
    assert (
        DAY_HOURS_CHANGED,
        {
            "day": SATURDAY.isoformat(),
            "from": "geschlossen",
            "to": "normale Zeiten der Woche",
            "held": True,
            "undone": True,
        },
    ) in _events(session, tenant_id)


def test_a_tap_that_changes_nothing_pushes_nothing(session, tenant_id):
    standard = _config(session, tenant_id).team_phone
    staff.change_team_phone(session, tenant_id, standard, NOW)
    with pytest.raises(InvalidInput):
        staff.change_team_phone(session, tenant_id, "+4930123456", NOW)
    with pytest.raises(InvalidInput):
        staff.change_day_hours(
            session, tenant_id, TUESDAY - timedelta(days=1), DayHours(closed=True), NOW
        )
    closed = DayHours(closed=True)
    staff.change_day_hours(session, tenant_id, SATURDAY, closed, NOW)
    staff.change_day_hours(session, tenant_id, SATURDAY, closed, NOW)
    assert len(_events(session, tenant_id)) == 1


def test_a_waiting_request_sent_again_pushes_and_writes_nothing(session, tenant_id):
    """Codex on #591: the same longer hours twice before the owner looked."""
    longer = DayHours(opens=time(11), closes=time(23))
    first = staff.change_day_hours(session, tenant_id, SATURDAY, longer, NOW)
    assert first is not None
    assert staff.change_day_hours(session, tenant_id, SATURDAY, longer, NOW) is None
    assert len(_events(session, tenant_id)) == 1
    entries = session.scalars(
        select(AuditLog).where(AuditLog.action == "staff_change.day_hours")
    ).all()
    assert len(entries) == 1
    assert not _cards(session, tenant_id)[0].held and first.status == "open"


def test_a_waiting_request_sent_again_on_its_day_holds_and_pushes(session, tenant_id):
    """The same request, once its date is today, holds at once: a change."""
    longer = DayHours(opens=time(11), closes=time(23))
    staff.change_day_hours(session, tenant_id, SATURDAY, longer, NOW)
    on_the_day = datetime.combine(SATURDAY, time(10), BERLIN)
    card = staff.change_day_hours(session, tenant_id, SATURDAY, longer, on_the_day)
    assert card is not None and card.held
    assert _windows(session, tenant_id, SATURDAY) == [("11:00", "23:00")]
    assert sorted(p["held"] for _, p in _events(session, tenant_id)) == [False, True]


def test_the_owners_answer_pushes_nothing(session, tenant_id):
    """The owner decides with the PIN: nothing to tell the owner about."""
    card = staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    assert card is not None
    staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    assert [kind for kind, _ in _events(session, tenant_id)] == [TEAM_PHONE_CHANGED]


@pytest.mark.parametrize(
    ("hours", "text"),
    [
        (DayHours(), "normale Zeiten der Woche"),
        (DayHours(closed=True, note="Neujahr"), "geschlossen"),
        (DayHours(opens=time(9, 5), closes=time(14)), "09:05 bis 14:00 Uhr"),
        (DayHours(like_weekday=6), "wie Sonntag"),
    ],
)
def test_day_hours_read_as_on_the_tablet(hours, text):
    assert hours.text() == text


# --- #596: what the owner saw, a weekday's seats, a span over midnight ----------


def test_keep_refuses_hours_the_owner_never_saw(session, tenant_id):
    """A second tablet rewrites a waiting card between showing and tapping keep
    (#596 P1): the shown version is refused and nothing is written."""
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(opens=time(10), closes=time(23)), NOW
    )
    assert card is not None and not card.held
    seen = card.updated_at
    later = DayHours(opens=time(10), closes=time(2))
    staff.change_day_hours(session, tenant_id, SATURDAY, later, NOW, overnight=True)
    before = _windows(session, tenant_id, SATURDAY)
    with pytest.raises(Conflict):
        staff.decide(session, tenant_id, card.id, keep=True, now=NOW, seen=seen)
    assert _windows(session, tenant_id, SATURDAY) == before
    (card,) = _cards(session, tenant_id)
    assert card.status == "open"
    staff.decide(session, tenant_id, card.id, keep=True, now=NOW, seen=card.updated_at)
    assert _windows(session, tenant_id, SATURDAY) == [("10:00", "02:00")]


def test_keep_refuses_a_team_number_the_owner_never_saw(session, tenant_id):
    standard = _config(session, tenant_id).team_phone
    card = staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    assert card is not None
    seen = card.updated_at
    staff.change_team_phone(session, tenant_id, "+4972215550000", NOW)
    with pytest.raises(Conflict):
        staff.decide(session, tenant_id, card.id, keep=True, now=NOW, seen=seen)
    assert _config(session, tenant_id).team_phone == standard


def test_shorter_times_on_a_day_like_another_weekday_wait(session, tenant_id):
    """Times inside Sunday's windows on a day "wie Sonntag" drop the weekday and
    with it Sunday's seats (#596 P2): the owner decides. Closing still holds."""
    session.add(
        SpecialDay(tenant_id=tenant_id, date=SATURDAY, like_weekday=6, status="set")
    )
    session.commit()
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(opens=time(12), closes=time(13)), NOW
    )
    assert card is not None and not card.held
    closed = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(closed=True), NOW
    )
    assert closed is not None and closed.held


def test_shorter_times_today_on_a_day_like_another_weekday_wait_too(session, tenant_id):
    """Today holds at once by design, but not when the times would drop "wie
    Sonntag" with Sunday's seats, call mode and call limit (#710)."""
    session.add(
        SpecialDay(tenant_id=tenant_id, date=TUESDAY, like_weekday=6, status="set")
    )
    session.commit()
    card = staff.change_day_hours(
        session, tenant_id, TUESDAY, DayHours(opens=time(12), closes=time(13)), NOW
    )
    assert card is not None and not card.held
    row = session.scalars(select(SpecialDay).where(SpecialDay.date == TUESDAY)).one()
    session.refresh(row)
    assert row.like_weekday == 6 and row.opens_at is None
    closed = staff.change_day_hours(
        session, tenant_id, TUESDAY, DayHours(closed=True), NOW
    )
    assert closed is not None and closed.held


@pytest.mark.parametrize(
    "reopen",
    [DayHours(opens=time(12), closes=time(13)), DayHours()],
    ids=["own-times", "weekly-hours"],
)
def test_reopening_today_after_a_closure_on_a_day_like_another_weekday_waits(
    session, tenant_id, reopen
):
    """Closing drops nothing and holds at once, but the row then reads closed:
    times sent after it are still checked against "wie Sonntag" on the card,
    or Sunday's seats, call mode and call limit go without the owner (#710,
    review of #754)."""
    session.add(
        SpecialDay(tenant_id=tenant_id, date=TUESDAY, like_weekday=6, status="set")
    )
    session.commit()
    closed = staff.change_day_hours(
        session, tenant_id, TUESDAY, DayHours(closed=True), NOW
    )
    assert closed is not None and closed.held
    card = staff.change_day_hours(session, tenant_id, TUESDAY, reopen, NOW)
    assert card is not None and card.id == closed.id and not card.held
    row = session.scalars(select(SpecialDay).where(SpecialDay.date == TUESDAY)).one()
    session.refresh(row)
    assert row.closed and row.like_weekday is None
    staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    session.refresh(row)
    assert row.like_weekday == 6 and not row.closed


def test_reopening_today_after_a_closure_on_a_plain_day_holds_at_once(
    session, tenant_id
):
    """No weekday to drop: today's times hold at once after a closure too."""
    closed = staff.change_day_hours(
        session, tenant_id, TUESDAY, DayHours(closed=True), NOW
    )
    assert closed is not None and closed.held
    card = staff.change_day_hours(
        session, tenant_id, TUESDAY, DayHours(opens=time(12), closes=time(13)), NOW
    )
    assert card is not None and card.held
    row = session.scalars(select(SpecialDay).where(SpecialDay.date == TUESDAY)).one()
    session.refresh(row)
    assert not row.closed and row.opens_at == time(12)


@pytest.mark.parametrize(
    "now",
    [NOW, datetime.combine(MONDAY, time(10, 0), tzinfo=BERLIN)],
    ids=["later-date", "today"],
)
def test_reopening_a_rest_day_like_another_weekday_after_a_closure_waits(
    session, tenant_id, now
):
    """Monday has no weekly windows, so the weekly hours after a closure fit
    inside the closed row; the dropped "wie Sonntag" still waits for the
    owner (review of the #764 fix)."""
    session.add(
        SpecialDay(tenant_id=tenant_id, date=MONDAY, like_weekday=6, status="set")
    )
    session.commit()
    closed = staff.change_day_hours(
        session, tenant_id, MONDAY, DayHours(closed=True), now
    )
    assert closed is not None and closed.held
    card = staff.change_day_hours(session, tenant_id, MONDAY, DayHours(), now)
    assert card is not None and not card.held
    row = session.scalars(select(SpecialDay).where(SpecialDay.date == MONDAY)).one()
    session.refresh(row)
    assert row.closed and row.like_weekday is None


def test_times_on_a_sunday_set_like_sunday_drop_nothing(session, tenant_id):
    """A holiday on a Sunday keeps Sunday's seats with its own times, so
    today's times after a closure hold at once (review of the #764 fix)."""
    sunday = date(2026, 11, 15)
    now = datetime.combine(sunday, time(10, 0), tzinfo=BERLIN)
    session.add(
        SpecialDay(tenant_id=tenant_id, date=sunday, like_weekday=6, status="set")
    )
    session.commit()
    closed = staff.change_day_hours(
        session, tenant_id, sunday, DayHours(closed=True), now
    )
    assert closed is not None and closed.held
    times = DayHours(opens=time(12), closes=time(13))
    card = staff.change_day_hours(session, tenant_id, sunday, times, now)
    assert card is not None and card.held


def test_a_listed_national_number_is_never_offered_on_the_sheet(
    session, tenant_id, monkeypatch
):
    """The dialplan dials it as written, but a typed number is normalised and
    would never match it (#596)."""
    monkeypatch.setattr(settings, "transfer_targets", f"07215559999,{NUMBER}")
    assert staff.sheet_numbers() == [settings.team_phone, NUMBER]
    with pytest.raises(InvalidInput):
        staff.change_team_phone(session, tenant_id, "07215559999", NOW)


def test_a_span_over_midnight_needs_the_staff_to_say_so(session, tenant_id):
    """ "von 22:00 bis 10:00" with the times swapped would open the night (#596 P2)."""
    swapped = DayHours(opens=time(22), closes=time(10))
    with pytest.raises(InvalidInput) as refused:
        staff.change_day_hours(session, tenant_id, TUESDAY, swapped, NOW)
    assert "Mitternacht" in (refused.value.say or "")
    assert _cards(session, tenant_id) == []
    card = staff.change_day_hours(
        session, tenant_id, TUESDAY, swapped, NOW, overnight=True
    )
    assert card is not None and card.held
    assert _windows(session, tenant_id, TUESDAY) == [("22:00", "10:00")]


# --- the guests a held closure or shortening leaves (#710) ---------------------


def _table(
    session, tenant_id, day, at: time, name, status="confirmed", off_hours=False
):
    session.add(
        Reservation(
            tenant_id=tenant_id,
            source="tablet",
            status=status,
            guest_name=name,
            phone="+491701234567",
            party_size=2,
            reserved_for=datetime.combine(day, at, tzinfo=BERLIN),
            idempotency_key=str(uuid.uuid4()),
            off_hours=off_hours,
        )
    )
    session.commit()


def _guests(session, tenant_id, day, hours) -> list[str]:
    found = staff.bookings_outside_hours(
        session, tenant_id, day, hours, "Europe/Berlin", now=NOW
    )
    return [b.guest_name for b in found]


def test_a_table_booked_outside_the_hours_is_listed_only_if_they_held_it(
    session, tenant_id
):
    """#819: the hours never held the 15:00 table, so a closure is no news to
    its guest; the 19:00 one was marked while the date had other hours, and
    the weekly hours before the closure held it."""
    _table(session, tenant_id, SATURDAY, time(15), "Nie geöffnet", off_hours=True)
    _table(session, tenant_id, SATURDAY, time(19), "Damals markiert", off_hours=True)

    assert _guests(session, tenant_id, SATURDAY, DayHours(closed=True)) == [
        "Damals markiert"
    ]


def test_a_closure_lists_every_confirmed_table_of_the_date(session, tenant_id):
    _table(session, tenant_id, SATURDAY, time(19), "Bauer")
    _table(session, tenant_id, SATURDAY, time(12), "Aydin")
    found = staff.bookings_outside_hours(
        session, tenant_id, SATURDAY, DayHours(closed=True), "Europe/Berlin", now=NOW
    )
    assert [(b.guest_name, b.at.strftime("%H:%M"), b.phone) for b in found] == [
        ("Aydin", "12:00", "+491701234567"),
        ("Bauer", "19:00", "+491701234567"),
    ]


def test_a_shortening_lists_only_the_tables_outside_the_new_hours(session, tenant_id):
    _table(session, tenant_id, SATURDAY, time(11, 45), "Early")
    _table(session, tenant_id, SATURDAY, time(13), "Inside")
    _table(session, tenant_id, SATURDAY, time(19), "Evening")
    shorter = DayHours(opens=time(12), closes=time(13, 30))
    assert _guests(session, tenant_id, SATURDAY, shorter) == ["Early", "Evening"]


def test_a_cancelled_table_and_another_date_stay_off_the_list(session, tenant_id):
    _table(session, tenant_id, SATURDAY, time(19), "Gone", status="cancelled")
    _table(session, tenant_id, SATURDAY + timedelta(days=1), time(19), "Sunday")
    _table(session, tenant_id, SATURDAY, time(19), "Draft", status="draft")
    assert _guests(session, tenant_id, SATURDAY, DayHours(closed=True)) == []


def test_a_weekly_window_past_the_cutoff_keeps_its_late_table(session, tenant_id):
    """Saturday 22:00 to Sunday 10:00: the table at Sunday 06:00 is Saturday's."""
    for row in session.scalars(
        select(OpeningHours).where(
            OpeningHours.tenant_id == tenant_id,
            OpeningHours.service == "dinein",
            OpeningHours.weekday == SATURDAY.weekday(),
        )
    ):
        session.delete(row)
    session.add(
        OpeningHours(
            tenant_id=tenant_id,
            service="dinein",
            weekday=SATURDAY.weekday(),
            opens_at=time(22),
            closes_at=time(10),
        )
    )
    session.commit()
    _table(session, tenant_id, SATURDAY + timedelta(days=1), time(6), "Night")
    assert _guests(session, tenant_id, SATURDAY, DayHours(closed=True)) == ["Night"]


def test_the_check_token_follows_the_tables_behind_a_card(session, tenant_id):
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    _table(session, tenant_id, SATURDAY, time(19), "Bauer")
    token = staff.cards_change_token(session, tenant_id, TUESDAY, "Europe/Berlin")
    row = session.scalar(select(Reservation).where(Reservation.guest_name == "Bauer"))
    row.status = "cancelled"
    session.commit()
    assert (
        staff.cards_change_token(session, tenant_id, TUESDAY, "Europe/Berlin") != token
    )


def test_the_check_token_moves_when_a_listed_tables_time_passes(
    session, tenant_id, monkeypatch
):
    """The guest lists start at now (#862): a table leaves them when its time
    passes, with no row changed, so the token moves with it and the tablet
    drops the guest. Between two ticks with nothing passed it stays."""
    _table(session, tenant_id, SATURDAY, time(19), "Bauer")
    before = datetime.combine(SATURDAY, time(18), tzinfo=BERLIN).astimezone(UTC)
    monkeypatch.setattr("api.core.time.utcnow", lambda: before)
    token = staff.cards_change_token(session, tenant_id, SATURDAY, "Europe/Berlin")
    assert (
        staff.cards_change_token(session, tenant_id, SATURDAY, "Europe/Berlin") == token
    )
    after = datetime.combine(SATURDAY, time(19, 1), tzinfo=BERLIN).astimezone(UTC)
    monkeypatch.setattr("api.core.time.utcnow", lambda: after)
    assert (
        staff.cards_change_token(session, tenant_id, SATURDAY, "Europe/Berlin") != token
    )


def test_the_check_token_counts_the_tables_from_the_tenants_own_day(
    session, tenant_id, monkeypatch
):
    """The tablet stream reads the tables of the tenant's business day, not
    the process zone's (#1266, `TENANT_TIMEZONE`, Berlin here): a Tokyo
    morning table lies before Berlin's 05:00, so a Berlin bound never saw it
    change. A table of the evening before still leaves the token alone. The
    clock stands at noon in Tokyo, so the day cannot turn between two tokens."""
    tenant = session.get(Tenant, tenant_id)
    tenant.timezone = "Asia/Tokyo"
    session.commit()
    tokyo = tenant.timezone
    noon = datetime.combine(TUESDAY, time(12), tzinfo=ZoneInfo(tokyo)).astimezone(UTC)
    monkeypatch.setattr("api.core.time.utcnow", lambda: noon)
    today = business_day(tz_name=tokyo)
    for name, day, at in (
        ("Morning", today, time(6)),
        ("Evening before", today - timedelta(days=1), time(22)),
    ):
        session.add(
            Reservation(
                tenant_id=tenant_id,
                source="tablet",
                status="confirmed",
                guest_name=name,
                phone=PHONE,
                party_size=2,
                reserved_for=datetime.combine(day, at, tzinfo=ZoneInfo(tokyo)),
                idempotency_key=str(uuid.uuid4()),
            )
        )
    session.commit()
    token = sse._checks_token(session, tenant_id, tokyo)

    def cancel(name: str) -> None:
        row = session.scalar(select(Reservation).where(Reservation.guest_name == name))
        row.status = "cancelled"
        session.commit()

    cancel("Evening before")
    assert sse._checks_token(session, tenant_id, tokyo) == token
    cancel("Morning")
    assert sse._checks_token(session, tenant_id, tokyo) != token


def test_a_special_window_past_the_cutoff_keeps_its_late_table(session, tenant_id):
    """Special hours Saturday 22:00 to 10:00, weekly ones end in the evening."""
    was = DayHours(opens=time(22), closes=time(10))
    _table(session, tenant_id, SATURDAY + timedelta(days=1), time(6), "Night")
    found = staff.bookings_outside_hours(
        session, tenant_id, SATURDAY, DayHours(closed=True), "Europe/Berlin", was, NOW
    )
    assert [b.guest_name for b in found] == ["Night"]


def test_a_table_the_next_day_still_holds_stays_off_the_list(session, tenant_id):
    """Sunday 03:00 lies in Saturday's business day, but Sunday's own special
    hours 02:00 to 04:00 still hold it: closing Saturday leaves it its table."""
    sunday = SATURDAY + timedelta(days=1)
    session.add(
        SpecialDay(
            tenant_id=tenant_id,
            date=sunday,
            opens_at=time(2),
            closes_at=time(4),
            status="set",
        )
    )
    session.commit()
    _table(session, tenant_id, sunday, time(3), "Dawn")
    _table(session, tenant_id, SATURDAY, time(19), "Evening")
    assert _guests(session, tenant_id, SATURDAY, DayHours(closed=True)) == ["Evening"]


def test_a_closure_held_in_the_afternoon_lists_only_the_tables_to_come(
    session, tenant_id, monkeypatch
):
    """#862: closed at 15:00, the lunch guests have eaten already; only the
    evening table is a guest to call. A table due at that moment still is,
    as on the board's own list (`weekly.tables_outside_hours`)."""
    _table(session, tenant_id, SATURDAY, time(12), "Lunch")
    _table(session, tenant_id, SATURDAY, time(15), "Arriving")
    _table(session, tenant_id, SATURDAY, time(19), "Evening")
    afternoon = datetime.combine(SATURDAY, time(15), tzinfo=BERLIN).astimezone(UTC)
    monkeypatch.setattr("api.core.time.utcnow", lambda: afternoon)
    assert staff.bookings_outside_hours(
        session, tenant_id, SATURDAY, DayHours(closed=True), "Europe/Berlin"
    ) == [
        staff.BookingToCall("Arriving", afternoon.astimezone(BERLIN), PHONE, 2),
        staff.BookingToCall(
            "Evening",
            datetime.combine(SATURDAY, time(19), tzinfo=BERLIN),
            PHONE,
            2,
        ),
    ]


# --- a date's night and the next date's hours (#862) -------------------------------

NIGHT = DayHours(opens=time(18), closes=time(12))


def _night_overlap(night: date) -> str:
    return weekly.NIGHT_OVERLAP.format(
        night=WEEKDAYS[night.weekday()], next=WEEKDAYS[(night.weekday() + 1) % 7]
    )


def test_a_night_into_the_next_dates_hours_is_refused(session, tenant_id):
    """Saturday 18:00 to 12:00 reaches into Sunday's 11:30: every reader takes
    the night first, so the agent would close Sunday at 12:00. The weekly
    writer refuses the same (`weekly._night_faults`)."""
    for write in (staff.change_day_hours, staff.set_day_hours):
        with pytest.raises(InvalidInput) as refused:
            write(session, tenant_id, SATURDAY, NIGHT, NOW, overnight=True)
        assert refused.value.say == _night_overlap(SATURDAY)
    assert _cards(session, tenant_id) == []
    assert staff.day_hours(session, tenant_id, SATURDAY) == DayHours()


def test_a_night_that_ends_before_the_next_dates_hours_is_taken(session, tenant_id):
    """Ends at 11:00, before Sunday's 11:30: no overlap, the owner's hours hold."""
    night = DayHours(opens=time(18), closes=time(11))
    assert staff.set_day_hours(session, tenant_id, SATURDAY, night, NOW, overnight=True)
    assert staff.day_hours(session, tenant_id, SATURDAY) == night


def test_a_date_that_starts_inside_the_night_before_is_refused(session, tenant_id):
    """Saturday's night runs to 03:00; Sunday's own hours from 02:00 would be
    read as Saturday's window, closing at 03:00."""
    staff.set_day_hours(
        session, tenant_id, SATURDAY, _hours(time(18), time(3)), NOW, overnight=True
    )
    with pytest.raises(InvalidInput) as refused:
        staff.change_day_hours(
            session,
            tenant_id,
            SATURDAY + timedelta(days=1),
            _hours(time(2), time(10)),
            NOW,
        )
    assert refused.value.say == _night_overlap(SATURDAY)


def test_keeping_a_night_a_date_beside_reaches_into_now_is_refused(session, tenant_id):
    """Saturday to 11:00 waits for the owner; then the owner opens Sunday at
    10:00. Kept, Saturday's night would be the window Sunday 10:00 is read in:
    the owner hears why and the card waits. Undoing the request, which only
    waited, moves nothing and is never refused."""
    night = DayHours(opens=time(18), closes=time(11))
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, night, NOW, overnight=True
    )
    assert card is not None and not card.held
    sunday = SATURDAY + timedelta(days=1)
    assert staff.set_day_hours(
        session, tenant_id, sunday, _hours(time(10), time(14)), NOW
    )
    with pytest.raises(InvalidInput) as refused:
        staff.decide(session, tenant_id, card.id, keep=True, now=NOW)
    assert refused.value.say == _night_overlap(SATURDAY)
    assert [c.status for c in _cards(session, tenant_id)] == ["open"]
    assert staff.day_hours(session, tenant_id, SATURDAY) == DayHours()
    staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    assert [c.status for c in _cards(session, tenant_id)] == ["undone"]


def test_undoing_a_closure_whose_night_a_date_beside_took_is_refused(
    session, tenant_id
):
    """The owner's Saturday runs to 03:00; the staff close it (held at once),
    and Sunday opens at 02:00 meanwhile. Undone, the night would come back
    into Sunday's hours: refused with the reason, the closure holds."""
    staff.set_day_hours(
        session, tenant_id, SATURDAY, _hours(time(18), time(3)), NOW, overnight=True
    )
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(closed=True), NOW
    )
    assert card is not None and card.held
    sunday = SATURDAY + timedelta(days=1)
    assert staff.set_day_hours(
        session, tenant_id, sunday, _hours(time(2), time(10)), NOW
    )
    with pytest.raises(InvalidInput) as refused:
        staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    assert refused.value.say == _night_overlap(SATURDAY)
    assert staff.day_hours(session, tenant_id, SATURDAY).closed


def test_undoing_a_card_whose_last_request_waits_still_checks_the_night(
    session, tenant_id
):
    """Review of #862: the card's closure held, a later request on it waits.
    Undone, the hours still move from closed back to the night to 03:00, so
    the check reads the date's row, not the card's last request."""
    staff.set_day_hours(
        session, tenant_id, SATURDAY, _hours(time(18), time(3)), NOW, overnight=True
    )
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, _hours(time(17), time(23)), NOW
    )
    assert card is not None and not card.held
    sunday = SATURDAY + timedelta(days=1)
    assert staff.set_day_hours(
        session, tenant_id, sunday, _hours(time(2), time(10)), NOW
    )
    with pytest.raises(InvalidInput) as refused:
        staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    assert refused.value.say == _night_overlap(SATURDAY)
    assert staff.day_hours(session, tenant_id, SATURDAY).closed


def test_a_waiting_night_sent_again_changes_nothing(session, tenant_id):
    """The date beside changed since the request: sent again (a second tap,
    a second tablet), the request that waits is no new change and is not
    refused; the owner's keep checks it."""
    night = DayHours(opens=time(18), closes=time(11))
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, night, NOW, overnight=True
    )
    assert card is not None and not card.held
    sunday = SATURDAY + timedelta(days=1)
    staff.set_day_hours(session, tenant_id, sunday, _hours(time(10), time(14)), NOW)
    again = staff.change_day_hours(
        session, tenant_id, SATURDAY, night, NOW, overnight=True
    )
    assert again is None


def test_a_holiday_like_sunday_inside_the_night_before_is_refused(session, tenant_id):
    """Sunday's own night runs to 12:00 (Monday is a rest day, so it passed);
    Monday answered "wie Sonntag" would open at 11:30 inside it. Refused with
    the reason, the suggestion stays open; "closed" is still taken."""
    sunday = MONDAY - timedelta(days=1)
    assert staff.set_day_hours(
        session, tenant_id, sunday, _hours(time(18), time(12)), NOW, overnight=True
    )
    suggestion = SpecialDay(
        tenant_id=tenant_id,
        date=MONDAY,
        note="Feiertag",
        like_weekday=6,
        status=holidays.SUGGESTED,
    )
    session.add(suggestion)
    session.commit()
    with pytest.raises(InvalidInput) as refused:
        holidays.answer(session, tenant_id, suggestion.id, holidays.LIKE)
    assert refused.value.say == _night_overlap(sunday)
    session.refresh(suggestion)
    assert suggestion.status == holidays.SUGGESTED
    holidays.answer(session, tenant_id, suggestion.id, holidays.CLOSED)
    assert staff.day_hours(session, tenant_id, MONDAY).closed


def _hours(opens: time, closes: time) -> DayHours:
    return DayHours(opens=opens, closes=closes)


# (before the change, hours that hold after it, [(day offset, time, status, name)], listed)
# Weekly Saturday dine-in hours: 11:30-14:00 and 17:00-22:00.
_T = time
WINDOW_CASES = {
    "normal closure": (
        None,
        DayHours(closed=True),
        [(0, _T(12), "confirmed", "A"), (0, _T(19), "confirmed", "B")],
        ["A", "B"],
    ),
    "shortening": (
        None,
        _hours(_T(12), _T(13, 30)),
        [
            (0, _T(11, 45), "confirmed", "Early"),
            (0, _T(13), "confirmed", "Inside"),
            (0, _T(19), "confirmed", "Evening"),
        ],
        ["Early", "Evening"],
    ),
    "after-midnight window closed": (
        _hours(_T(23), _T(2)),
        DayHours(closed=True),
        [(0, _T(23, 30), "confirmed", "Late"), (1, _T(1), "confirmed", "Night")],
        ["Late", "Night"],
    ),
    "after-midnight window shortened": (
        _hours(_T(23), _T(2)),
        _hours(_T(23), _T(0, 30)),
        [
            (0, _T(23, 15), "confirmed", "Inside"),
            (1, _T(0, 15), "confirmed", "Still"),
            (1, _T(1), "confirmed", "Night"),
        ],
        ["Night"],
    ),
    "pre-05:00 special window closed": (
        _hours(_T(2), _T(4)),
        DayHours(closed=True),
        [(0, _T(3), "confirmed", "Dawn")],
        ["Dawn"],
    ),
    "pre-05:00 special window shortened": (
        _hours(_T(2), _T(4)),
        _hours(_T(2), _T(3, 30)),
        [
            (0, _T(3), "confirmed", "Inside"),
            (0, _T(3, 45), "confirmed", "Dawn"),
        ],
        ["Dawn"],
    ),
    "weekly hours shorten a special day": (
        _hours(_T(10), _T(23)),
        DayHours(),
        [
            (0, _T(12), "confirmed", "Inside"),
            (0, _T(22, 30), "confirmed", "Late"),
        ],
        ["Late"],
    ),
    "cancelled, draft and other dates stay off": (
        None,
        DayHours(closed=True),
        [
            (0, _T(19), "cancelled", "Gone"),
            (0, _T(19), "draft", "Draft"),
            (-1, _T(19), "confirmed", "Friday"),
            (1, _T(19), "confirmed", "Sunday"),
            (0, _T(19), "confirmed", "Kept"),
        ],
        ["Kept"],
    ),
}


@pytest.mark.parametrize("case", WINDOW_CASES)
def test_the_window_table_lists_what_the_old_windows_held_and_the_new_ones_do_not(
    session, tenant_id, case
):
    before, after, tables, listed = WINDOW_CASES[case]
    for offset, at, status, name in tables:
        _table(session, tenant_id, SATURDAY + timedelta(days=offset), at, name, status)
    found = staff.bookings_outside_hours(
        session, tenant_id, SATURDAY, after, "Europe/Berlin", before, NOW
    )
    assert [b.guest_name for b in found] == listed


# --- who changed the number, and the standard number (#811) ---------------------

OPERATOR = "operator:maxi"


def test_the_push_says_whether_the_team_or_the_operator_changed_the_number(
    session, tenant_id
):
    """The team as a role (no device, no name); the operator with its
    account, as the operator's access pushes."""
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    staff.change_team_phone(session, tenant_id, "+4972215550000", NOW, OPERATOR)
    actors = [payload.get("actor") for _, payload in _events(session, tenant_id)]
    assert sorted(actors, key=str) == [None, OPERATOR]

    assert sorted(payload["by"] for _, payload in _events(session, tenant_id)) == [
        "operator",
        "team",
    ]


@pytest.mark.parametrize(
    ("actors", "by"),
    [
        (["gui:tablet"], "team"),
        ([OPERATOR], "operator"),
        (["gui:tablet", OPERATOR], "operator"),
        ([OPERATOR, "gui:tablet"], "team"),
    ],
)
def test_a_card_names_who_changed_it_last(session, tenant_id, actors, by):
    numbers = [NUMBER, "+4972215550000"]
    for actor, number in zip(actors, numbers, strict=False):
        staff.change_team_phone(session, tenant_id, number, NOW, actor)

    (card,) = staff.open_cards(session, tenant_id, TUESDAY)
    assert staff.changed_by(session, tenant_id, [card]) == {card.id: by}


def test_the_operator_sets_the_standard_number(session, tenant_id):
    standard = _config(session, tenant_id).team_phone

    assert staff.set_standard_team_phone(session, tenant_id, NUMBER, NOW, OPERATOR)

    config = _config(session, tenant_id)
    assert (config.team_phone, config.team_phone_today) == (NUMBER, None)
    assert _cards(session, tenant_id) == []
    assert _events(session, tenant_id) == [
        (
            TEAM_PHONE_CHANGED,
            {
                "day": TUESDAY.isoformat(),
                "from": standard,
                "to": NUMBER,
                "standard": True,
                "by": "operator",
                "actor": OPERATOR,
            },
        )
    ]
    row = session.scalars(
        select(AuditLog).where(AuditLog.action == "service_config.team_phone_standard")
    ).one()
    assert (row.actor, row.payload) == (OPERATOR, {"from": standard, "to": NUMBER})


@pytest.mark.parametrize(
    ("raw", "says"),
    [("12", staff.NO_NUMBER), ("+4930123456", staff.NOT_LISTED), ("", staff.NO_NUMBER)],
)
def test_the_standard_number_is_checked_as_the_number_for_today(
    session, tenant_id, raw, says
):
    standard = _config(session, tenant_id).team_phone

    with pytest.raises(InvalidInput) as refused:
        staff.set_standard_team_phone(session, tenant_id, raw, NOW, OPERATOR)

    assert refused.value.say == says
    assert _config(session, tenant_id).team_phone == standard
    assert _events(session, tenant_id) == []


def test_the_standard_that_holds_already_is_no_change(session, tenant_id, monkeypatch):
    standard = _config(session, tenant_id).team_phone
    monkeypatch.setattr(settings, "transfer_targets", f"{NUMBER}, {standard}")

    assert not staff.set_standard_team_phone(
        session, tenant_id, standard, NOW, OPERATOR
    )
    assert _events(session, tenant_id) == []


def test_a_new_standard_holds_after_todays_number(session, tenant_id):
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    staff.set_standard_team_phone(session, tenant_id, "+4972215550000", NOW, OPERATOR)

    config = _config(session, tenant_id)
    assert staff.team_phone_at(config, NOW) == NUMBER
    tomorrow = NOW + timedelta(days=1)
    assert staff.team_phone_at(config, tomorrow) == "+4972215550000"


def test_a_new_standard_moves_the_before_of_todays_card(session, tenant_id):
    """Review of #811: the card said "Vorher" the old standard, undo went to
    the new one, and a tablet that showed it could keep it unseen."""
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    (shown,) = _cards(session, tenant_id)
    seen = shown.updated_at

    staff.set_standard_team_phone(session, tenant_id, "+4972215550000", NOW, OPERATOR)

    (card,) = _cards(session, tenant_id)
    assert (card.before, card.after) == (
        {"number": "+4972215550000"},
        {"number": NUMBER},
    )
    with pytest.raises(Conflict):
        staff.decide(session, tenant_id, card.id, keep=True, now=NOW, seen=seen)
    staff.decide(session, tenant_id, card.id, keep=False, now=NOW, seen=card.updated_at)
    assert staff.team_phone_at(_config(session, tenant_id), NOW) == "+4972215550000"


def test_todays_number_made_the_standard_closes_its_card(session, tenant_id):
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)

    staff.set_standard_team_phone(session, tenant_id, NUMBER, NOW, OPERATOR)

    config = _config(session, tenant_id)
    assert (config.team_phone, config.team_phone_today) == (NUMBER, None)
    # Review of #837: the staff's number was kept, and the card says so.
    (card,) = _cards(session, tenant_id)
    assert card.status == "kept"
    assert staff.open_cards(session, tenant_id, TUESDAY) == []
    row = session.scalars(
        select(AuditLog).where(
            AuditLog.action == "staff_change.kept", AuditLog.entity_id == card.id
        )
    ).one()
    assert (row.actor, row.payload["kind"]) == (OPERATOR, staff.TEAM_PHONE)


def test_a_new_standard_under_todays_card_names_the_operator(session, tenant_id):
    """Review of #837: the operator moved the card's "Vorher", so the card
    names the operator, and the push says today's number still holds."""
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)

    staff.set_standard_team_phone(session, tenant_id, "+4972215550000", NOW, OPERATOR)

    (card,) = staff.open_cards(session, tenant_id, TUESDAY)
    assert staff.changed_by(session, tenant_id, [card]) == {card.id: "operator"}
    ((event, payload),) = [
        e for e in _events(session, tenant_id) if e[1].get("standard")
    ]
    assert (event, payload["standard"], payload["today"]) == (
        TEAM_PHONE_CHANGED,
        True,
        NUMBER,
    )
    staff.change_team_phone(session, tenant_id, "+4972215550000", NOW)
    assert staff.open_cards(session, tenant_id, TUESDAY) == []


def test_a_change_begun_before_the_card_still_names_who_made_it(session, tenant_id):
    """Review of #811: `at` is a transaction's start, so a tablet change that
    began a moment before the card's transaction is stamped before it."""
    staff.change_team_phone(session, tenant_id, NUMBER, NOW, OPERATOR)
    (card,) = staff.open_cards(session, tenant_id, TUESDAY)
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            at=card.created_at - timedelta(seconds=2),
            actor="gui:tablet",
            action=staff.ACTION_TEAM_PHONE,
            entity="staff_change",
            entity_id=card.id,
            payload={},
        )
    )
    session.commit()

    assert staff.changed_by(session, tenant_id, [card]) == {card.id: "team"}


def test_the_check_token_follows_the_hours_behind_a_card(session, tenant_id):
    """The guests to call on a card hang on the hours too (#819): a change of
    the weekly hours or of another date's hours refreshes the card."""
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    token = staff.cards_change_token(session, tenant_id, TUESDAY, "Europe/Berlin")
    sunday = SATURDAY.weekday() + 1
    shown = weekly.token(weekly.week(session, tenant_id)[sunday])
    lunch = weekly.Span(time(11, 30), time(14))
    assert weekly.set_weekday(
        session, tenant_id, sunday, {"pickup": [lunch]}, shown, now=NOW
    )
    changed = staff.cards_change_token(session, tenant_id, TUESDAY, "Europe/Berlin")
    assert changed != token
    later = SATURDAY + timedelta(days=7)
    staff.set_day_hours(session, tenant_id, later, DayHours(closed=True), NOW)
    assert (
        staff.cards_change_token(session, tenant_id, TUESDAY, "Europe/Berlin")
        != changed
    )


def test_a_tablet_undoing_the_card_a_new_standard_kept_is_refused(session, tenant_id):
    """Review of #837: the operator's standard kept today's card while the
    owner's tablet still showed it; an undo from that tablet does nothing, so
    it is refused, not answered as done. A keep is what happened: no error."""
    staff.change_team_phone(session, tenant_id, NUMBER, NOW)
    (shown,) = _cards(session, tenant_id)
    seen = shown.updated_at
    staff.set_standard_team_phone(session, tenant_id, NUMBER, NOW, OPERATOR)

    with pytest.raises(Conflict):
        staff.decide(session, tenant_id, shown.id, keep=False, now=NOW, seen=seen)
    staff.decide(session, tenant_id, shown.id, keep=True, now=NOW, seen=seen)

    assert _config(session, tenant_id).team_phone == NUMBER


# --- the card's origin under a holiday answer, and its note (#802) ----------

SATURDAY_MORNING = datetime.combine(SATURDAY, time(10, 0), tzinfo=BERLIN)


def _holiday_answered(session, tenant_id, day, choice=holidays.LIKE) -> None:
    """The team answers the date's holiday suggestion on the tablet."""
    suggestion = SpecialDay(
        tenant_id=tenant_id,
        date=day,
        note="Feiertag",
        like_weekday=6,
        status=holidays.SUGGESTED,
    )
    session.add(suggestion)
    session.commit()
    holidays.answer(session, tenant_id, suggestion.id, choice)


def _set_row(session, day) -> SpecialDay:
    return session.scalars(
        select(SpecialDay)
        .where(SpecialDay.date == day, SpecialDay.status == "set")
        .execution_options(populate_existing=True)
    ).one()


def _waiting_card(session, tenant_id) -> StaffChange:
    card = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(opens=time(11), closes=time(23)), NOW
    )
    assert card is not None and not card.held
    return card


@pytest.mark.parametrize(
    "reopen",
    [DayHours(opens=time(12), closes=time(13)), DayHours()],
    ids=["own-times", "weekly-hours"],
)
@pytest.mark.parametrize("now", [NOW, SATURDAY_MORNING], ids=["later-date", "today"])
def test_a_holiday_answer_under_a_waiting_card_becomes_its_origin(
    session, tenant_id, reopen, now
):
    """A holiday answered "wie Sonntag" while the date's card waits: the card
    starts from that answer, so times after a held closure still drop Sunday's
    seats, call mode and call limit and wait for the owner (#802)."""
    waiting = _waiting_card(session, tenant_id)
    _holiday_answered(session, tenant_id, SATURDAY)
    session.refresh(waiting)
    assert DayHours.of(waiting.before) == DayHours(like_weekday=6, note="Feiertag")
    closed = staff.change_day_hours(
        session, tenant_id, SATURDAY, DayHours(closed=True), now
    )
    assert closed is not None and closed.id == waiting.id and closed.held
    card = staff.change_day_hours(session, tenant_id, SATURDAY, reopen, now)
    assert card is not None and card.status == "open" and not card.held
    row = _set_row(session, SATURDAY)
    assert row.closed and row.note == "Feiertag"


def test_the_owners_undo_returns_to_a_holiday_answer_given_under_the_card(
    session, tenant_id
):
    """Undo writes the origin: the team's holiday answer, not the weekly hours
    the card opened on, which would delete it (#802)."""
    card = _waiting_card(session, tenant_id)
    _holiday_answered(session, tenant_id, SATURDAY)
    staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    staff.decide(session, tenant_id, card.id, keep=False, now=NOW)
    row = _set_row(session, SATURDAY)
    assert (row.closed, row.like_weekday, row.note) == (False, 6, "Feiertag")


def test_the_owners_keep_after_a_holiday_answer_keeps_the_holidays_name(
    session, tenant_id
):
    """The waiting request takes the holiday's name, as one sent after the
    answer would: kept, the date still says which holiday it is."""
    card = _waiting_card(session, tenant_id)
    _holiday_answered(session, tenant_id, SATURDAY, holidays.CLOSED)
    staff.decide(session, tenant_id, card.id, keep=True, now=NOW)
    row = _set_row(session, SATURDAY)
    assert (row.opens_at, row.closes_at, row.note) == (time(11), time(23), "Feiertag")


def test_a_holiday_answer_without_a_card_opens_none(session, tenant_id):
    _holiday_answered(session, tenant_id, SATURDAY)
    assert _cards(session, tenant_id) == []
    assert _set_row(session, SATURDAY).like_weekday == 6


@pytest.mark.parametrize(
    ("origin", "now"),
    [
        (DayHours(opens=time(10), closes=time(23)), NOW),
        (DayHours(opens=time(10), closes=time(23)), SATURDAY_MORNING),
        (DayHours(closed=True), SATURDAY_MORNING),
    ],
    ids=["times-later-date", "times-today", "closed-today"],
)
def test_back_to_the_origin_after_the_weekly_hours_holds_and_keeps_its_name(
    session, tenant_id, origin, now
):
    """The weekly hours held over a holiday row, then the staff ask for the
    row's hours again: that is the origin, its name included, so it holds at
    once and the card ends (#802)."""
    row = origin.row(tenant_id, SATURDAY)
    row.note = "Feiertag"
    session.add(row)
    session.commit()
    weekly_hours = staff.change_day_hours(session, tenant_id, SATURDAY, DayHours(), now)
    assert weekly_hours is not None and weekly_hours.held
    back = DayHours(origin.closed, origin.opens, origin.closes)
    card = staff.change_day_hours(session, tenant_id, SATURDAY, back, now)
    assert card is not None and card.held and card.status == "undone"
    row = _set_row(session, SATURDAY)
    assert DayHours.of_row(row) == DayHours(
        origin.closed, origin.opens, origin.closes, note="Feiertag"
    )


# --- a hand-written date answers its holiday suggestion (#764, B1) ----------


def _suggestion(session, tenant_id, day) -> SpecialDay:
    """The holiday job's card for `day`, not answered yet."""
    row = SpecialDay(
        tenant_id=tenant_id,
        date=day,
        note="Feiertag",
        like_weekday=6,
        status=holidays.SUGGESTED,
    )
    session.add(row)
    session.commit()
    return row


@pytest.mark.parametrize(
    "hours",
    [DayHours(opens=time(12), closes=time(13)), DayHours(closed=True)],
    ids=["shorter", "closed"],
)
def test_a_held_staff_change_answers_the_dates_holiday_suggestion(
    session, tenant_id, hours
):
    """Staff who set a holiday's hours by hand have answered its card: left
    open, the board would say the weekly hours hold, and a later tap on it
    would be dropped next to the staff's row without a word (#764)."""
    suggestion = _suggestion(session, tenant_id, SATURDAY)
    card = staff.change_day_hours(session, tenant_id, SATURDAY, hours, NOW)
    assert card is not None and card.held
    assert holidays.open_suggestions(session, tenant_id, TUESDAY) == []
    session.refresh(suggestion)
    assert suggestion.status == "dismissed"
    assert DayHours.of_row(_set_row(session, SATURDAY)) == hours


def test_a_waiting_staff_request_leaves_the_holiday_suggestion_open(session, tenant_id):
    """Nothing holds yet while the card waits: the team may still answer the
    holiday, which then becomes the card's origin (#802)."""
    _suggestion(session, tenant_id, SATURDAY)
    _waiting_card(session, tenant_id)
    assert [s.date for s in holidays.open_suggestions(session, tenant_id, TUESDAY)] == [
        SATURDAY
    ]


def test_the_owners_date_hours_answer_the_holiday_suggestion(session, tenant_id):
    suggestion = _suggestion(session, tenant_id, SATURDAY)
    assert staff.set_day_hours(session, tenant_id, SATURDAY, DayHours(closed=True), NOW)
    assert holidays.open_suggestions(session, tenant_id, TUESDAY) == []
    session.refresh(suggestion)
    assert suggestion.status == "dismissed"
    assert _set_row(session, SATURDAY).closed
