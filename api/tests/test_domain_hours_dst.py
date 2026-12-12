"""Opening windows across the clock changes in Europe/Berlin, without a database.

Two windows with the same `ZoneInfo` compare by wall clock, ignoring offset and
`fold`. On the autumn night (2026-10-25, 03:00 CEST back to 02:00 CET) the hour
02:00 to 03:00 comes twice; a window closing in it must stay closed in the
repeated hour. On the spring night (2026-03-29, 02:00 CET on to 03:00 CEST) the
hour 02:00 to 03:00 does not exist; a window closing in it closes at the jump.
"""

import uuid
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session

from api.domain.status.hours import HoursData, next_opening, open_window_at
from api.domain.status.service import get_service_status, service_open_at
from api.models import OpeningHours, SpecialDay
from scripts.seed import seed

BERLIN = ZoneInfo("Europe/Berlin")
PICKUP = "pickup"


def _saturday_late(weekday: int = 5) -> HoursData:
    return HoursData(
        regular=(
            OpeningHours(
                weekday=weekday,
                service=PICKUP,
                opens_at=time(18),
                closes_at=time(2, 30),
            ),
        ),
        special={},
    )


def _utc(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "is_open"),
    [
        (_utc(2026, 10, 24, 23, 0), True),  # 01:00 CEST
        (_utc(2026, 10, 25, 0, 20), True),  # 02:20 CEST, first pass
        (_utc(2026, 10, 25, 0, 30), False),  # 02:30 CEST, the close itself
        (_utc(2026, 10, 25, 1, 0), False),  # 02:00 CET, repeated hour begins
        (_utc(2026, 10, 25, 1, 10), False),  # 02:10 CET, repeated hour
        (_utc(2026, 10, 25, 1, 29), False),  # 02:29 CET, repeated hour
        (_utc(2026, 10, 25, 1, 30), False),  # 02:30 CET
    ],
)
def test_autumn_repeated_hour_keeps_a_0230_close_closed(
    now: datetime, is_open: bool
) -> None:
    window = open_window_at(_saturday_late(), now, PICKUP, BERLIN)
    assert (window is not None) is is_open


def test_autumn_window_is_returned_with_its_bounds() -> None:
    window = open_window_at(_saturday_late(), _utc(2026, 10, 25, 0, 20), PICKUP, BERLIN)
    assert window is not None
    opens, closes = window
    assert opens.astimezone(UTC) == _utc(2026, 10, 24, 16, 0)
    assert closes.astimezone(UTC) == _utc(2026, 10, 25, 0, 30)


@pytest.mark.parametrize(
    ("now", "is_open"),
    [
        (_utc(2026, 3, 29, 0, 30), True),  # 01:30 CET
        (_utc(2026, 3, 29, 0, 59), True),  # 01:59 CET
        # 03:00 CEST: 02:30 never came, the window closes at the jump, not at
        # 03:30 CEST (02:30 read with the CET offset).
        (_utc(2026, 3, 29, 1, 0), False),
        (_utc(2026, 3, 29, 1, 20), False),  # 03:20 CEST
    ],
)
def test_spring_gap_closes_a_0230_close_at_the_jump(
    now: datetime, is_open: bool
) -> None:
    window = open_window_at(_saturday_late(), now, PICKUP, BERLIN)
    assert (window is not None) is is_open


def test_autumn_special_day_hours_close_in_the_repeated_hour() -> None:
    special = SpecialDay(
        date=date(2026, 10, 24),
        closed=False,
        opens_at=time(17),
        closes_at=time(2, 15),
        like_weekday=None,
        status="set",
    )
    data = HoursData(regular=(), special={date(2026, 10, 24): special})
    assert open_window_at(data, _utc(2026, 10, 25, 0, 10), PICKUP, BERLIN) is not None
    assert open_window_at(data, _utc(2026, 10, 25, 1, 5), PICKUP, BERLIN) is None


def test_autumn_window_past_the_repeated_hour_stays_open_through_it() -> None:
    # Closes at 04:00 CET: the repeated hour lies inside the window both times.
    data = HoursData(
        regular=(
            OpeningHours(
                weekday=5, service=PICKUP, opens_at=time(18), closes_at=time(4)
            ),
        ),
        special={},
    )
    for now in (_utc(2026, 10, 25, 0, 20), _utc(2026, 10, 25, 1, 20)):
        assert open_window_at(data, now, PICKUP, BERLIN) is not None
    assert open_window_at(data, _utc(2026, 10, 25, 3, 0), PICKUP, BERLIN) is None


def _rows(*spans: tuple[int, time, time]) -> HoursData:
    return HoursData(
        regular=tuple(
            OpeningHours(weekday=day, service=PICKUP, opens_at=opens, closes_at=closes)
            for day, opens, closes in spans
        ),
        special={},
    )


def test_autumn_back_to_back_windows_stay_open_through_the_repeated_hour() -> None:
    # Saturday's close and Sunday's opening are the same 02:30: the first
    # 02:30 hands over, so the repeated hour lies in Sunday's window.
    data = _rows((5, time(18), time(2, 30)), (6, time(2, 30), time(6)))
    for now in (
        _utc(2026, 10, 25, 0, 20),
        _utc(2026, 10, 25, 1, 0),
        _utc(2026, 10, 25, 1, 10),
        _utc(2026, 10, 25, 1, 40),
    ):
        assert open_window_at(data, now, PICKUP, BERLIN) is not None, now
    window = open_window_at(data, _utc(2026, 10, 25, 1, 10), PICKUP, BERLIN)
    assert window is not None
    assert window[0].astimezone(UTC) == _utc(2026, 10, 25, 0, 30)


def test_autumn_opening_in_the_repeated_hour_holds_from_its_first_pass() -> None:
    data = _rows((6, time(2, 15), time(5)))
    assert open_window_at(data, _utc(2026, 10, 25, 0, 10), PICKUP, BERLIN) is None
    assert open_window_at(data, _utc(2026, 10, 25, 0, 15), PICKUP, BERLIN) is not None
    # 02:10 CET, second pass: open since 02:15 CEST.
    assert open_window_at(data, _utc(2026, 10, 25, 1, 10), PICKUP, BERLIN) is not None


def test_autumn_next_opening_is_never_in_the_past() -> None:
    data = _rows((5, time(18), time(2, 30)), (6, time(18), time(23)))
    at = _utc(2026, 10, 25, 1, 10)
    assert open_window_at(data, at, PICKUP, BERLIN) is None
    nxt = next_opening(data, at, (PICKUP,), BERLIN)
    assert nxt is not None
    assert nxt.astimezone(UTC) == _utc(2026, 10, 25, 17, 0)
    # A 02:15 opening already passed at its first 02:15 is not announced again.
    early = _rows((6, time(2, 15), time(2, 20)), (6, time(18), time(23)))
    nxt = next_opening(early, at, (PICKUP,), BERLIN)
    assert nxt is not None
    assert nxt.astimezone(UTC) == _utc(2026, 10, 25, 17, 0)


def test_zone_local_input_in_the_second_pass_is_read_as_its_instant() -> None:
    # Reservations pass the wished time already in the restaurant's zone.
    second_pass = datetime(2026, 10, 25, 2, 10, fold=1, tzinfo=BERLIN)
    first_pass = datetime(2026, 10, 25, 2, 10, tzinfo=BERLIN)
    data = _saturday_late()
    assert open_window_at(data, second_pass, PICKUP, BERLIN) is None
    assert open_window_at(data, first_pass, PICKUP, BERLIN) is not None


def test_ordinary_night_is_unchanged() -> None:
    data = _saturday_late()
    assert open_window_at(data, _utc(2026, 11, 1, 1, 20), PICKUP, BERLIN) is not None
    assert open_window_at(data, _utc(2026, 11, 1, 1, 30), PICKUP, BERLIN) is None


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


def test_the_status_and_the_order_check_close_in_the_repeated_hour(session) -> None:
    """End to end through the rows: what `require_pickup_open` and the confirm
    step read (`service_open_at`) and what the agent hears (`get_service_status`)."""
    tenant_id = uuid.UUID(
        seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin").tenant_id
    )
    session.execute(
        delete(OpeningHours).where(
            OpeningHours.tenant_id == tenant_id,
            OpeningHours.weekday == 5,
            OpeningHours.service == PICKUP,
        )
    )
    session.add(
        OpeningHours(
            tenant_id=tenant_id,
            weekday=5,
            service=PICKUP,
            opens_at=time(18),
            closes_at=time(2, 30),
        )
    )
    session.flush()

    before = _utc(2026, 10, 25, 0, 20)
    assert service_open_at(session, tenant_id, before, BERLIN, PICKUP)
    status = get_service_status(session, tenant_id, now=before)
    assert status.is_open
    assert status.closes_at == _utc(2026, 10, 25, 0, 30)

    repeated = _utc(2026, 10, 25, 1, 10)
    assert not service_open_at(session, tenant_id, repeated, BERLIN, PICKUP)
    status = get_service_status(session, tenant_id, now=repeated)
    assert not status.is_open
    assert status.closes_at is None
