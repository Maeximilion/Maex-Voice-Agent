"""Weekly call windows across the clock changes in Europe/Berlin (plan #1181 item 33).

The call-mode and call-limit windows are wall times of a weekday. On the autumn
night (Sunday 2026-10-25, 03:00 CEST back to 02:00 CET) the hour 02:00 to 03:00
comes twice; a window ending in it ended at its first pass and must not hold
again in the second. In the spring gap (Sunday 2026-03-29) a window ending at
02:30 ends at the jump to 03:00 CEST.
"""

import uuid
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, delete, text, update
from sqlalchemy.orm import Session

from api.core.time import bound_clock, real_time
from api.domain.calls import call_routing
from api.domain.reservations.capacity import CapacityWindow, booked_guests
from api.domain.reservations.manual import taken_tables
from api.domain.reservations.slots import startable
from api.domain.status.mode import mode_at
from api.domain.status.service import get_service_status
from api.models import (
    CallLimitWindow,
    CallModeWindow,
    DiningTable,
    FloorArea,
    OpeningHours,
    Reservation,
    ReservationTable,
    ServiceConfig,
    Tenant,
)
from scripts.seed import seed

SUNDAY = 6


def _utc(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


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


def _mode_window(session, tenant_id, starts: time, ends: time, mode: str) -> None:
    session.add(
        CallModeWindow(
            tenant_id=tenant_id,
            weekday=SUNDAY,
            starts_at=starts,
            ends_at=ends,
            call_mode=mode,
        )
    )
    session.commit()


def _mode(session, tenant_id, now: datetime):
    return mode_at(
        session,
        session.get(Tenant, tenant_id),
        session.get(ServiceConfig, tenant_id),
        now,
    )


def test_a_mode_window_ending_in_the_repeated_hour_holds_only_once(
    session, tenant_id
) -> None:
    _mode_window(session, tenant_id, time(0), time(2, 30), "primary")
    first = _mode(session, tenant_id, _utc(2026, 10, 25, 0, 20))  # 02:20 CEST
    assert first.mode == "primary"
    assert first.planned_until is not None
    assert first.planned_until.astimezone(UTC) == _utc(2026, 10, 25, 0, 30)
    # 02:00 to 02:29 CET, the second pass: the team's own choice holds.
    for minute in (0, 10, 29):
        assert _mode(session, tenant_id, _utc(2026, 10, 25, 1, minute)).mode == (
            "shadow"
        )


def test_a_mode_window_from_the_repeated_hour_holds_from_its_first_pass(
    session, tenant_id
) -> None:
    _mode_window(session, tenant_id, time(0), time(2, 30), "primary")
    _mode_window(session, tenant_id, time(2, 30), time(5), "overflow")
    assert _mode(session, tenant_id, _utc(2026, 10, 25, 0, 40)).mode == "overflow"
    # 02:10 CET, second pass: the 02:30 window began at its first 02:30.
    second = _mode(session, tenant_id, _utc(2026, 10, 25, 1, 10))
    assert second.mode == "overflow"
    assert second.planned_until is not None
    assert second.planned_until.astimezone(UTC) == _utc(2026, 10, 25, 4, 0)


def test_a_mode_window_ending_in_the_spring_gap_ends_at_the_jump(
    session, tenant_id
) -> None:
    _mode_window(session, tenant_id, time(0), time(2, 30), "primary")
    assert _mode(session, tenant_id, _utc(2026, 3, 29, 0, 59)).mode == "primary"
    assert _mode(session, tenant_id, _utc(2026, 3, 29, 1, 0)).mode == "shadow"


def test_a_window_to_midnight_still_holds_to_midnight(session, tenant_id) -> None:
    _mode_window(session, tenant_id, time(22), time(23), "primary")
    session.execute(
        text("UPDATE call_mode_windows SET ends_at = '24:00' WHERE tenant_id = :t"),
        {"t": tenant_id},
    )
    session.commit()
    # Sunday 2026-11-01, 23:59 CET.
    held = _mode(session, tenant_id, _utc(2026, 11, 1, 22, 59))
    assert held.mode == "primary"
    assert held.planned_until is not None
    assert held.planned_until.astimezone(UTC) == _utc(2026, 11, 1, 23, 0)


def test_a_call_limit_window_ending_in_the_repeated_hour_holds_only_once(
    session, tenant_id
) -> None:
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .values(call_mode="primary", max_concurrent_calls=1)
    )
    session.add(
        CallLimitWindow(
            tenant_id=tenant_id,
            weekday=SUNDAY,
            starts_at=time(0),
            ends_at=time(2, 30),
            max_calls=3,
        )
    )
    session.commit()
    assert call_routing(session, tenant_id, _utc(2026, 10, 25, 0, 20)).call_limit == 3
    assert call_routing(session, tenant_id, _utc(2026, 10, 25, 1, 10)).call_limit == 1
    # Spring: ends at the jump.
    assert call_routing(session, tenant_id, _utc(2026, 3, 29, 0, 59)).call_limit == 3
    assert call_routing(session, tenant_id, _utc(2026, 3, 29, 1, 0)).call_limit == 1


def _pickup_hours(session, tenant_id, weekday: int, opens: time, closes: time) -> None:
    session.execute(
        delete(OpeningHours).where(
            OpeningHours.tenant_id == tenant_id,
            OpeningHours.weekday == weekday,
            OpeningHours.service == "pickup",
        )
    )
    session.add(
        OpeningHours(
            tenant_id=tenant_id,
            weekday=weekday,
            service="pickup",
            opens_at=opens,
            closes_at=closes,
        )
    )
    session.commit()


def test_a_close_in_the_spring_gap_is_reported_at_the_jump(session, tenant_id) -> None:
    # Saturday 18:00 to 02:30: 02:30 never comes on 2026-03-29, the window
    # ends at 03:00 CEST (01:00Z), where the order check closes it.
    _pickup_hours(session, tenant_id, 5, time(18), time(2, 30))
    status = get_service_status(session, tenant_id, now=_utc(2026, 3, 29, 0, 30))
    assert status.is_open
    assert status.closes["pickup"] == _utc(2026, 3, 29, 1, 0)
    assert not get_service_status(
        session, tenant_id, now=_utc(2026, 3, 29, 1, 0)
    ).is_open


def test_an_opening_in_the_spring_gap_is_announced_at_the_jump(
    session, tenant_id
) -> None:
    _pickup_hours(session, tenant_id, SUNDAY, time(2, 30), time(5))
    # Sunday 00:30 CET: everything closed, pickup opens at the jump.
    status = get_service_status(session, tenant_id, now=_utc(2026, 3, 28, 23, 30))
    assert not status.is_open
    assert status.say is not None
    assert "heute um 3 Uhr" in status.say


BERLIN = ZoneInfo("Europe/Berlin")


@pytest.mark.parametrize(
    ("local", "expected_utc"),
    [
        # Spring gap in Berlin: 02:00 to 02:59 become 03:00 CEST (01:00Z).
        (datetime(2026, 3, 29, 2, 30, tzinfo=BERLIN), _utc(2026, 3, 29, 1, 0)),
        (datetime(2026, 3, 29, 2, 0, tzinfo=BERLIN), _utc(2026, 3, 29, 1, 0)),
        # Real times stay, the repeated autumn hour at its first pass too.
        (datetime(2026, 3, 29, 3, 0, tzinfo=BERLIN), _utc(2026, 3, 29, 1, 0)),
        (datetime(2026, 3, 29, 1, 59, tzinfo=BERLIN), _utc(2026, 3, 29, 0, 59)),
        (datetime(2026, 10, 25, 2, 30, tzinfo=BERLIN), _utc(2026, 10, 25, 0, 30)),
        # A half-hour change: Lord Howe skips 02:00 to 02:29 on 2026-10-04.
        (
            datetime(2026, 10, 4, 2, 15, tzinfo=ZoneInfo("Australia/Lord_Howe")),
            datetime(2026, 10, 3, 15, 30, tzinfo=UTC),
        ),
    ],
)
def test_real_time_moves_only_a_skipped_wall_time(local, expected_utc) -> None:
    assert real_time(local).astimezone(UTC) == expected_utc


def test_bound_clock_reads_only_the_second_pass_in_utc() -> None:
    second = datetime(2026, 10, 25, 2, 10, fold=1, tzinfo=BERLIN)
    assert bound_clock(second).tzinfo is UTC
    assert bound_clock(second) == _utc(2026, 10, 25, 1, 10)
    first = second.replace(fold=0)
    assert bound_clock(first) is first
    ordinary = datetime(2026, 11, 1, 2, 10, fold=1, tzinfo=BERLIN)
    assert bound_clock(ordinary) is ordinary


def _turns() -> tuple[CapacityWindow, CapacityWindow]:
    first = CapacityWindow(
        datetime(2026, 10, 24, 22, 0, tzinfo=BERLIN),
        datetime(2026, 10, 25, 2, 30, tzinfo=BERLIN),
        max_guests=20,
        slot_minutes=15,
    )
    second = CapacityWindow(
        datetime(2026, 10, 25, 2, 30, tzinfo=BERLIN),
        datetime(2026, 10, 25, 4, 0, tzinfo=BERLIN),
        max_guests=20,
        slot_minutes=15,
    )
    return first, second


def test_a_wish_and_its_stored_row_fall_in_the_same_capacity_turn() -> None:
    # 02:10 CET, second pass, as the wish (fold 1) and as the stored row (UTC):
    # check_slot and confirm must count it in the same turn, the second one.
    first, second = _turns()
    for at in (
        datetime(2026, 10, 25, 2, 10, fold=1, tzinfo=BERLIN),
        _utc(2026, 10, 25, 1, 10),
    ):
        assert not first.contains(at), at
        assert second.contains(at), at
    # The first pass is in the first turn either way.
    for at in (datetime(2026, 10, 25, 2, 10, tzinfo=BERLIN), _utc(2026, 10, 25, 0, 10)):
        assert first.contains(at), at
        assert not second.contains(at), at


def test_a_capacity_turn_ending_in_the_spring_gap_ends_at_the_jump() -> None:
    turn = CapacityWindow(
        datetime(2026, 3, 28, 22, 0, tzinfo=BERLIN),
        datetime(2026, 3, 29, 2, 30, tzinfo=BERLIN),
        max_guests=20,
        slot_minutes=15,
    )
    # 03:10 CEST (01:10Z) is after the jump, as a wish and as a stored row.
    assert not turn.contains(datetime(2026, 3, 29, 3, 10, tzinfo=BERLIN))
    assert not turn.contains(_utc(2026, 3, 29, 1, 10))
    assert turn.contains(_utc(2026, 3, 29, 0, 50))


def test_the_spring_grid_offers_no_slot_the_clock_skips() -> None:
    turn = CapacityWindow(
        datetime(2026, 3, 28, 22, 0, tzinfo=BERLIN),
        datetime(2026, 3, 29, 4, 0, tzinfo=BERLIN),
        max_guests=20,
        slot_minutes=15,
    )
    walls = [slot.strftime("%H:%M") for slot in turn.grid()]
    assert "01:45" in walls
    assert not [w for w in walls if w.startswith("02:")]
    assert walls[walls.index("01:45") + 1] == "03:00"


def test_the_autumn_grid_names_each_wall_time_once() -> None:
    walls = [slot.strftime("%H:%M") for slot in _turns()[1].grid()]
    assert walls == ["02:30", "02:45", "03:00", "03:15", "03:30", "03:45"]


def test_the_last_start_is_measured_in_real_minutes_across_the_change() -> None:
    last = timedelta(minutes=90)
    # Autumn: closes 04:00 CET (03:00Z), so the last start is 01:30Z.
    autumn = (
        datetime(2026, 10, 24, 18, 0, tzinfo=BERLIN),
        datetime(2026, 10, 25, 4, 0, tzinfo=BERLIN),
    )
    assert startable(_local(_utc(2026, 10, 25, 0, 40)), autumn, timedelta(0), last)
    assert startable(_local(_utc(2026, 10, 25, 1, 30)), autumn, timedelta(0), last)
    assert not startable(_local(_utc(2026, 10, 25, 1, 40)), autumn, timedelta(0), last)
    # Spring: closes 03:00 CEST (01:00Z), so the last start is 23:30Z, 00:30 CET
    # (wall-clock arithmetic said 01:30 CET).
    spring = (
        datetime(2026, 3, 28, 18, 0, tzinfo=BERLIN),
        datetime(2026, 3, 29, 3, 0, tzinfo=BERLIN),
    )
    assert startable(_local(_utc(2026, 3, 28, 23, 30)), spring, timedelta(0), last)
    assert not startable(_local(_utc(2026, 3, 29, 0, 0)), spring, timedelta(0), last)
    # The close itself is never a start, also with no margin.
    close = _local(_utc(2026, 3, 29, 1, 0))
    assert not startable(close, spring, timedelta(0), timedelta(0))


def _local(at: datetime) -> datetime:
    return at.astimezone(BERLIN)


def test_a_tap_after_the_jump_holds_against_a_window_starting_in_the_gap(
    session, tenant_id
) -> None:
    # The window holds from the jump (01:00Z); the team taps shadow at 01:10Z,
    # after it began, so the tap holds.
    _mode_window(session, tenant_id, time(2, 30), time(5), "primary")
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .values(call_mode="shadow", call_mode_chosen_at=_utc(2026, 3, 29, 1, 10))
    )
    session.commit()
    assert _mode(session, tenant_id, _utc(2026, 3, 29, 1, 20)).mode == "shadow"


def test_a_mode_window_ending_in_the_gap_is_planned_until_the_jump(
    session, tenant_id
) -> None:
    _mode_window(session, tenant_id, time(0), time(2, 30), "primary")
    held = _mode(session, tenant_id, _utc(2026, 3, 29, 0, 30))
    assert held.mode == "primary"
    assert held.planned_until is not None
    assert held.planned_until.astimezone(UTC) == _utc(2026, 3, 29, 1, 0)


def test_a_skipped_time_read_with_the_summer_offset_stays_a_wall_time() -> None:
    gap = datetime(2026, 3, 29, 2, 30, fold=1, tzinfo=BERLIN)
    assert bound_clock(gap) is gap


def test_a_table_is_taken_in_the_turn_its_stored_row_falls_in(
    session, tenant_id
) -> None:
    area = FloorArea(tenant_id=tenant_id, name="Gastraum", width_cm=1000, depth_cm=700)
    session.add(area)
    session.flush()
    table = DiningTable(
        tenant_id=tenant_id,
        area_id=area.id,
        name="T7",
        seats=4,
        width_cm=120,
        depth_cm=80,
        x_cm=200,
        y_cm=200,
    )
    session.add(table)
    session.flush()
    booking = Reservation(
        tenant_id=tenant_id,
        source="tablet",
        status="confirmed",
        guest_name="Gast",
        phone="+4972215551234",
        party_size=2,
        reserved_for=_utc(2026, 3, 29, 1, 10),  # 03:10 CEST
        idempotency_key=uuid.uuid4().hex,
    )
    session.add(booking)
    session.flush()
    session.add(
        ReservationTable(
            tenant_id=tenant_id, reservation_id=booking.id, table_id=table.id
        )
    )
    session.commit()
    night = CapacityWindow(
        datetime(2026, 3, 28, 22, 0, tzinfo=BERLIN),
        datetime(2026, 3, 29, 2, 30, tzinfo=BERLIN),
        max_guests=20,
        slot_minutes=15,
    )
    early = CapacityWindow(
        datetime(2026, 3, 29, 2, 30, tzinfo=BERLIN),
        datetime(2026, 3, 29, 6, 0, tzinfo=BERLIN),
        max_guests=20,
        slot_minutes=15,
    )
    assert early.contains(booking.reserved_for)
    at = _utc(2026, 3, 29, 2, 0)
    assert taken_tables(session, tenant_id, [table.id], at, early) == ["T7"]
    assert taken_tables(session, tenant_id, [table.id], at, night) == []
    # The seat count reads the same turn.
    seats = booked_guests(
        session,
        tenant_id,
        [early],
        now=_utc(2026, 3, 28, 12, 0),
        draft_lifetime=timedelta(minutes=7),
    )
    assert seats[early] == 2


def test_a_close_in_the_spring_gap_is_no_start_from_the_jump() -> None:
    # Closes at 02:30, which never comes: the last start with no margin is
    # just before the jump, 01:00Z.
    spring = (
        datetime(2026, 3, 28, 18, 0, tzinfo=BERLIN),
        datetime(2026, 3, 29, 2, 30, tzinfo=BERLIN),
    )
    none = timedelta(0)
    assert startable(_local(_utc(2026, 3, 29, 0, 59)), spring, none, none)
    assert not startable(_local(_utc(2026, 3, 29, 1, 0)), spring, none, none)


def test_a_call_limit_window_to_midnight_holds_to_midnight(session, tenant_id) -> None:
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .values(call_mode="primary", max_concurrent_calls=1)
    )
    session.add(
        CallLimitWindow(
            tenant_id=tenant_id,
            weekday=SUNDAY,
            starts_at=time(22),
            ends_at=time(23),
            max_calls=3,
        )
    )
    session.commit()
    session.execute(
        text("UPDATE call_limit_windows SET ends_at = '24:00' WHERE tenant_id = :t"),
        {"t": tenant_id},
    )
    session.commit()
    # Sunday 2026-11-01, 23:59 CET.
    assert call_routing(session, tenant_id, _utc(2026, 11, 1, 22, 59)).call_limit == 3
    assert call_routing(session, tenant_id, _utc(2026, 11, 1, 23, 0)).call_limit == 1


def test_a_naive_time_is_refused_by_a_capacity_turn() -> None:
    with pytest.raises(ValueError):
        _turns()[0].contains(datetime(2026, 10, 25, 2, 10))  # noqa: DTZ001
