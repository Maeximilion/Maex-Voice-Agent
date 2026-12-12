"""Opening windows across the clock changes in Europe/Berlin, without a database.

Two windows with the same `ZoneInfo` compare by wall clock, ignoring offset and
`fold`. On the autumn night (2026-10-25, 03:00 CEST back to 02:00 CET) the hour
02:00 to 03:00 comes twice; a window closing in it must stay closed in the
repeated hour. On the spring night (2026-03-29, 02:00 CET on to 03:00 CEST) the
hour 02:00 to 03:00 does not exist; a window closing in it closes at the jump.
"""

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from api.domain.status.hours import HoursData, open_window_at
from api.models import OpeningHours, SpecialDay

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


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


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


def test_ordinary_night_is_unchanged() -> None:
    data = _saturday_late()
    assert open_window_at(data, _utc(2026, 11, 1, 1, 20), PICKUP, BERLIN) is not None
    assert open_window_at(data, _utc(2026, 11, 1, 1, 30), PICKUP, BERLIN) is None
