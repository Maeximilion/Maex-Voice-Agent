"""Reservations of the current business day (docs/06 §3, column "Heute").

Read-only. The operations view shows confirmed reservations exclusively: per
CLAUDE.md §2 rule 3 a draft is not a booking and must not look like one on the
tablet.

The day is the business day from core/time.py, not the calendar day: a
reservation at 00:30 belongs to the evening before, the way kitchen and till
count.
"""

import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.core.time import business_day, business_day_bounds_utc
from api.models import Reservation
from api.schemas.gui import TodayReservation

CONFIRMED = "confirmed"


def _window(tz_name: str, now: datetime | None) -> tuple[datetime, datetime]:
    return business_day_bounds_utc(business_day(now, tz_name), tz_name)


def _filters(tenant_id: uuid.UUID, start: datetime, end: datetime) -> tuple:
    return (
        Reservation.tenant_id == tenant_id,
        Reservation.status == CONFIRMED,
        Reservation.deleted_at.is_(None),
        Reservation.reserved_for >= start,
        Reservation.reserved_for < end,
    )


def list_today(
    session: Session,
    tenant_id: uuid.UUID,
    tz_name: str,
    now: datetime | None = None,
) -> list[TodayReservation]:
    """Confirmed reservations of the business day, ascending by time."""
    start, end = _window(tz_name, now)
    rows = session.scalars(
        select(Reservation)
        .where(*_filters(tenant_id, start, end))
        .order_by(Reservation.reserved_for, Reservation.created_at)
    ).all()
    return [
        TodayReservation(
            reservation_id=row.id,
            status=CONFIRMED,
            reserved_for=row.reserved_for,
            party_size=row.party_size,
            guest_name=row.guest_name,
            phone=row.phone,
            note=row.note,
        )
        for row in rows
    ]


def today_change_token(
    session: Session,
    tenant_id: uuid.UUID,
    tz_name: str,
    now: datetime | None = None,
) -> str:
    """Cheap fingerprint of the same set for the event stream (gui/sse.py).

    Count plus the most recent updated_at: a new, changed or cancelled
    reservation alters at least one of the two values. Deliberately via the
    database instead of an in-process channel, because sim/ and later the
    telephony write from their own processes too - the tablet view must see their
    bookings just like those of the API.
    """
    start, end = _window(tz_name, now)
    count, newest = session.execute(
        select(func.count(Reservation.id), func.max(Reservation.updated_at)).where(
            *_filters(tenant_id, start, end)
        )
    ).one()
    return f"{count}:{newest.isoformat() if newest else '-'}"
