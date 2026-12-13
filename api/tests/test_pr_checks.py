"""Tests for scripts/pr_checks.py, against a stand-in for `gh api`.

The runs are trimmed copies of what GitHub reported on PR #1268 and on the
first head of #1267."""

import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "pr_checks", Path(__file__).resolve().parents[2] / "scripts" / "pr_checks.py"
)
assert _SPEC is not None and _SPEC.loader is not None
pr_checks = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pr_checks)

R = "repos/{owner}/{repo}"
HEAD = "9be2990e" + "0" * 32


def _run(
    cid, name, suite, status="completed", conclusion="success", app="github-actions"
):
    return {
        "id": cid,
        "name": name,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "check_suite": {"id": suite},
        "app": {"slug": app},
        "html_url": f"https://github.com/o/r/runs/{cid}",
    }


def _workflow(suite, name, status="completed"):
    return {"id": suite, "check_suite_id": suite, "name": name, "status": status}


WORKFLOWS = [
    _workflow(1, "pr-title"),
    _workflow(2, "pr-title"),
    _workflow(3, "ci"),
    _workflow(4, "pr-metadata"),
    _workflow(5, "project-sync"),
]


def _gh(check_runs, workflow_runs=WORKFLOWS, statuses=(), head=HEAD):
    answers = {
        f"{R}/pulls/1268": {"head": {"sha": head}},
        f"{R}/commits/{head}/check-runs?filter=all&per_page=100&page=1": {
            "check_runs": list(check_runs)
        },
        f"{R}/actions/runs?head_sha={head}&per_page=100&page=1": {
            "workflow_runs": list(workflow_runs)
        },
        f"{R}/commits/{head}/status?per_page=100&page=1": {"statuses": list(statuses)},
    }

    def gh(path):
        return answers[path]

    return gh


def test_a_cancelled_run_superseded_by_a_newer_one_is_history(capsys):
    """#1268: labelling the PR cancelled the first "title" run of pr-title; the
    second passed. The head is green."""
    runs = [
        _run(10, "title", 1, conclusion="cancelled"),
        _run(11, "title", 2),
        _run(12, "pytest (1)", 3),
    ]

    assert pr_checks.main(["1268"], gh=_gh(runs)) == 0
    assert capsys.readouterr().out == "checks 9be2990: passed (2 passed)\n"


def test_the_newest_run_decides_also_when_it_is_the_red_one(capsys):
    """#1267's first head: the newest "title" failed, the CI jobs were cancelled
    by the force push. Each failure is listed with its link."""
    runs = [
        _run(10, "title", 1, conclusion="cancelled"),
        _run(11, "title", 2, conclusion="failure"),
        _run(12, "test", 3, conclusion="failure"),
        _run(13, "pytest (1)", 3, conclusion="cancelled"),
        _run(14, "fill", 4),
    ]

    assert pr_checks.main(["1268"], gh=_gh(runs)) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "checks 9be2990: failed (3 failed, 1 passed)"
    assert out[1:] == [
        "  ci / pytest (1): cancelled https://github.com/o/r/runs/13",
        "  ci / test: failure https://github.com/o/r/runs/12",
        "  pr-title / title: failure https://github.com/o/r/runs/11",
    ]


def test_jobs_of_the_same_name_in_two_workflows_stay_apart():
    """pr-metadata and project-sync both run on every PR event; a red `fill` of
    one is not hidden by a green check of the same name in the other."""
    runs = [_run(20, "fill", 4, conclusion="failure"), _run(21, "fill", 5)]

    checks = pr_checks.latest(runs, WORKFLOWS, [])

    assert checks["pr-metadata / fill"][0] == "failure"
    assert checks["project-sync / fill"][0] == "success"
    assert pr_checks.summarize(checks)[0] == "failed"


def test_a_check_outside_actions_is_keyed_by_its_app():
    runs = [_run(30, "CodeQL", 99, app="github-advanced-security")]

    assert pr_checks.latest(runs, WORKFLOWS, []) == {
        "github-advanced-security / CodeQL": (
            "success",
            "https://github.com/o/r/runs/30",
        )
    }


def test_a_running_check_is_waited_for_and_a_legacy_status_counts(capsys):
    runs = [_run(40, "pytest (1)", 3, status="in_progress")]

    assert pr_checks.main(["1268"], gh=_gh(runs)) == 2
    assert "running (1 pending)" in capsys.readouterr().out

    status = {"context": "ci/legacy", "state": "error", "target_url": "https://x/1"}
    assert pr_checks.main(["1268"], gh=_gh([_run(41, "t", 3)], statuses=[status])) == 1
    assert "status / ci/legacy: error https://x/1" in capsys.readouterr().out


def test_no_check_on_the_head_is_its_own_exit(capsys):
    assert pr_checks.main(["1268"], gh=_gh([], workflow_runs=[])) == 3
    assert capsys.readouterr().out == "checks 9be2990: no checks\n"


def test_wait_polls_until_done_and_stops_at_the_first_failure(capsys):
    rounds = iter(
        [
            [_run(50, "pytest (1)", 3, status="queued")],
            [_run(50, "pytest (1)", 3, status="in_progress")],
            [_run(50, "pytest (1)", 3, conclusion="failure")],
        ]
    )

    def gh(path):
        if "check-runs" in path:
            return {"check_runs": next(rounds)}
        return _gh([])(path)

    assert pr_checks.main(["1268", "--wait", "--interval", "0"], gh=gh) == 1
    assert "failed (1 failed)" in capsys.readouterr().out


def test_more_than_one_page_of_runs_is_read():
    """Behind the cloud proxy `--paginate` can stop after one page, so the
    script asks page by page until a short one."""
    pages = {
        1: [_run(i, f"job {i}", 3) for i in range(100)],
        2: [_run(100, "job 100", 3, conclusion="failure")],
    }
    asked = []

    def gh(path):
        asked.append(path)
        page = int(path.rsplit("page=", 1)[1])
        return {"check_runs": pages[page]}

    runs = pr_checks._pages(gh, f"{R}/commits/x/check-runs?filter=all", "check_runs")

    assert len(runs) == 101 and runs[-1]["conclusion"] == "failure"
    assert [p.rsplit("page=", 1)[1] for p in asked] == ["1", "2"]


@pytest.mark.parametrize("error", ["HTTP 403", "HTTP 502"])
def test_an_api_error_exits_4(capsys, monkeypatch, error):
    def fail(args, **_):
        class Done:
            returncode = 1
            stdout = ""
            stderr = f"gh: {error}"

        return Done()

    monkeypatch.setattr(pr_checks.subprocess, "run", fail)

    assert pr_checks.main(["1268"]) == 4
    assert error in capsys.readouterr().err


def test_gh_output_is_read_as_utf8(monkeypatch):
    seen = {}
    body = {"name": "\U0001f512 Security"}

    def run(args, **kwargs):
        seen.update(kwargs)

        class Done:
            returncode = 0
            stdout = json.dumps(body, ensure_ascii=False)
            stderr = ""

        return Done()

    monkeypatch.setattr(pr_checks.subprocess, "run", run)

    assert pr_checks.gh_api("repos/x/pulls/1") == body
    assert seen["encoding"] == "utf-8"


def test_a_legacy_status_on_the_second_page_counts(capsys):
    """Codex on #1277: the combined status pages its statuses, 30 by default."""
    ok = [{"context": f"ci/{i}", "state": "success"} for i in range(100)]
    late = {"context": "ci/late", "state": "failure"}
    base = _gh([_run(41, "t", 3)], statuses=ok)

    def gh(path):
        if path == f"{R}/commits/{HEAD}/status?per_page=100&page=2":
            return {"statuses": [late]}
        return base(path)

    assert pr_checks.main(["1268"], gh=gh) == 1
    assert "status / ci/late: failure" in capsys.readouterr().out


def test_a_queued_workflow_run_without_a_check_run_is_pending(capsys):
    """A PR body edit re-runs pr-title on the same head; until its check run
    exists the old green "title" must not count as the answer."""
    runs = [_run(10, "title", 1), _run(12, "pytest (1)", 3)]
    flows = [*WORKFLOWS, _workflow(6, "pr-title", status="queued")]

    assert pr_checks.main(["1268"], gh=_gh(runs, workflow_runs=flows)) == 2
    assert "running (2 passed, 1 pending)" in capsys.readouterr().out


def test_only_the_newest_workflow_run_of_a_name_counts(capsys):
    """An older run of a workflow that is still queued is history."""
    runs = [_run(11, "title", 2)]
    flows = [_workflow(1, "pr-title", status="queued"), _workflow(2, "pr-title")]

    assert pr_checks.main(["1268"], gh=_gh(runs, workflow_runs=flows)) == 0
    assert capsys.readouterr().out == "checks 9be2990: passed (1 passed)\n"


def test_a_tenth_full_page_is_an_error_not_a_pass(capsys):
    """More than 1000 check runs: the list is truncated, so it must not pass."""

    def gh(path):
        return {"check_runs": [_run(1, "job", 3)] * 100}

    with pytest.raises(pr_checks.GhError):
        pr_checks._pages(gh, f"{R}/commits/x/check-runs?filter=all", "check_runs")
