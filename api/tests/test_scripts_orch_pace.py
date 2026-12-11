"""Tests for scripts/orch/pace.py: window, modes, release gate, heavy steps, CLI."""

import importlib.util
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
    # A pinned Ultra runs as Turbo in the max profile.
    assert [pace.lanes_for(m) for m in Mode] == [1, 2, 3, 3, 3]
    assert [pace.gap_for(m) for m in Mode] == [30, 30, 20, 10, 10]
    assert max(pace.lanes_for(m) for m in Mode) == pace.MAX_BUILD_THREADS


# --- wall, hold, week ---


def test_wall_and_hold():
    assert pace.wall(2, 1) == 92.5
    assert pace.hold_reason(92.5, 2, 1, 1.0) == "wall"
    assert pace.hold_reason(92.4, 2, 1, 15.0) is None
    assert pace.hold_reason(92.4, 2, 1, 15.1) == "stale"


def test_week_free_subtracts_the_reserve():
    assert pace.week_free(34, 90, 2 * pace.TRIGGER_RESERVE) == 44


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
        "profile",
        "cap",
        "day_end",
        "unpin",
        "record_error",
        "line",
    }
    assert out["profile"] == "max"
    assert out["record_error"] is None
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


# --- the ultra profile (#1193) ---

# get_usage's weekly reset of 2026-12-13 (Sunday 21:00 Berlin): the week began 2026-12-06 20:00 UTC.
WEEK_RESET = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
FRI_13_BERLIN = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def _ultra_input(**over: object) -> dict[str, object]:
    data: dict[str, object] = {
        **_tick_input(),
        "used_5h": 0,
        "resets_at": "2026-12-11T17:00:00Z",
        "week_pct": 25,
        "weekly_stop": 97,
        "reserved": 0,
        "prev_mode": "NORMAL",
        "last_release": None,
        "reading_at": "2026-12-11T11:59:30Z",
        "working_opus": 0,
        "working_sonnet": 0,
        "now": FRI_13_BERLIN.isoformat(),
        "plan": "Ultra",
        "week_resets_at": WEEK_RESET.isoformat(),
        "five_listed": False,
    }
    data.update(over)
    return data


def _ultra(**over: object) -> dict[str, Any]:
    return pace.status(**pace.parse_tick(_ultra_input(**over)))


def test_schedule_sums_to_the_week_target():
    assert sum(pace.DAY_SHARES.values()) == 100
    assert sum(pace.day_share(d) for d in range(7)) == pace.WEEK_TARGET


def test_the_evening_after_the_sunday_reset_belongs_to_monday():
    spans = pace.day_spans(WEEK_RESET - pace.WEEK_LEN, WEEK_RESET)
    assert [s[2] for s in spans] == [0, 1, 2, 3, 4, 5, 6]
    first_from, first_to, _ = spans[0]
    assert first_from == datetime(2026, 12, 6, 20, 0, tzinfo=UTC)
    assert first_to == datetime(2026, 12, 7, 23, 0, tzinfo=UTC)  # Tuesday 00:00 Berlin
    # Sunday ends at the reset, not at midnight.
    assert spans[-1][1] == WEEK_RESET


def test_a_reset_at_midnight_merges_nothing():
    start = datetime(2026, 12, 6, 23, 0, tzinfo=UTC)  # Monday 00:00 Berlin
    spans = pace.day_spans(start, start + pace.WEEK_LEN)
    assert spans[0] == (start, start + timedelta(days=1), 0)
    assert len(spans) == 7


def test_line_on_friday_13_berlin():
    line, cap, day_end = pace.budget(WEEK_RESET, FRI_13_BERLIN)
    # Mon 47.5 + Tue to Thu 3 * 5.9375 + Fri 23.75 * 13/24.
    assert line == pytest.approx(47.5 + 3 * 5.9375 + 23.75 * 13 / 24)
    assert cap == pytest.approx(47.5 + 3 * 5.9375 + 23.75)
    assert day_end == datetime(2026, 12, 11, 23, 0, tzinfo=UTC)


def test_the_done_case_tick_prints_ultra():
    out = _ultra()
    assert out["profile"] == "ultra"
    assert out["mode"] == "ULTRA"
    assert out["ahead"] == pytest.approx(25 - 78.18, abs=0.01)
    assert out["line"] == (
        "ORCH-STATUS mode=ULTRA ahead=-53.2 today=25/89.1 day_end=23:00Z release=yes"
        " reason=ok lanes=0/5 heavy=yes week=25/97 agents=8 profile=ultra"
    )


def test_unused_share_carries_over_by_itself():
    # Monday evening at week 0: far behind; by Tuesday the line has grown, nothing reset.
    mon = pace.budget(WEEK_RESET, datetime(2026, 12, 7, 20, 0, tzinfo=UTC))[0]
    tue = pace.budget(WEEK_RESET, datetime(2026, 12, 8, 20, 0, tzinfo=UTC))[0]
    assert tue > mon > 40


def test_a_reset_already_passed_rolls_the_week_on():
    later = WEEK_RESET + timedelta(hours=1)
    start, end = pace.week_window(WEEK_RESET, later)
    assert (start, end) == (WEEK_RESET, WEEK_RESET + pace.WEEK_LEN)


@pytest.mark.parametrize(
    ("prev", "ahead", "mode"),
    [
        (Mode.NORMAL, 6.1, Mode.SUPER_SLOW),
        (Mode.NORMAL, 6.0, Mode.SLOW),
        (Mode.SUPER_SLOW, 3.1, Mode.SUPER_SLOW),
        (Mode.SUPER_SLOW, 3.0, Mode.SLOW),
        (Mode.NORMAL, 3.1, Mode.SLOW),
        (Mode.NORMAL, 3.0, Mode.NORMAL),
        (Mode.SLOW, 0.1, Mode.SLOW),
        (Mode.SLOW, 0.0, Mode.NORMAL),
        (Mode.NORMAL, -5.0, Mode.NORMAL),
        (Mode.NORMAL, -5.1, Mode.TURBO),
        (Mode.TURBO, -2.1, Mode.TURBO),
        (Mode.TURBO, -2.0, Mode.NORMAL),
        (Mode.TURBO, -15.1, Mode.ULTRA),
        (Mode.NORMAL, -15.0, Mode.TURBO),
        (Mode.ULTRA, -10.1, Mode.ULTRA),
        (Mode.ULTRA, -10.0, Mode.TURBO),
        (Mode.ULTRA, -1.0, Mode.NORMAL),
    ],
)
def test_ultra_mode_borders_and_hysteresis(prev, ahead, mode):
    assert pace.ultra_mode(prev, ahead) is mode


def test_ultra_lanes_and_gaps():
    assert [pace.U_LANES[m] for m in Mode] == [1, 2, 3, 4, 5]
    assert [pace.U_GAPS[m] for m in Mode] == [30, 20, 20, 10, 5]


def test_a_pinned_ultra_ends_at_minus_ten():
    # Friday 13:00 Berlin, line about 78.2: week 68 is ahead -10.2, week 69 is -9.2.
    held = _ultra(week_pct=68, pin_mode="ULTRA")
    assert (held["mode"], held["unpin"]) == ("ULTRA", False)
    over = _ultra(week_pct=69, pin_mode="ULTRA", prev_mode="ULTRA")
    assert over["unpin"] is True
    assert over["mode"] == "TURBO"  # Auto takes over and passes through the Turbo check


def test_a_pinned_turbo_ends_at_minus_two_and_slow_pins_stay():
    assert _ultra(week_pct=77, pin_mode="TURBO")["unpin"] is True
    assert _ultra(week_pct=70, pin_mode="TURBO")["unpin"] is False
    stays = _ultra(week_pct=85, pin_mode="SLOW")
    assert (stays["mode"], stays["unpin"]) == ("SLOW", False)


def test_the_max_profile_never_unpins():
    out = pace.status(**pace.parse_tick({**_tick_input(), "pin_mode": "TURBO"}))
    assert (out["mode"], out["unpin"]) == ("TURBO", False)


def test_budget_hold_at_todays_cap():
    out = _ultra(week_pct=89.1)
    assert out["hold"] == "budget"
    assert (out["release"], out["reason"]) == (False, "hold budget")
    assert "reason=hold-budget" in out["line"]
    assert _ultra(week_pct=89.0)["hold"] is None


def test_the_5_hour_wall_holds_only_when_listed():
    listed = _ultra(used_5h=96, five_listed=True)
    assert listed["hold"] == "wall"
    assert " 5h=96/17:00Z " in listed["line"]
    unlisted = _ultra(used_5h=96)
    assert unlisted["hold"] is None
    assert " 5h=" not in unlisted["line"]


def test_the_ultra_line_ignores_an_assumed_5_hour_reset():
    a = _ultra(resets_at="2026-12-11T17:00:00Z")["line"]
    b = _ultra(resets_at="2026-12-11T17:01:00Z")["line"]
    assert a == b


def test_heavy_needs_room_under_todays_cap():
    # cap 89.06: two Opus lanes and the ship lane burn 2.2 over 45 min, plus 1.0 and 0.5.
    assert pace.heavy_week_ok(85.0, 89.06, 2, True) is True
    assert pace.heavy_week_ok(86.0, 89.06, 2, True) is False
    assert _ultra(week_pct=88.5)["heavy_ok"] is False


@pytest.mark.parametrize(
    ("plan", "pinned", "profile"),
    [
        ("Ultra", None, "ultra"),
        ("ultra ", None, "ultra"),
        ("Max (20x)", None, "max"),
        (None, None, "max"),
        ("Ultra", "max", "max"),
        ("Pro", "ultra", "ultra"),
    ],
)
def test_profile_by_plan_name_or_pin(plan, pinned, profile):
    assert pace.profile_for(plan, pinned) == profile


def test_the_max_profile_still_gives_todays_results():
    base = pace.status(**pace.parse_tick(_tick_input()))
    with_plan = pace.status(**pace.parse_tick({**_tick_input(), "plan": "Max 20x"}))
    for key in ("mode", "ahead", "release", "reason", "heavy_ok", "line"):
        assert with_plan[key] == base[key]


def test_ultra_without_a_weekly_reset_falls_back_to_max():
    out = _ultra(week_resets_at=None)
    assert out["profile"] == "max"
    assert out["line"].startswith("ORCH-STATUS mode=")
    assert " reset=" in out["line"]


@pytest.mark.parametrize(
    "bad",
    [
        {"plan": 5},
        {"profile": "pro"},
        {"week_resets_at": "2026-12-13T20:00:00"},
        {"five_listed": "no"},
        {"record": "yes"},
        {"heavy_granted": 1},
    ],
)
def test_cli_rejects_bad_new_keys(bad):
    result = _run(json.dumps(_ultra_input(**bad)), "tick")
    assert result.returncode == 2
    assert len(result.stderr.strip().splitlines()) == 1


def test_record_appends_the_burn_log_and_feeds_the_gate(tmp_path):
    burn = tmp_path / "orch" / "burn.csv"
    gate = tmp_path / "gate"
    gate.mkdir()
    env = {"ORCH_BURN_LOG": str(burn), "USAGE_GATE_DIR": str(gate)}
    stdin = json.dumps(_ultra_input(record=True, heavy_granted=True, working_opus=2))
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, str(_SCRIPT), "tick"],
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, **env},
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["record_error"] is None
    rows = burn.read_text(encoding="utf-8").splitlines()
    assert rows[0] == (
        "utc,week_pct,plan,mode,working_opus,working_sonnet,ship_working,heavy_granted"
    )
    assert rows[1:] == ["2026-12-11T12:00:00+00:00,25,Ultra,ULTRA,2,0,1,1"] * 2
    state = json.loads((gate / "state.json").read_text(encoding="utf-8"))
    assert state["used_percentage"] == 25
    assert state["resets_at"] == WEEK_RESET.timestamp()
    assert state["plan"] == "ultra"


def test_record_skips_a_missing_gate_and_reports_a_broken_log(tmp_path, monkeypatch):
    monkeypatch.setenv("USAGE_GATE_DIR", str(tmp_path / "no-gate"))
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("ORCH_BURN_LOG", str(blocker / "burn.csv"))
    args = pace.parse_tick(_ultra_input())
    error = pace.record(args, pace.status(**args), False)
    assert error is not None and error.startswith("burn log:")
    assert not (tmp_path / "no-gate").exists()


def test_without_record_nothing_is_written(tmp_path):
    env = {"ORCH_BURN_LOG": str(tmp_path / "burn.csv"), "USAGE_GATE_DIR": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "tick"],
        input=json.dumps(_ultra_input()),
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **env},
    )
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []


def _gate_state(
    folder: Path, used: float, updated: datetime, resets: datetime = WEEK_RESET
) -> None:
    (folder / "state.json").write_text(
        json.dumps(
            {
                "used_percentage": used,
                "resets_at": resets.timestamp(),
                "updated_at": updated.timestamp(),
            }
        ),
        encoding="utf-8",
    )


def _record_into(
    folder: Path, monkeypatch: pytest.MonkeyPatch, **over: object
) -> dict[str, Any]:
    monkeypatch.setenv("USAGE_GATE_DIR", str(folder))
    monkeypatch.setenv("ORCH_BURN_LOG", str(folder / "burn.csv"))
    args = pace.parse_tick(_ultra_input(**over))
    assert pace.record(args, pace.status(**args), False) is None
    return json.loads((folder / "state.json").read_text(encoding="utf-8"))


def test_a_cached_reading_never_undoes_a_newer_gate_reading(tmp_path, monkeypatch):
    # Codex P1 on #1199: the status line saved 92 a minute ago; a failed get_usage
    # ticks on a 20-minute-old 85.
    _gate_state(tmp_path, 92, FRI_13_BERLIN - timedelta(minutes=1))
    kept = _record_into(
        tmp_path, monkeypatch, week_pct=85, reading_at="2026-12-11T11:40:00Z"
    )
    assert kept["used_percentage"] == 92


def test_a_lower_reading_never_undoes_a_higher_one_of_the_same_week(
    tmp_path, monkeypatch
):
    _gate_state(tmp_path, 92, FRI_13_BERLIN - timedelta(hours=1))
    assert _record_into(tmp_path, monkeypatch, week_pct=85)["used_percentage"] == 92


def test_a_newer_higher_reading_or_a_new_week_replaces_the_gate_reading(
    tmp_path, monkeypatch
):
    _gate_state(tmp_path, 80, FRI_13_BERLIN - timedelta(hours=1))
    assert _record_into(tmp_path, monkeypatch, week_pct=85)["used_percentage"] == 85
    # Last week's 96 does not hold this week's 5.
    _gate_state(tmp_path, 96, FRI_13_BERLIN, resets=WEEK_RESET - pace.WEEK_LEN)
    assert _record_into(tmp_path, monkeypatch, week_pct=5)["used_percentage"] == 5
