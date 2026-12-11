"""Pacing core of the Orchestrator (successor of the /chain command).

Usage: py -3.14 scripts/orch/pace.py tick < state.json

Pure functions over one usage reading: how far the round runs ahead of its
target, which pacing mode follows (with hysteresis), how many build threads may
work, whether a new brief may go out, whether a heavy step (deep review, ledger
batch) fits, and the weekly stop. Times are timezone-aware UTC datetimes, percents
are floats from 0 to 100. Stdlib only.

Two plan profiles (#1193), chosen by the plan name or pinned: `max` paces the
5-hour window (the rules from before #1193, unchanged); `ultra` paces a daily
budget of the weekly limit (DAY_SHARES) and keeps the 5-hour wall only while
get_usage lists that window.

`tick` reads one JSON object on stdin (used_5h, resets_at, week_pct, weekly_stop,
reserved, prev_mode, prev_week_stopped, last_release, reading_at, working_opus,
working_sonnet, ship_working, next_item_route, next_item_trigger, now, and the
optional keys pin_mode (null or a mode name that replaces the computed mode),
plan (get_usage's plan name), profile (null, "ultra" or "max": a pinned profile),
week_resets_at (the weekly reset; the ultra profile needs it), five_listed
(whether get_usage listed the 5-hour window, default true), heavy_granted and
record) and prints one JSON object (mode, ahead, used, mtr, wall, hold, release,
reason, heavy_ok, week_free, week_stopped, agents, profile, cap, day_end, unpin,
record_error, line). `reserved` is in week points (6 per released trigger item
whose deep review has not ended), `last_release` may be null, `now` defaults to
the clock. With `record: true` the tick also appends a row to the burn log and
feeds the usage gate (record()). Invalid input: exit code 2, one line on stderr.
"""

from __future__ import annotations

import csv
import json
import math
import os
import sys
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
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
# /code-review max in window points; a cheaper heavy step fits whenever this one does.
DEEP_REVIEW_COST = 40.0
OPUS_BURN = 8.7  # window points per hour of one working Opus thread
SHIP_BURN = 1.0
ORCH_RATE = 1.5
HEAVY_HORIZON_MIN = 45.0  # other burners are counted over at most this long
HEAVY_BUFFER = 3.0
# Agents or subagents one session may run at once, by weekday (Monday 0).
AGENT_CAPS: dict[int, int | None] = {0: 10, 1: 5, 2: 5, 3: 5, 4: 8, 5: 8, 6: None}
BERLIN = ZoneInfo("Europe/Berlin")

# --- The ultra profile (#1193): a daily budget of the weekly limit. Start values; #1194 tunes them. ---
WEEK_TARGET = 95.0  # week percent the schedule reaches at the weekly reset
# Share of WEEK_TARGET per Berlin weekday (Monday 0), in percent; sums to 100.
DAY_SHARES: dict[int, float] = {
    0: 50.0,
    1: 6.25,
    2: 6.25,
    3: 6.25,
    4: 25.0,
    5: 6.25,
    6: 0.0,
}
WEEK_LEN = timedelta(days=7)
U_SUPER_SLOW_ON = 6.0
U_SUPER_SLOW_STAY = 3.0
U_SLOW_ON = 3.0
U_SLOW_STAY = 0.0
U_TURBO_ON = -5.0
U_TURBO_STAY = -2.0  # also where a pinned Turbo ends and Auto takes over
U_ULTRA_ON = -15.0
U_ULTRA_STAY = -10.0  # also where a pinned Ultra ends and Auto takes over
U_SLOW_GAP_MIN = 20.0
U_ULTRA_GAP_MIN = 5.0
HEAVY_WEEK_COST = 1.0  # /code-review max in week points
HEAVY_WEEK_BUFFER = 0.5
OPUS_WEEK_BURN = (
    1.0  # week points per hour of one working Opus lane (guess until #1194 measures it)
)
SHIP_WEEK_BURN = 0.2
ORCH_WEEK_RATE = 0.2
PROFILES = ("ultra", "max")


class Mode(StrEnum):
    SUPER_SLOW = "SUPER_SLOW"
    SLOW = "SLOW"
    NORMAL = "NORMAL"
    TURBO = "TURBO"
    ULTRA = "ULTRA"


# The max profile has no Ultra mode of its own: a pinned Ultra runs as Turbo there.
LANES = {
    Mode.SUPER_SLOW: SUPER_SLOW_LANES,
    Mode.SLOW: SLOW_LANES,
    Mode.NORMAL: MAX_BUILD_THREADS,
    Mode.TURBO: MAX_BUILD_THREADS,
    Mode.ULTRA: MAX_BUILD_THREADS,
}
GAPS = {
    Mode.SUPER_SLOW: SLOW_GAP_MIN,
    Mode.SLOW: SLOW_GAP_MIN,
    Mode.NORMAL: NORMAL_GAP_MIN,
    Mode.TURBO: TURBO_GAP_MIN,
    Mode.ULTRA: TURBO_GAP_MIN,
}
# Lanes 4 and 5 exist only for Turbo and Ultra.
U_LANES = {
    Mode.SUPER_SLOW: 1,
    Mode.SLOW: 2,
    Mode.NORMAL: 3,
    Mode.TURBO: 4,
    Mode.ULTRA: 5,
}
U_GAPS = {
    Mode.SUPER_SLOW: SLOW_GAP_MIN,
    Mode.SLOW: U_SLOW_GAP_MIN,
    Mode.NORMAL: NORMAL_GAP_MIN,
    Mode.TURBO: TURBO_GAP_MIN,
    Mode.ULTRA: U_ULTRA_GAP_MIN,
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


def week_free(week_pct: float, weekly_stop: float, reserved: float) -> float:
    return weekly_stop - week_pct - reserved


def week_stopped(prev_stopped: bool, week_free: float) -> bool:
    return week_free < (WEEK_STOP_OFF if prev_stopped else WEEK_STOP_ON)


def heavy_ok(
    used: float,
    mtr: float,
    other_opus: int,
    ship_working: bool,
) -> bool:
    """A deep review fits before the reset; else the head defers it to just after the reset."""
    other_burn = OPUS_BURN * other_opus + (SHIP_BURN if ship_working else 0) + ORCH_RATE
    need = (
        DEEP_REVIEW_COST + other_burn * min(HEAVY_HORIZON_MIN, mtr) / 60 + HEAVY_BUFFER
    )
    return TARGET - used >= need


def hold_reason(
    used: float,
    working_opus: int,
    working_sonnet: int,
    reading_age_min: float,
    *,
    five_listed: bool = True,
    over_budget: bool = False,
) -> str | None:
    if over_budget:
        return "budget"
    if five_listed and used >= wall(working_opus, working_sonnet):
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
    lanes: int | None = None,
    gap: float | None = None,
    five_listed: bool = True,
    over_budget: bool = False,
) -> tuple[bool, str]:
    """Whether a new brief may go out now; the reason names the first failing check.

    lanes and gap default to the max profile's values for the mode.
    """
    lanes = lanes_for(mode) if lanes is None else lanes
    gap = gap_for(mode) if gap is None else gap
    reading_age = _minutes(now - reading_at)
    hold = hold_reason(
        used,
        working_opus,
        working_sonnet,
        reading_age,
        five_listed=five_listed,
        over_budget=over_budget,
    )
    if hold:
        return False, f"hold {hold}"
    working = working_opus + working_sonnet
    if working >= lanes:
        return False, f"lanes {working}/{lanes}"
    if last_release is not None:
        left = gap - _minutes(now - last_release)
        if left > 0:
            return False, f"gap {math.ceil(left)}m left"
    if reading_age >= FRESH_READING_MIN or (
        last_release is not None and reading_at <= last_release
    ):
        return False, "stale reading"
    opus_after = working_opus + (1 if next_opus else 0)
    sonnet_after = working_sonnet + (0 if next_opus else 1)
    if five_listed and used >= wall(opus_after, sonnet_after) - RELEASE_WALL_MARGIN:
        return False, "wall"
    if week_stopped:
        return False, "week stop"
    need = TRIGGER_WEEK_BASE + TRIGGER_WEEK_PER_OPUS * opus_after + TRIGGER_WEEK_BUFFER
    if next_trigger and week_free < need:
        return False, "week reserve"
    return True, "ok"


def profile_for(plan: str | None, pinned: str | None) -> str:
    """A pinned profile wins; else the Ultra plan paces by the week, any other plan by the 5-hour window."""
    if pinned is not None:
        return pinned
    return "ultra" if plan is not None and plan.strip().lower() == "ultra" else "max"


def _next_midnight(t: datetime) -> datetime:
    """The first Berlin midnight after t."""
    day = t.astimezone(BERLIN).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, tzinfo=BERLIN)


def day_spans(start: datetime, end: datetime) -> list[tuple[datetime, datetime, int]]:
    """The Berlin days of the week [start, end) as (from, to, weekday).

    A part day after the reset joins the next day: the evening after a Sunday reset is Monday's.
    """
    local = start.astimezone(BERLIN)
    cut = _next_midnight(start)
    if (local.hour, local.minute, local.second, local.microsecond) != (0, 0, 0, 0):
        cut = _next_midnight(cut)
    spans: list[tuple[datetime, datetime, int]] = []
    begin = start
    while begin < end:
        stop = min(cut, end)
        weekday = (stop - timedelta(microseconds=1)).astimezone(BERLIN).weekday()
        spans.append((begin, stop, weekday))
        begin, cut = stop, _next_midnight(stop)
    return spans


def day_share(weekday: int) -> float:
    return WEEK_TARGET * DAY_SHARES[weekday] / 100


def week_window(week_resets_at: datetime, now: datetime) -> tuple[datetime, datetime]:
    """(start, end) of the week holding now; a reset already passed rolls on by whole weeks."""
    end = week_resets_at
    while now >= end:
        end += WEEK_LEN
    while now < end - WEEK_LEN:
        end -= WEEK_LEN
    return end - WEEK_LEN, end


def budget(week_resets_at: datetime, now: datetime) -> tuple[float, float, datetime]:
    """(line now, today's cap, end of today): each day's share spread evenly over its hours."""
    start, end = week_window(week_resets_at, now)
    line = cap = 0.0
    day_end = end
    for begin, stop, weekday in day_spans(start, end):
        share = day_share(weekday)
        if now >= stop:
            line += share
            cap += share
        elif now >= begin:
            line += share * (now - begin) / (stop - begin)
            cap += share
            day_end = stop
    return line, cap, day_end


def ultra_mode(prev: Mode, ahead: float) -> Mode:
    """The ultra profile's mode by ahead in week points, with hysteresis."""
    if prev is Mode.SUPER_SLOW:
        if ahead > U_SUPER_SLOW_STAY:
            return Mode.SUPER_SLOW
        prev = Mode.SLOW  # leaving Super slow passes through the Slow check
    if prev is Mode.ULTRA:
        if ahead < U_ULTRA_STAY:
            return Mode.ULTRA
        prev = Mode.TURBO  # leaving Ultra passes through the Turbo check
    if ahead > U_SUPER_SLOW_ON:
        return Mode.SUPER_SLOW
    if ahead > U_SLOW_ON or (prev is Mode.SLOW and ahead > U_SLOW_STAY):
        return Mode.SLOW
    if ahead < U_ULTRA_ON:
        return Mode.ULTRA
    if ahead < U_TURBO_ON or (prev is Mode.TURBO and ahead < U_TURBO_STAY):
        return Mode.TURBO
    return Mode.NORMAL


def pin_ends(pin: Mode | None, ahead: float) -> bool:
    """A fast mode pinned in the ultra profile returns to Auto by itself at its exit border."""
    if pin is Mode.ULTRA:
        return ahead >= U_ULTRA_STAY
    if pin is Mode.TURBO:
        return ahead >= U_TURBO_STAY
    return False


def heavy_week_ok(
    week_pct: float, cap: float, other_opus: int, ship_working: bool
) -> bool:
    """A deep review fits under today's cap; else it waits for the next day."""
    other = (
        OPUS_WEEK_BURN * other_opus
        + (SHIP_WEEK_BURN if ship_working else 0)
        + ORCH_WEEK_RATE
    )
    need = HEAVY_WEEK_COST + other * HEAVY_HORIZON_MIN / 60 + HEAVY_WEEK_BUFFER
    return cap - week_pct >= need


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
    plan: str | None = None,
    profile: str | None = None,
    week_resets_at: datetime | None = None,
    five_listed: bool = True,
) -> dict[str, Any]:
    """One tick: every derived value plus the ORCH-STATUS line; pin_mode wins over the pace."""
    prof = profile_for(plan, profile)
    if prof == "ultra" and week_resets_at is None:
        prof = "max"  # shortcut: no weekly reset to build the day budget from, so today's pacing holds
    used, mtr = window(used_5h, resets_at, now)
    free = week_free(week_pct, weekly_stop, reserved)
    stopped = week_stopped(prev_week_stopped, free)
    cap: float | None = None
    day_end: datetime | None = None
    unpin = False
    if prof == "ultra":
        assert week_resets_at is not None
        line_now, cap, day_end = budget(week_resets_at, now)
        ahd = week_pct - line_now
        unpin = pin_ends(pin_mode, ahd)
        mode = ultra_mode(prev_mode, ahd) if pin_mode is None or unpin else pin_mode
        lanes, gap = U_LANES[mode], U_GAPS[mode]
        over = week_pct >= cap
        heavy = heavy_week_ok(week_pct, cap, working_opus, ship_working)
    else:
        five_listed = True  # the max profile reads an unlisted window as a fresh one
        ahd = ahead(used, mtr)
        mode = pin_mode or next_mode(prev_mode, ahd, mtr, free)
        lanes, gap = lanes_for(mode), gap_for(mode)
        over = False
        # The heavy step's own thread is not known here, so every working Opus counts.
        heavy = heavy_ok(used, mtr, working_opus, ship_working)
    hold = hold_reason(
        used,
        working_opus,
        working_sonnet,
        _minutes(now - reading_at),
        five_listed=five_listed,
        over_budget=over,
    )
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
        lanes=lanes,
        gap=gap,
        five_listed=five_listed,
        over_budget=over,
    )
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
        "profile": prof,
        "cap": None if cap is None else round(cap, 2),
        "day_end": None if day_end is None else day_end.astimezone(UTC).isoformat(),
        "unpin": unpin,
    }
    flags = (
        f" release={'yes' if release else 'no'} reason={reason.replace(' ', '-')}"
        f" lanes={working_opus + working_sonnet}/{lanes}"
        f" heavy={'yes' if heavy else 'no'}"
    )
    agents_word = f" agents={'nolimit' if agents is None else agents}"
    if prof == "ultra":
        assert cap is not None and day_end is not None
        # Only values that change at a day or a window boundary, so the line stays still between them.
        five = f" 5h={used:g}/{resets_at.astimezone(UTC):%H:%M}Z" if five_listed else ""
        out["line"] = (
            f"ORCH-STATUS mode={mode.value} ahead={ahd:+.1f} today={week_pct:g}/{cap:.1f}"
            f" day_end={day_end.astimezone(UTC):%H:%M}Z{flags} week={week_pct:g}/{weekly_stop:g}"
            f"{agents_word}{five} profile=ultra"
        )
    else:
        out["line"] = (
            f"ORCH-STATUS mode={mode.value} ahead={ahd:+.1f} used={used:g}"
            f" reset={resets_at.astimezone(UTC):%H:%M}Z{flags}"
            f" week={week_pct:g}/{weekly_stop:g}{agents_word}"
        )
    return out


BURN_HEADER = (
    "utc",
    "week_pct",
    "plan",
    "mode",
    "working_opus",
    "working_sonnet",
    "ship_working",
    "heavy_granted",
)


def burn_log_path() -> Path:
    return Path(
        os.environ.get("ORCH_BURN_LOG")
        or Path.home() / ".claude" / "orchestrator" / "burn.csv"
    )


def gate_dir() -> Path:
    return Path(
        os.environ.get("USAGE_GATE_DIR") or Path.home() / ".claude" / "usage_gate"
    )


# Two resets this close name the same week (the status line and get_usage round differently).
SAME_WEEK_S = 3600.0


def _gate_has_newer(folder: Path, args: dict[str, Any]) -> bool:
    """The gate already holds a reading of this week that is as new or higher: keep it.

    A failed get_usage ticks on the cached reading, and the terminal status line also
    writes state.json; usage only grows within a week, so neither may be undone.
    """
    try:
        old = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        reset = args["week_resets_at"].timestamp()
        same_week = abs(float(old["resets_at"]) - reset) < SAME_WEEK_S
        newer = float(old.get("updated_at", 0)) >= args["reading_at"].timestamp()
        higher = float(old["used_percentage"]) > args["week_pct"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False  # no or unreadable state: write ours
    return bool(same_week and (newer or higher))


def record(
    args: dict[str, Any], out: dict[str, Any], heavy_granted: bool
) -> str | None:
    """Append the tick to the burn log (#1194) and feed the usage gate; the error text, or None."""
    now: datetime = args["now"]
    errors = []
    try:
        path = burn_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not path.exists()
        with path.open("a", encoding="utf-8", newline="") as f:
            rows = csv.writer(f)
            if is_new:
                rows.writerow(BURN_HEADER)
            rows.writerow(
                (
                    now.astimezone(UTC).isoformat(timespec="seconds"),
                    f"{args['week_pct']:g}",
                    args.get("plan") or "",
                    out["mode"],
                    args["working_opus"],
                    args["working_sonnet"],
                    int(args["ship_working"]),
                    int(heavy_granted),
                )
            )
    except OSError as exc:
        errors.append(f"burn log: {exc}")
    week_reset: datetime | None = args.get("week_resets_at")
    folder = gate_dir()
    # Only where the gate is installed, and only with a weekly reset to tell the week by.
    if week_reset is not None and folder.is_dir() and not _gate_has_newer(folder, args):
        state = {
            "used_percentage": args["week_pct"],
            "resets_at": week_reset.timestamp(),
            "updated_at": args["reading_at"].timestamp(),
            "plan": out["profile"],
        }
        tmp = folder / f"state.json.{os.getpid()}.tmp"
        try:
            tmp.write_text(json.dumps(state), encoding="utf-8")
            os.replace(tmp, folder / "state.json")
        except OSError as exc:
            errors.append(f"usage gate: {exc}")
    return "; ".join(errors) or None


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
    plan = data.get("plan")
    if plan is not None and not isinstance(plan, str):
        raise ValueError("plan must be null or a string")
    profile = data.get("profile")
    if profile is not None and profile not in PROFILES:
        raise ValueError(f"profile must be null or one of {', '.join(PROFILES)}")
    week_reset = data.get("week_resets_at")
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
        "plan": plan,
        "profile": profile,
        "week_resets_at": None
        if week_reset is None
        else _time(week_reset, "week_resets_at"),
        "five_listed": _flag(data.get("five_listed", True), "five_listed"),
    }


def main(argv: list[str]) -> int:
    if argv != ["tick"]:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        data = json.loads(sys.stdin.read())
        args = parse_tick(data)
        do_record = _flag(data.get("record", False), "record")
        heavy_granted = _flag(data.get("heavy_granted", False), "heavy_granted")
    except ValueError as exc:  # json.JSONDecodeError is a ValueError
        print(f"pace: {exc}", file=sys.stderr)
        return 2
    out = status(**args)
    out["record_error"] = record(args, out, heavy_granted) if do_record else None
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
