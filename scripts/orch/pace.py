"""Pacing core of the Orchestrator (successor of the /chain command).

Usage: py -3.14 scripts/orch/pace.py tick < state.json

Pure functions over one usage reading: how far the 5-hour window runs ahead of
its target, which pacing mode follows (with hysteresis), how many build threads
may work, whether a new brief may go out, whether a heavy step (deep review,
ledger batch) fits before the reset, and the weekly stop. Times are timezone-aware
UTC datetimes, percents are floats from 0 to 100. Stdlib only.

`tick` reads one JSON object on stdin (used_5h, resets_at, week_pct, weekly_stop,
reserved, prev_mode, prev_week_stopped, last_release, reading_at, working_opus,
working_sonnet, ship_working, next_item_route, next_item_trigger, now, and the
optional pin_mode: null or a mode name that replaces the computed mode) and prints
one JSON object (mode, ahead, used, mtr, wall, hold, release, reason, heavy_ok,
week_free, week_stopped, agents, line). `reserved` is in week points (6 per
released trigger item whose deep review has not ended), `last_release` may be
null, `now` defaults to the clock. Invalid input: exit code 2, one line on stderr.
"""

from __future__ import annotations

import json
import math
import sys
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

# --- Thresholds: a tuning PR changes numbers here only. ---
WINDOW_MIN = 300.0  # length of the 5-hour window in minutes
TARGET = 97.0  # window percent the pace aims at by the reset
SUPER_SLOW_ON = 15.0  # ahead above this: Super slow
SUPER_SLOW_STAY = 5.0  # Super slow stays while ahead is above this
SLOW_ON = 6.0
SLOW_STAY = 0.0
TURBO_ON = -20.0  # ahead below this (with the two conditions below): Turbo
TURBO_ON_MTR = 45.0
TURBO_STAY = -8.0
TURBO_STAY_MTR = 30.0
TURBO_WEEK_FREE = 8.0  # week points free needed to enter or keep Turbo
MAX_BUILD_THREADS = 3  # Maxi: at most 3 working build threads plus the ship lane
SUPER_SLOW_LANES = 1
SLOW_LANES = 2
TURBO_GAP_MIN = 10.0
NORMAL_GAP_MIN = 20.0
SLOW_GAP_MIN = 30.0
WALL_BASE = 96.0
WALL_PER_OPUS = 1.5
WALL_PER_SONNET = 0.5
RELEASE_WALL_MARGIN = 1.5  # a release keeps this distance below the new wall
FRESH_READING_MIN = 6.0  # a release needs a reading younger than this
STALE_HOLD_MIN = 15.0  # a reading older than this holds the round
TRIGGER_RESERVE = 6.0  # week points held per released trigger item
WEEK_STOP_ON = 3.0  # week_free below this sets the weekly stop
WEEK_STOP_OFF = 6.0  # the weekly stop lifts at this week_free
TRIGGER_WEEK_BASE = 6.0  # trigger release: base + per Opus thread + buffer
TRIGGER_WEEK_PER_OPUS = 3.0
TRIGGER_WEEK_BUFFER = 3.0
DEEP_REVIEW_COST = 40.0  # /code-review max, window points
LEDGER_BATCH_COST = 30.0
OPUS_BURN = 8.7  # window points per hour of one working Opus thread
SHIP_BURN = 1.0
ORCH_RATE = 1.5
HEAVY_HORIZON_MIN = 45.0  # other burners are counted over at most this long
HEAVY_BUFFER = 3.0
HEAVY_DEFER = timedelta(minutes=2)  # a heavy step that does not fit waits past reset
# Agents or subagents one session may run at once, by weekday (Monday 0).
AGENT_CAPS: dict[int, int | None] = {0: 10, 1: 5, 2: 5, 3: 5, 4: 8, 5: 8, 6: None}
BERLIN = ZoneInfo("Europe/Berlin")


class Mode(StrEnum):
    SUPER_SLOW = "SUPER_SLOW"
    SLOW = "SLOW"
    NORMAL = "NORMAL"
    TURBO = "TURBO"


LANES = {
    Mode.SUPER_SLOW: SUPER_SLOW_LANES,
    Mode.SLOW: SLOW_LANES,
    Mode.NORMAL: MAX_BUILD_THREADS,
    Mode.TURBO: MAX_BUILD_THREADS,
}
GAPS = {
    Mode.SUPER_SLOW: SLOW_GAP_MIN,
    Mode.SLOW: SLOW_GAP_MIN,
    Mode.NORMAL: NORMAL_GAP_MIN,
    Mode.TURBO: TURBO_GAP_MIN,
}


def _minutes(delta: timedelta) -> float:
    return delta.total_seconds() / 60


def window(used_5h: float, resets_at: datetime, now: datetime) -> tuple[float, float]:
    """(used, minutes to reset); a window past its reset counts as fresh."""
    if now >= resets_at:
        return 0.0, WINDOW_MIN
    return used_5h, _minutes(resets_at - now)


def ahead(used: float, mtr: float) -> float:
    """Points above the straight line from now to TARGET at the reset."""
    return used + mtr / 3 - TARGET


def next_mode(prev: Mode, ahead: float, mtr: float, week_free: float) -> Mode:
    if prev is Mode.SUPER_SLOW:
        if ahead > SUPER_SLOW_STAY:
            return Mode.SUPER_SLOW
        prev = Mode.SLOW  # leaving Super slow passes through the Slow check
    if ahead > SUPER_SLOW_ON:
        return Mode.SUPER_SLOW
    if ahead > SLOW_ON or (prev is Mode.SLOW and ahead > SLOW_STAY):
        return Mode.SLOW
    if week_free >= TURBO_WEEK_FREE and (
        (ahead < TURBO_ON and mtr >= TURBO_ON_MTR)
        or (prev is Mode.TURBO and ahead < TURBO_STAY and mtr >= TURBO_STAY_MTR)
    ):
        return Mode.TURBO
    return Mode.NORMAL


def lanes_for(mode: Mode) -> int:
    return LANES[mode]


def gap_for(mode: Mode) -> float:
    return GAPS[mode]


def wall(working_opus: int, working_sonnet: int) -> float:
    return WALL_BASE - WALL_PER_OPUS * working_opus - WALL_PER_SONNET * working_sonnet


def reserved_for(open_trigger_items: int) -> float:
    """Week points held for released trigger items whose deep review has not ended."""
    return TRIGGER_RESERVE * open_trigger_items


def week_free(week_pct: float, weekly_stop: float, reserved: float) -> float:
    return weekly_stop - week_pct - reserved


def week_stopped(prev_stopped: bool, week_free: float) -> bool:
    return week_free < (WEEK_STOP_OFF if prev_stopped else WEEK_STOP_ON)


def heavy_ok(
    used: float,
    mtr: float,
    other_opus: int,
    ship_working: bool,
    cost: float = DEEP_REVIEW_COST,
    orch_rate: float = ORCH_RATE,
) -> bool:
    """A heavy step fits before the reset; else defer it to heavy_at, never skip it."""
    other_burn = OPUS_BURN * other_opus + (SHIP_BURN if ship_working else 0) + orch_rate
    room = TARGET - used
    return room >= cost + other_burn * min(HEAVY_HORIZON_MIN, mtr) / 60 + HEAVY_BUFFER


def heavy_at(resets_at: datetime) -> datetime:
    """When a deferred heavy step runs."""
    return resets_at + HEAVY_DEFER


def hold_reason(
    used: float, working_opus: int, working_sonnet: int, reading_age_min: float
) -> str | None:
    if used >= wall(working_opus, working_sonnet):
        return "wall"
    if reading_age_min > STALE_HOLD_MIN:
        return "stale"
    return None


def release_ok(
    *,
    mode: Mode,
    used: float,
    working_opus: int,
    working_sonnet: int,
    last_release: datetime | None,
    reading_at: datetime,
    now: datetime,
    next_opus: bool,
    next_trigger: bool,
    week_free: float,
    week_stopped: bool,
) -> tuple[bool, str]:
    """Whether a new brief may go out now; the reason names the first failing check."""
    reading_age = _minutes(now - reading_at)
    hold = hold_reason(used, working_opus, working_sonnet, reading_age)
    if hold:
        return False, f"hold {hold}"
    working = working_opus + working_sonnet
    if working >= lanes_for(mode):
        return False, f"lanes {working}/{lanes_for(mode)}"
    if last_release is not None:
        left = gap_for(mode) - _minutes(now - last_release)
        if left > 0:
            return False, f"gap {math.ceil(left)}m left"
    if reading_age >= FRESH_READING_MIN or (
        last_release is not None and reading_at <= last_release
    ):
        return False, "stale reading"
    opus_after = working_opus + (1 if next_opus else 0)
    sonnet_after = working_sonnet + (0 if next_opus else 1)
    if used >= wall(opus_after, sonnet_after) - RELEASE_WALL_MARGIN:
        return False, "wall"
    if week_stopped:
        return False, "week stop"
    need = TRIGGER_WEEK_BASE + TRIGGER_WEEK_PER_OPUS * opus_after + TRIGGER_WEEK_BUFFER
    if next_trigger and week_free < need:
        return False, "week reserve"
    return True, "ok"


def agent_cap(now: datetime) -> int | None:
    """Agents at once for one session by the Berlin weekday; None means no limit."""
    return AGENT_CAPS[now.astimezone(BERLIN).weekday()]


def status(
    *,
    used_5h: float,
    resets_at: datetime,
    week_pct: float,
    weekly_stop: float,
    reserved: float,
    prev_mode: Mode,
    prev_week_stopped: bool,
    last_release: datetime | None,
    reading_at: datetime,
    working_opus: int,
    working_sonnet: int,
    ship_working: bool,
    next_item_route: str,
    next_item_trigger: bool,
    now: datetime,
    pin_mode: Mode | None = None,
) -> dict[str, Any]:
    """One tick: every derived value plus the ORCH-STATUS line; pin_mode wins over the pace."""
    used, mtr = window(used_5h, resets_at, now)
    ahd = ahead(used, mtr)
    free = week_free(week_pct, weekly_stop, reserved)
    stopped = week_stopped(prev_week_stopped, free)
    mode = pin_mode or next_mode(prev_mode, ahd, mtr, free)
    hold = hold_reason(used, working_opus, working_sonnet, _minutes(now - reading_at))
    release, reason = release_ok(
        mode=mode,
        used=used,
        working_opus=working_opus,
        working_sonnet=working_sonnet,
        last_release=last_release,
        reading_at=reading_at,
        now=now,
        # shortcut: anything not Sonnet counts as Opus (the heavier weight).
        next_opus="sonnet" not in next_item_route.lower(),
        next_trigger=next_item_trigger,
        week_free=free,
        week_stopped=stopped,
    )
    # The heavy step's own thread is not known here, so every working Opus counts.
    heavy = heavy_ok(used, mtr, working_opus, ship_working)
    agents = agent_cap(now)
    out: dict[str, Any] = {
        "mode": mode.value,
        "ahead": round(ahd, 2),
        "used": used,
        "mtr": round(mtr, 1),
        "wall": wall(working_opus, working_sonnet),
        "hold": hold,
        "release": release,
        "reason": reason,
        "heavy_ok": heavy,
        "week_free": free,
        "week_stopped": stopped,
        "agents": agents,
    }
    out["line"] = (
        f"ORCH-STATUS mode={mode.value} ahead={ahd:+.1f} used={used:g}"
        f" reset={resets_at.astimezone(UTC):%H:%M}Z"
        f" release={'yes' if release else 'no'} reason={reason.replace(' ', '-')}"
        f" lanes={working_opus + working_sonnet}/{lanes_for(mode)}"
        f" heavy={'yes' if heavy else 'no'} week={week_pct:g}/{weekly_stop:g}"
        f" agents={'nolimit' if agents is None else agents}"
    )
    return out


def _time(raw: object, key: str) -> datetime:
    if not isinstance(raw, str):
        raise ValueError(f"{key} must be an ISO time string")
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError(f"{key} needs a timezone")
    return value


def _number(raw: object, key: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise ValueError(f"{key} must be a number")
    return float(raw)


def _count(raw: object, key: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"{key} must be a whole number of 0 or more")
    return raw


def _flag(raw: object, key: str) -> bool:
    if not isinstance(raw, bool):
        raise ValueError(f"{key} must be true or false")
    return raw


def parse_tick(data: object) -> dict[str, Any]:
    """Validated keyword arguments for status() from one tick JSON object."""
    if not isinstance(data, dict):
        raise ValueError("input must be one JSON object")
    missing = {
        "used_5h",
        "resets_at",
        "week_pct",
        "weekly_stop",
        "reserved",
        "prev_mode",
        "prev_week_stopped",
        "last_release",
        "reading_at",
        "working_opus",
        "working_sonnet",
        "ship_working",
        "next_item_route",
        "next_item_trigger",
    } - data.keys()
    if missing:
        raise ValueError(f"missing keys: {', '.join(sorted(missing))}")
    if data["prev_mode"] not in Mode.__members__:
        raise ValueError(f"prev_mode must be one of {', '.join(Mode.__members__)}")
    if not isinstance(data["next_item_route"], str):
        raise ValueError("next_item_route must be a string")
    pin = data.get("pin_mode")
    if pin is not None and (not isinstance(pin, str) or pin not in Mode.__members__):
        raise ValueError(
            f"pin_mode must be null or one of {', '.join(Mode.__members__)}"
        )
    now = data.get("now")
    return {
        "used_5h": _number(data["used_5h"], "used_5h"),
        "resets_at": _time(data["resets_at"], "resets_at"),
        "week_pct": _number(data["week_pct"], "week_pct"),
        "weekly_stop": _number(data["weekly_stop"], "weekly_stop"),
        "reserved": _number(data["reserved"], "reserved"),
        "prev_mode": Mode(data["prev_mode"]),
        "prev_week_stopped": _flag(data["prev_week_stopped"], "prev_week_stopped"),
        "last_release": None
        if data["last_release"] is None
        else _time(data["last_release"], "last_release"),
        "reading_at": _time(data["reading_at"], "reading_at"),
        "working_opus": _count(data["working_opus"], "working_opus"),
        "working_sonnet": _count(data["working_sonnet"], "working_sonnet"),
        "ship_working": _flag(data["ship_working"], "ship_working"),
        "next_item_route": data["next_item_route"],
        "next_item_trigger": _flag(data["next_item_trigger"], "next_item_trigger"),
        "now": datetime.now(UTC) if now is None else _time(now, "now"),
        "pin_mode": None if pin is None else Mode(pin),
    }


def main(argv: list[str]) -> int:
    if argv != ["tick"]:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        args = parse_tick(json.loads(sys.stdin.read()))
    except ValueError as exc:  # json.JSONDecodeError is a ValueError
        print(f"pace: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(status(**args)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
