"""`.claude/hooks/graphify_guard.sh`: graphify is started only while it can still say something.

A stub stands in for the `graphify` CLI. Needs bash; under `make test` (api container)
the tests are skipped where it is missing, in CI a missing bash is a failure.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from api.tests.test_scripts_backup import BASH

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".claude" / "hooks" / "graphify_guard.sh"
STUB = '#!/usr/bin/env bash\necho "$*"\ncat\n'


@pytest.fixture
def run(tmp_path):
    if BASH is None:
        if os.environ.get("CI"):
            pytest.fail("graphify guard tests need bash")
        pytest.skip("graphify guard tests need bash")
    stub = tmp_path / "bin" / "graphify"
    stub.parent.mkdir()
    stub.write_text(STUB, newline="\n")
    stub.chmod(0o755)
    markers = tmp_path / "graphify-out" / "cache" / "hook_sessions"
    markers.mkdir(parents=True)

    def _run(count: str | None, cap: str | None = None, **extra) -> str:
        assert BASH is not None
        if count is not None:
            (markers / "s-1.nudges").write_text(count)
        env = dict(os.environ)
        env.pop("GRAPHIFY_OUT", None)
        env.pop("GRAPHIFY_HOOK_NUDGE_CAP", None)
        if cap is not None:
            env["GRAPHIFY_HOOK_NUDGE_CAP"] = cap
        env["PATH"] = os.pathsep.join([str(stub.parent), env.get("PATH", "")])
        payload = {
            "session_id": "s-1",
            "tool_input": {"command": 'grep "ä" x'},
            **extra,
        }
        done = subprocess.run(
            [BASH, str(HOOK), "search"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            encoding="utf-8",
            env=env,
            cwd=tmp_path,
            timeout=30,
        )
        assert done.returncode == 0, done.stderr
        if done.stdout:
            first, rest = done.stdout.split("\n", 1)
            assert first == "hook-guard search"
            assert json.loads(rest) == payload
        return done.stdout

    return _run


@pytest.mark.parametrize("count", [None, "0", "4", "", "junk"])
def test_graphify_still_answers_below_its_cap(run, count):
    assert run(count)


@pytest.mark.parametrize("count", ["5", "12"])
def test_a_session_that_had_its_notes_starts_no_graphify(run, count):
    assert run(count) == ""


def test_a_subagent_has_its_own_counter(run):
    assert run("5", agent_id="a1")


def test_a_cap_of_its_own_is_left_to_graphify(run):
    assert run("5", cap="9")


def test_a_session_id_inside_a_command_is_not_the_session(run):
    assert run("5", session_id="", tool_input={"command": 'echo {"session_id":"s-1"}'})
