"""check_slot: is the requested time free, and if not, which two times in the same service?

A service is an opening window for `dinein` (lunch, evening). A start is
bookable at the earliest `reservation_lead_minutes` after opening and at the
latest `reservation_last_start_minutes` before closing (T-1.14, D12).
Alternatives come only from the service of the request; outside opening hours
the answer is "geschlossen", only in the morning before the first opening may
a later service of the same day step in.
"""

import uuid
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.core.errors import InvalidInput, NotFound
from api.core.time import utcnow
from api.domain.reservations.capacity import (
    CapacityWindow,
    booked_guests,
    capacity_windows,
)
from api.domain.reservations.spoken import WEEKDAYS, spoken_daytime, spoken_time
from api.domain.status.hours import (
    Window,
    load_hours,
    open_window_at,
    windows_for_day,
)
from api.models import ServiceConfig, Tenant
from api.schemas.reservations import SlotCheck

MAX_ALTERNATIVES = 2
# An alternative is announced without a day ("halb zwei"), the guest hears the
# reading closest to the request. It is unambiguous only below six hours of
# distance: the other half of the clock (+-12 h) is then further away, any other
# day (+-24 h) anyway. Otherwise Sunday 21:30 would come up as "halb zehn" on the
# closed day (finding T-5.2, reservierung_0027) and at half past midnight the
# lunch as "halb zwei" (review PR #152). Not an opening hour but a rule of the
# announcement. Further away (in the morning for the evening) the sentence names
# the time of day.
UNAMBIGUOUS = timedelta(hours=6)
DINEIN = "dinein"
ASK_OTHER_TIME = "Zu welcher anderen Uhrzeit passt es Ihnen?"


def check_slot(
    session: Session,
    tenant_id: uuid.UUID,
    reserved_for: datetime,
    party_size: int,
    now: datetime | None = None,
) -> SlotCheck:
    # One query instead of two: the hot path needs time zone and margins (D12).
    row = session.execute(
        select(Tenant, ServiceConfig)
        .join(ServiceConfig, ServiceConfig.tenant_id == Tenant.id)
        .where(Tenant.id == tenant_id)
    ).first()
    if row is None:
        raise NotFound("Mandant unbekannt")
    tenant, config = row
    now = now or utcnow()
    if reserved_for <= now:
        raise InvalidInput(
            "Zeitpunkt liegt in der Vergangenheit",
            say="Dieser Zeitpunkt ist schon vorbei.",
        )

    zone = ZoneInfo(tenant.timezone)
    local = reserved_for.astimezone(zone)
    # Windows of the previous day reach across midnight (18:00 to 01:00), hence both days.
    yesterday, today = local.date() - timedelta(days=1), local.date()

    hours = load_hours(session, tenant_id, yesterday, days=2)
    today_services = windows_for_day(hours, today, DINEIN, zone)
    services = windows_for_day(hours, yesterday, DINEIN, zone) + today_services
    windows = [
        w
        for d in (yesterday, today)
        for w in capacity_windows(session, tenant_id, d, zone)
    ]
    booked = booked_guests(session, tenant_id, windows)
    lead = timedelta(minutes=config.reservation_lead_minutes)
    last = timedelta(minutes=config.reservation_last_start_minutes)

    def startable(at: datetime, service: Window) -> bool:
        # The closing time itself is never a start, even with a margin of 0 minutes.
        opens, closes = service
        return opens + lead <= at <= closes - last and at < closes

    def fits(at: datetime, service: Window) -> bool:
        if not startable(at, service):
            return False
        window = _window_for(windows, at)
        if window is None:
            return False
        return booked[window] + party_size <= window.max_guests

    def free_slots(service: Window) -> list[datetime]:
        return [
            slot
            for window in windows
            for slot in window.grid()
            if slot != local and slot > now and fits(slot, service)
        ]

    service = open_window_at(hours, local, DINEIN, zone)
    if service is not None and fits(local, service):
        return SlotCheck(available=True)

    # Measured in UTC: Python subtracts two times of the same ZoneInfo as wall time,
    # at the clock change the limit would otherwise be off by one hour.
    wish_utc = local.astimezone(UTC)

    def distance(slot: datetime) -> timedelta:
        return abs(slot.astimezone(UTC) - wish_utc)

    if service is not None:
        candidates = [s for s in free_slots(service) if distance(s) < UNAMBIGUOUS]
        candidates.sort(key=lambda slot: (distance(slot), slot))
        chosen = candidates[:MAX_ALTERNATIVES]
        if startable(local, service):
            say = _say_full(local, chosen)
        else:
            say = _say_with_options(
                f"Um {spoken_time(local)} können wir leider keinen Tisch reservieren.",
                local,
                chosen,
            )
        return _unavailable(chosen, say)

    # Closed day or closed special day: the guest should hear that instead of trying
    # other times on the same day (review PR #152). Not if the request still lies
    # in the window of the previous evening (Monday 00:30 after Sunday).
    if not today_services:
        return _unavailable(
            [], f"Am {WEEKDAYS[local.weekday()]} haben wir leider geschlossen."
        )

    if _is_morning(local, services, today_services):
        for later in today_services:
            chosen = free_slots(later)[:MAX_ALTERNATIVES]
            if chosen:
                return _unavailable(
                    chosen,
                    _say_with_options(
                        f"Um {spoken_time(local)} haben wir noch geschlossen.",
                        local,
                        chosen,
                    ),
                )
        # The whole day is full: the guest should hear that, not just "geschlossen"
        # and then "nichts frei" for every time they name (review PR #158).
        return _unavailable(
            [],
            f"Um {spoken_time(local)} haben wir noch geschlossen, "
            "und an dem Tag ist leider nichts mehr frei.",
        )

    # D12: between two services and after the last one no alternative from
    # another service, the guest names a time themselves.
    return _unavailable(
        [], f"Um {spoken_time(local)} haben wir leider geschlossen. {ASK_OTHER_TIME}"
    )


def _is_morning(local: datetime, services: list[Window], today: list[Window]) -> bool:
    """Before the day's first opening and closer to it than to the previous closing.

    Tuesday 01:00 after a Monday evening until 01:00 is night, not morning (D12).
    Without a window on the previous day (closed day) midnight counts as the last
    closing, otherwise 01:00 after the closed day would be a morning (review PR
    #158). Calculated in UTC like `distance`, otherwise the limit would be off by
    one hour at the clock change.
    """
    wish = local.astimezone(UTC)
    first_open = today[0][0].astimezone(UTC)
    if wish >= first_open:
        return False
    closed_before = [
        c.astimezone(UTC) for _, c in services if c.astimezone(UTC) <= wish
    ]
    if closed_before:
        last_close = max(closed_before)
    else:
        midnight = datetime.combine(local.date(), time(0), tzinfo=local.tzinfo)
        last_close = midnight.astimezone(UTC)
    return first_open - wish < wish - last_close


def _window_for(windows: list[CapacityWindow], at: datetime) -> CapacityWindow | None:
    return next((w for w in windows if w.contains(at)), None)


def _unavailable(chosen: list[datetime], say: str) -> SlotCheck:
    return SlotCheck(
        available=False,
        alternatives=[slot.astimezone(UTC) for slot in chosen],
        say=say,
    )


def _say_full(wish: datetime, alternatives: list[datetime]) -> str:
    if not alternatives:
        # Not "an dem Tag": the search only covers the distance in which the
        # announcement is unambiguous; a time further away may still be free (PR #152).
        return f"Um {spoken_time(wish)} ist leider nichts frei, auch nicht kurz davor oder danach."
    return _say_with_options(
        f"Um {spoken_time(wish)} ist leider voll.", wish, alternatives
    )


def _say_with_options(
    lead_in: str, wish: datetime, alternatives: list[datetime]
) -> str:
    if not alternatives:
        return f"{lead_in} {ASK_OTHER_TIME}"
    options = " oder ".join(_spoken_options(wish, alternatives))
    return f"{lead_in} {options[0].upper() + options[1:]} ginge."


def _spoken_options(wish: datetime, alternatives: list[datetime]) -> list[str]:
    """From six hours of distance with the time of day, each time of day only once."""
    parts, previous = [], None
    for slot in alternatives:
        if abs(slot.astimezone(UTC) - wish.astimezone(UTC)) < UNAMBIGUOUS:
            parts.append(spoken_time(slot))
            previous = None
            continue
        daytime, clock = spoken_daytime(slot).split(" ", 1)
        parts.append(clock if daytime == previous else f"{daytime} {clock}")
        previous = daytime
    return parts
