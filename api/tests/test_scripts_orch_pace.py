"""Tests for scripts/orch/pace.py: window, modes, release gate, heavy steps, CLI."""

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "orch" / "pace.py"
_SPEC = importlib.util.spec_from_file_location("orch_pace", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
pace = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pace)

Mode = pace.Mode
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def _release(**overrides: object) -> tuple[bool, str]:
    args: dict[str, object] = {
        "mode": Mode.NORMAL,
        "used": 40.0,
        "working_opus": 1,
        "working_sonnet": 0,
        "last_release": NOW - timedelta(minutes=30),
        "reading_at": NOW - timedelta(minutes=1),
        "now": NOW,
        "next_opus": True,
        "next_trigger": False,
        "week_free": 50.0,
        "week_stopped": False,
    }
    args.update(overrides)
    return pace.release_ok(**args)


# --- window and ahead ---


def test_window_before_the_reset_counts_minutes():
    assert pace.window(41.0, NOW + timedelta(minutes=90), NOW) == (41.0, 90.0)


def test_window_past_the_reset_is_fresh():
    used, mtr = pace.window(88.0, NOW - timedelta(minutes=1), NOW)
    assert (used, mtr) == (0.0, 300.0)
    assert pace.ahead(used, mtr) == pytest.approx(3.0)


def test_window_exactly_at_the_reset_is_fresh():
    assert pace.window(88.0, NOW, NOW) == (0.0, 300.0)


# --- heavy steps ---


@pytest.mark.parametrize(
    ("used", "mtr", "fits"),
    [(39, 45, True), (40, 45, False), (45, 25, True), (46, 25, False)],
)
def test_heavy_ok_with_two_opus_lanes_and_the_ship_lane(used, mtr, fits):
    assert pace.heavy_ok(used, mtr, other_opus=2, ship_working=True) is fits


def test_heavy_ok_s1_defers_a_deep_review_late_in_a_used_window():
    assert pace.heavy_ok(76, 106, other_opus=1, ship_working=False) is False


def test_heavy_ok_ledger_batch_is_cheaper():
    assert pace.heavy_ok(40, 45, 2, True) is False
    assert pace.heavy_ok(40, 45, 2, True, cost=pace.LEDGER_BATCH_COST) is True


def test_heavy_at_is_two_minutes_after_the_reset():
    assert pace.heavy_at(NOW) == NOW + timedelta(minutes=2)


# --- modes ---


def test_slow_needs_more_than_six_from_normal():
    assert pace.next_mode(Mode.NORMAL, 6.0, 120, 50) is Mode.NORMAL
    assert pace.next_mode(Mode.NORMAL, 6.01, 120, 50) is Mode.SLOW


def test_slow_stays_above_zero():
    assert pace.next_mode(Mode.SLOW, 0.01, 120, 50) is Mode.SLOW
    assert pace.next_mode(Mode.SLOW, 0.0, 120, 50) is Mode.NORMAL


def test_super_slow_stays_above_five_then_drops_to_slow():
    assert pace.next_mode(Mode.NORMAL, 15.01, 120, 50) is Mode.SUPER_SLOW
    assert pace.next_mode(Mode.SUPER_SLOW, 5.01, 120, 50) is Mode.SUPER_SLOW
    assert pace.next_mode(Mode.SUPER_SLOW, 5.0, 120, 50) is Mode.SLOW
    assert pace.next_mode(Mode.SUPER_SLOW, -1.0, 120, 50) is Mode.NORMAL


def test_three_working_lanes_leaving_super_slow_get_two_lanes():
    mode = pace.next_mode(Mode.SUPER_SLOW, 5.0, 120, 50)
    assert pace.lanes_for(mode) == 2
    assert _release(mode=mode, working_opus=3) == (False, "lanes 3/2")


def test_turbo_needs_eight_week_points():
    assert pace.next_mode(Mode.NORMAL, -20.5, 45, 7) is Mode.NORMAL
    assert pace.next_mode(Mode.NORMAL, -20.5, 45, 8) is Mode.TURBO
    assert pace.next_mode(Mode.NORMAL, -20.5, 44.9, 8) is Mode.NORMAL


def test_turbo_ends_at_minus_eight_or_under_thirty_minutes():
    assert pace.next_mode(Mode.TURBO, -8.01, 30, 8) is Mode.TURBO
    assert pace.next_mode(Mode.TURBO, -8.0, 60, 8) is Mode.NORMAL
    assert pace.next_mode(Mode.TURBO, -15.0, 29, 8) is Mode.NORMAL
    assert pace.next_mode(Mode.NORMAL, -15.0, 60, 8) is Mode.NORMAL


def test_lanes_and_gaps_per_mode():
    assert [pace.lanes_for(m) for m in Mode] == [1, 2, 3, 3]
    assert [pace.gap_for(m) for m in Mode] == [30, 30, 20, 10]
    assert max(pace.lanes_for(m) for m in Mode) == pace.MAX_BUILD_THREADS


# --- wall, hold, week ---


def test_wall_and_hold():
    assert pace.wall(2, 1) == 92.5
    assert pace.hold_reason(92.5, 2, 1, 1.0) == "wall"
    assert pace.hold_reason(92.4, 2, 1, 15.0) is None
    assert pace.hold_reason(92.4, 2, 1, 15.1) == "stale"


def test_week_free_subtracts_the_reserve():
    assert pace.reserved_for(2) == 12
    assert pace.week_free(34, 90, pace.reserved_for(2)) == 44


def test_week_stop_sets_under_three_and_lifts_at_six():
    assert pace.week_stopped(False, 3.0) is False
    assert pace.week_stopped(False, 2.99) is True
    assert pace.week_stopped(True, 5.99) is True
    assert pace.week_stopped(True, 6.0) is False


# --- release gate ---


def test_release_ok_normal_case():
    assert _release() == (True, "ok")
    assert _release(last_release=None) == (True, "ok")


def test_release_refused_at_the_wall_for_an_opus_item():
    assert _release(used=93.5) == (False, "wall")
    # The same reading fits a Sonnet item, whose wall is one point higher.
    assert _release(used=92.4, next_opus=False) == (True, "ok")


def test_release_refused_when_held():
    assert _release(used=94.5) == (False, "hold wall")
    assert _release(reading_at=NOW - timedelta(minutes=16)) == (False, "hold stale")


def test_release_refused_inside_the_gap():
    assert _release(last_release=NOW - timedelta(minutes=8)) == (
        False,
        "gap 12m left",
    )


def test_release_refused_on_a_seven_minute_old_reading():
    assert _release(reading_at=NOW - timedelta(minutes=7)) == (False, "stale reading")


def test_release_refused_on_a_reading_older_than_the_last_release(monkeypatch):
    # Today every gap outlasts a fresh reading; a gap tuned below 6 min must not
    # let a release go out on a reading taken before the previous one.
    monkeypatch.setitem(pace.GAPS, Mode.TURBO, 0.0)
    last = NOW - timedelta(minutes=2)
    args = {"mode": Mode.TURBO, "last_release": last}
    assert _release(**args, reading_at=NOW - timedelta(minutes=3)) == (
        False,
        "stale reading",
    )
    assert _release(**args, reading_at=NOW - timedelta(minutes=1)) == (True, "ok")


def test_release_refused_under_the_week_stop():
    assert _release(week_stopped=True) == (False, "week stop")


def test_trigger_item_needs_the_week_reserve():
    # Two Opus threads after the release: 6 + 3 * 2 + 3 = 15 points.
    assert _release(next_trigger=True, week_free=14.9) == (False, "week reserve")
    assert _release(next_trigger=True, week_free=15.0) == (True, "ok")
    assert _release(next_trigger=False, week_free=14.9) == (True, "ok")


# --- agents ---


def test_agent_cap_uses_the_berlin_weekday():
    thursday_late = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)  # Friday in Berlin
    assert pace.agent_cap(thursday_late) == 8
    assert pace.agent_cap(datetime(2026, 12, 10, 12, tzinfo=UTC)) == 5
    assert pace.agent_cap(datetime(2026, 12, 7, 12, tzinfo=UTC)) == 10
    assert pace.agent_cap(datetime(2026, 12, 13, 12, tzinfo=UTC)) is None


# --- status and CLI ---


def _tick_input() -> dict[str, object]:
    return {
        "used_5h": 41,
        "resets_at": "2026-12-10T14:22:00Z",
        "week_pct": 34,
        "weekly_stop": 90,
        "reserved": 6,
        "prev_mode": "SLOW",
        "prev_week_stopped": False,
        "last_release": "2026-12-10T11:52:00Z",
        "reading_at": "2026-12-10T11:58:00Z",
        "working_opus": 1,
        "working_sonnet": 1,
        "ship_working": True,
        "next_item_route": "claude-opus-5-5 high",
        "next_item_trigger": False,
        "now": "2026-12-10T12:00:00Z",
    }


def _run(stdin: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def test_status_line():
    out = pace.status(**pace.parse_tick(_tick_input()))
    # used 41 at 142 min to the reset: ahead 41 + 47.33 - 97 = -8.67, from Slow.
    assert out["mode"] == "NORMAL"
    assert out["release"] is False
    assert out["reason"] == "gap 12m left"
    assert out["line"] == (
        "ORCH-STATUS mode=NORMAL ahead=-8.7 used=41 reset=14:22Z release=no"
        " reason=gap-12m-left lanes=2/3 heavy=yes week=34/90 agents=5"
    )


def test_pin_mode_overrides_the_computed_mode():
    # The pace alone says NORMAL (test_status_line); a pin to Super slow wins,
    # and its one lane is full with two working threads.
    out = pace.status(**pace.parse_tick({**_tick_input(), "pin_mode": "SUPER_SLOW"}))
    assert out["mode"] == "SUPER_SLOW"
    assert out["reason"] == "lanes 2/1"
    assert out["line"].startswith("ORCH-STATUS mode=SUPER_SLOW ")


def test_pin_mode_null_or_absent_keeps_the_pace():
    assert pace.parse_tick({**_tick_input(), "pin_mode": None})["pin_mode"] is None
    assert pace.parse_tick(_tick_input())["pin_mode"] is None
    result = _run(json.dumps({**_tick_input(), "pin_mode": "TURBO"}), "tick")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["mode"] == "TURBO"


def test_cli_tick_prints_every_key():
    result = _run(json.dumps(_tick_input()), "tick")
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert set(out) == {
        "mode",
        "ahead",
        "used",
        "mtr",
        "wall",
        "hold",
        "release",
        "reason",
        "heavy_ok",
        "week_free",
        "week_stopped",
        "agents",
        "line",
    }
    assert out["week_free"] == 50
    assert out["mtr"] == 142


@pytest.mark.parametrize(
    "stdin",
    [
        "{not json",
        "[]",
        json.dumps({**_tick_input(), "prev_mode": "FAST"}),
        json.dumps({**_tick_input(), "resets_at": "2026-12-10T14:22:00"}),
        json.dumps({**_tick_input(), "working_opus": True}),
        json.dumps({**_tick_input(), "pin_mode": "FAST"}),
        json.dumps({**_tick_input(), "pin_mode": ["SLOW"]}),
        json.dumps({k: v for k, v in _tick_input().items() if k != "used_5h"}),
    ],
)
def test_cli_bad_input_exits_2_without_a_traceback(stdin):
    result = _run(stdin, "tick")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "Traceback" not in result.stderr
    assert len(result.stderr.strip().splitlines()) == 1


def test_cli_without_tick_exits_2():
    assert _run("{}").returncode == 2
