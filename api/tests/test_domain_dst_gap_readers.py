"""Readers of a bound the spring change skips (plan #1181 item 35).

On the spring night (Sunday 2026-03-29) the clock jumps from 02:00 CET to
03:00 CEST. An opening or close set at 02:30 is read at the jump (01:00Z), as
the windows decide it (`api/core/time.py` `real_time`), not at 02:30 with the
winter offset (01:30Z): the silent-bridge alarm, the running night of the
weekly save, and the tables a change of a date's hours held before.
"""

import uuid
from datetime import UTC, date, datetime, time

import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session

from api.config import settings
from api.core.errors import FieldErrors
from api.domain.status import staff_changes as staff
from api.domain.status import weekly
from api.domain.status.bridge import silence
from api.domain.status.staff_changes import DayHours
from api.domain.status.weekly import Span
from api.models import OpeningHours, Reservation, Tenant
from scripts.seed import seed

SATURDAY, SUNDAY = 5, 6
NIGHT = date(2026, 3, 28)  # Saturday before the spring change
BEFORE = datetime(2026, 3, 20, 10, 0, tzinfo=UTC)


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


def test_the_bridge_alarm_counts_from_the_jump(session, tenant_id, monkeypatch) -> None:
    monkeypatch.setattr(settings, "kitchen_bridge_tenant_id", str(tenant_id))
    monkeypatch.setattr(settings, "alarm_bridge_silent_minutes", 5)
    # Sunday pickup from 02:30, which never comes: it opens at the jump, and a
    # bridge that never polled is silent five minutes later, not 35.
    session.execute(
        delete(OpeningHours).where(
            OpeningHours.tenant_id == tenant_id,
            OpeningHours.weekday == SUNDAY,
            OpeningHours.service == "pickup",
        )
    )
    session.add(
        OpeningHours(
            tenant_id=tenant_id,
            weekday=SUNDAY,
            service="pickup",
            opens_at=time(2, 30),
            closes_at=time(10),
        )
    )
    session.commit()
    tenant = session.get(Tenant, tenant_id)
    assert silence(session, tenant, _utc(2026, 3, 29, 1, 2)) is None
    assert silence(session, tenant, _utc(2026, 3, 29, 1, 6)) is not None


def test_a_night_ended_at_the_jump_blocks_no_weekly_save(session, tenant_id) -> None:
    # Saturday's own hours run to 02:30: the night ends at the jump. At 03:10
    # summer time a weekly Sunday from 02:00 meets no running night.
    night = DayHours(opens=time(18), closes=time(2, 30))
    assert staff.set_day_hours(session, tenant_id, NIGHT, night, BEFORE, overnight=True)
    early = {"pickup": [Span(time(2), time(10))]}

    def save(at: datetime) -> bool:
        seen = weekly.token(weekly.week(session, tenant_id)[SUNDAY])
        return weekly.set_weekday(session, tenant_id, SUNDAY, early, seen, now=at)

    with pytest.raises(FieldErrors):
        save(_utc(2026, 3, 29, 0, 50))  # 01:50 CET, the night still runs
    assert save(_utc(2026, 3, 29, 1, 10))


def _table(session, tenant_id, at: datetime, off_hours: bool) -> None:
    session.add(
        Reservation(
            tenant_id=tenant_id,
            source="tablet",
            status="confirmed",
            guest_name="Gast",
            phone="+4972215551234",
            party_size=2,
            reserved_for=at,
            idempotency_key=uuid.uuid4().hex,
            off_hours=off_hours,
        )
    )
    session.commit()


def _calls(session, tenant_id, day: date, before: DayHours) -> list[datetime]:
    calls = staff.bookings_outside_hours(
        session,
        tenant_id,
        day,
        DayHours(closed=True),
        "Europe/Berlin",
        before=before,
        now=BEFORE,
    )
    return [call.at.astimezone(UTC) for call in calls]


def test_a_table_after_the_jump_was_not_held_by_a_0230_close(
    session, tenant_id
) -> None:
    # A table at 03:10 summer time booked outside the hours: the night that
    # closes at 02:30 ended at the jump and never held it, so closing the date
    # has no guest of that night to call about it. A table inside the night
    # (01:50 CET) is still listed.
    _table(session, tenant_id, _utc(2026, 3, 29, 1, 10), off_hours=True)
    _table(session, tenant_id, _utc(2026, 3, 29, 0, 50), off_hours=False)
    before = DayHours(opens=time(18), closes=time(2, 30))
    assert _calls(session, tenant_id, NIGHT, before) == [_utc(2026, 3, 29, 0, 50)]


def test_a_table_after_the_jump_is_held_by_a_0230_opening(session, tenant_id) -> None:
    # Sunday's own hours from 02:30, which open at the jump: a table at 03:10
    # summer time was held, and closing the date lists its guest.
    _table(session, tenant_id, _utc(2026, 3, 29, 1, 10), off_hours=False)
    before = DayHours(opens=time(2, 30), closes=time(10))
    sunday = date(2026, 3, 29)
    assert _calls(session, tenant_id, sunday, before) == [_utc(2026, 3, 29, 1, 10)]
