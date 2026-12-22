"""Opening windows from opening_hours and special_days. Pure functions over loaded rows.

A window is a pair of timezone-aware datetimes [opens, closes). If closes_at
does not end after opens_at (e.g. 18:00 to 01:00), the window reaches into
the following day.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.models import OpeningHours, SpecialDay
from api.models.tenants import SERVICES

Window = tuple[datetime, datetime]

LOOKAHEAD_DAYS = 14


@dataclass(frozen=True)
class HoursData:
    regular: tuple[OpeningHours, ...]
    special: dict[date, SpecialDay]


def load_hours(
    session: Session, tenant_id: uuid.UUID, start: date, days: int = LOOKAHEAD_DAYS
) -> HoursData:
    regular = tuple(
        session.scalars(
            select(OpeningHours).where(OpeningHours.tenant_id == tenant_id)
        ).all()
    )
    special_rows = session.scalars(
        select(SpecialDay).where(
            SpecialDay.tenant_id == tenant_id,
            SpecialDay.date >= start - timedelta(days=1),
            SpecialDay.date <= start + timedelta(days=days),
        )
    ).all()
    return HoursData(regular=regular, special={row.date: row for row in special_rows})


def _window(day: date, opens: time, closes: time, zone: ZoneInfo) -> Window:
    start = datetime.combine(day, opens, tzinfo=zone)
    end_day = day + timedelta(days=1) if closes <= opens else day
    return start, datetime.combine(end_day, closes, tzinfo=zone)


def windows_for_day(
    data: HoursData, day: date, service: str, zone: ZoneInfo
) -> list[Window]:
    """Special day beats weekday: closed means no windows, special hours apply to all services."""
    special = data.special.get(day)
    if special is not None:
        if special.closed:
            return []
        if special.opens_at is not None and special.closes_at is not None:
            return [_window(day, special.opens_at, special.closes_at, zone)]
    return sorted(
        _window(day, row.opens_at, row.closes_at, zone)
        for row in data.regular
        if row.service == service and row.weekday == day.weekday()
    )


def open_window_at(
    data: HoursData, now: datetime, service: str, zone: ZoneInfo
) -> Window | None:
    """The window that now lies in. Also checks the previous day, because windows reach across midnight."""
    local = now.astimezone(zone)
    for day in (local.date() - timedelta(days=1), local.date()):
        for opens, closes in windows_for_day(data, day, service, zone):
            if opens <= local < closes:
                return opens, closes
    return None


def next_opening(
    data: HoursData,
    now: datetime,
    services: Iterable[str],
    zone: ZoneInfo,
    days: int = LOOKAHEAD_DAYS,
) -> datetime | None:
    local = now.astimezone(zone)
    candidates: list[datetime] = []
    for offset in range(days + 1):
        day = local.date() + timedelta(days=offset)
        for service in services:
            candidates.extend(
                opens
                for opens, _ in windows_for_day(data, day, service, zone)
                if opens > local
            )
        if candidates:
            return min(candidates)
    return None


def all_services() -> tuple[str, ...]:
    return SERVICES
