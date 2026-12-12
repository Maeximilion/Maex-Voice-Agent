"""Which call mode holds now (T-8.1, docs/02 §4).

The team chooses a mode on the tablet (`config.set_mode`), and weekly windows
of `call_mode_windows` hold one of their own, say the agent answers on Friday
evenings and only listens in by day. A window that began after the team's last
tap holds; the tap holds against one that began before, also after that window
ends, until the next window begins. The emergency stop beats every window.
Where windows overlap, the most cautious mode counts, as the lowest limit of
overlapping `call_limit_windows` (T-10.9).

Read wherever the mode decides something: whether the agent answers a call
(`domain/calls/routing.py`), whether an order waits for "Passt"
(`domain/ordering/confirm.py`), the status tool and the tablet's header.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo

from sqlalchemy import Text, cast, select
from sqlalchemy.orm import Session

from api.core import time as clock
from api.core.time import bound_clock, real_time
from api.domain.status.hours import weekday_of
from api.models import CallModeWindow, ServiceConfig, Tenant
from api.models.tenants import WINDOW_MODES

PAUSED = "paused"
# The modes of the switch and of a window, from the one in which the agent does
# the least to the one in which it does the most: one list, so a mode a window
# may hold always has a place in this order.
CAUTION = WINDOW_MODES


@dataclass(frozen=True)
class ModeNow:
    mode: str
    # When the window that holds the mode ends; None where the team's choice
    # or the emergency stop holds it.
    planned_until: datetime | None


def mode_at(
    session: Session,
    tenant: Tenant,
    config: ServiceConfig,
    now: datetime | None = None,
) -> ModeNow:
    if config.call_mode == PAUSED:
        return ModeNow(PAUSED, None)
    zone = clock.tz(tenant.timezone)
    local = (now or clock.utcnow()).astimezone(zone)
    # The columns, not the rows: a window to midnight ends at 24:00, which
    # Postgres stores and Python's time cannot hold. Its end is read as text
    # and becomes the next midnight (#682).
    windows = session.execute(
        select(
            CallModeWindow.starts_at,
            cast(CallModeWindow.ends_at, Text),
            CallModeWindow.call_mode,
        ).where(
            CallModeWindow.tenant_id == tenant.id,
            CallModeWindow.weekday == weekday_of(session, tenant.id, local.date()),
        )
    ).all()
    # shortcut: a window across midnight is two rows, and the 00:00 row ends a tap
    # made in the first; join the rows when the tablet gets a window editor.
    chosen = config.call_mode_chosen_at
    # Real times: a bound the spring change skips counts from the jump, where
    # the window starts or ends, for the tap as for the planned end.
    planned = [
        (mode, real_time(_end(local, ends, zone)))
        for starts, ends, mode in windows
        if window_holds(local, starts, ends, zone)
        and (
            chosen is None
            or real_time(datetime.combine(local.date(), starts, zone)) > chosen
        )
    ]
    if not planned:
        return ModeNow(config.call_mode, None)
    mode = min((m for m, _ in planned), key=CAUTION.index)
    # Of overlapping windows of that mode the latest end, whatever the row order.
    return ModeNow(mode, max(until for m, until in planned if m == mode))


def window_holds(local: datetime, starts: time, ends: str, zone: tzinfo) -> bool:
    """Does a weekly window of `local`'s date hold at `local`? `ends` is the
    column read as text ("24:00:00" is the next midnight). Compared in Python
    through `bound_clock`, not as `local.time()` in SQL, which drops the fold:
    a window ending in the repeated autumn hour would hold again (plan #1181 item 33)."""
    # In `zone` itself: bounds and time compare by wall clock only as one object.
    local = local.astimezone(zone)
    at = bound_clock(local)
    return datetime.combine(local.date(), starts, zone) <= at < _end(local, ends, zone)


def _end(local: datetime, ends: str, zone: tzinfo) -> datetime:
    """A window's end on the day of `local`; "24:00:00" is the next midnight."""
    if ends.startswith("24:"):
        return datetime.combine(local.date() + timedelta(days=1), time(0), zone)
    return datetime.combine(local.date(), time.fromisoformat(ends), zone)
