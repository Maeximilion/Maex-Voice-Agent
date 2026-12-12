"""Zeit-Helfer: UTC speichern, in der Mandanten-Zeitzone rechnen, Betriebstag statt Kalendertag."""

import calendar
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from api.config import settings

# Annahme (docs/01_STATUS.md): Der Betriebstag beginnt um 05:00 Ortszeit. Eine Bestellung
# um 00:30 gehört damit noch zum Vortag, so wie Küche und Kasse den Abend abrechnen.
DAY_STARTS_AT = time(5, 0)


def tz(name: str | None = None) -> ZoneInfo:
    return ZoneInfo(name or settings.tenant_timezone)


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_local(dt: datetime, tz_name: str | None = None) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime: Zeiten werden nur mit Zeitzone verarbeitet")
    return dt.astimezone(tz(tz_name))


def to_utc(dt: datetime, tz_name: str | None = None) -> datetime:
    """Naive Werte gelten als Ortszeit des Mandanten (z. B. aus der GUI)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz(tz_name))
    return dt.astimezone(UTC)


def bound_clock(local: datetime) -> datetime:
    """`local` as the bounds of its zone's weekly windows compare with it.

    Datetimes of one zone compare by wall clock, blind to offset and fold, and
    window bounds are built with fold 0: a bound in the hour the autumn change
    repeats means its first pass. In the second pass the wall clock would put
    a 02:30 end ahead again, so that hour compares in UTC. Everywhere else the
    wall clock is right, also for a bound in the spring gap, which it puts at
    the jump (in UTC a 02:30 end would hold until 03:30 summer time).
    """
    # The second pass reads a smaller offset than the first; a skipped time
    # with fold 1 reads a larger one and stays a wall time.
    first, offset = local.replace(fold=0).utcoffset(), local.utcoffset()
    if local.fold and first is not None and offset is not None and offset < first:
        return local.astimezone(UTC)
    return local


def skipped(local: datetime) -> bool:
    """Is `local` a wall time the spring change skips (02:30 on the spring
    night)? Read with the summer offset it lies before the read with the
    winter offset, which only happens in a gap."""
    return local.tzinfo is not None and local.replace(fold=1).astimezone(
        UTC
    ) < local.replace(fold=0).astimezone(UTC)


def real_time(local: datetime) -> datetime:
    """A wall time the spring change skips, moved to the jump: the first real
    time after it (02:30 on the spring night becomes 03:00 summer time, where a
    window ending or opening at 02:30 ends or opens). Any other time comes
    back as it is. For a bound that leaves its zone: said, reported, sent to
    SQL or measured in UTC. A wall-clock compare through `bound_clock` puts
    such a bound at the jump already."""
    zone = local.tzinfo
    if zone is None or not skipped(local):
        return local
    early = local.replace(fold=1).astimezone(UTC)
    late = local.replace(fold=0).astimezone(UTC)
    wall = local.replace(tzinfo=None)
    # The first whole second of the gap whose wall time reaches `local`.
    low, high = 0, int((late - early).total_seconds())
    while low < high:
        middle = (low + high) // 2
        reading = (early + timedelta(seconds=middle)).astimezone(zone)
        if reading.replace(tzinfo=None) >= wall:
            high = middle
        else:
            low = middle + 1
    return (early + timedelta(seconds=low)).astimezone(zone)


def add_months(day: date, months: int) -> date:
    """The same day `months` later, or the last day of a month without it (a
    period in months under Regulation 1182/71, the deadline of Art. 12(3) GDPR)."""
    months += day.month - 1
    year, month = day.year + months // 12, months % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def business_day(
    dt: datetime | None = None,
    tz_name: str | None = None,
    day_starts_at: time = DAY_STARTS_AT,
) -> date:
    local = to_local(dt or utcnow(), tz_name)
    if local.time() < day_starts_at:
        return local.date() - timedelta(days=1)
    return local.date()


def business_day_bounds_utc(
    day: date,
    tz_name: str | None = None,
    day_starts_at: time = DAY_STARTS_AT,
) -> tuple[datetime, datetime]:
    """[Beginn, Ende) des Betriebstags in UTC, korrekt über Sommerzeit-Umstellungen hinweg."""
    zone = tz(tz_name)
    start = datetime.combine(day, day_starts_at, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), day_starts_at, tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)
