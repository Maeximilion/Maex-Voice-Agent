#!/usr/bin/env python3
"""Where the CI checks on a pull request's head stand, optionally waiting for them.

/ship step 2 where `gh pr checks` cannot run: it reads GraphQL, which Claude
Code's cloud sessions refuse. This script reads REST only.

    python3 scripts/pr_checks.py 1268          # one look
    python3 scripts/pr_checks.py 1268 --wait   # until all passed or one failed

Prints one line, `checks <head>: <state> (<counts>)`, plus each failed check with
its link. Exit 0 every check passed (success, skipped or neutral), 1 a check
failed (also cancelled, timed out, action required), 2 still running, 3 no check
reported on the head, 4 an API call failed. `--wait` stops at the first failure,
as `gh pr checks --watch --fail-fast` does, and keeps asking for up to
`--grace` minutes while no check is reported: right after a push GitHub has not
registered the runs yet.

Only the newest run of a check counts. A workflow that one pull request event
started and the next one cancelled (`pr-title` on #1268: "title" cancelled, then
"title" passed) leaves both runs on the head; the cancelled one is history. A
check is keyed by its workflow and job name for GitHub Actions, by its app and
name otherwise, so two workflows with a job of the same name (`fill`) stay
apart. Legacy commit statuses count too, the newest per context. A workflow's
newest run on the head that is not completed counts as pending, also before
its check runs exist; a listing of ten full pages is an error (exit 4).

Needs an authenticated `gh`; stdlib only.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

REPO = "repos/{owner}/{repo}"  # gh fills in the repository of the checkout
PASSED = {"success", "skipped", "neutral"}
EXIT = {"passed": 0, "failed": 1, "running": 2, "no checks": 3}

Gh = Callable[[str], Any]


class GhError(Exception):
    pass


def gh_api(path: str) -> Any:
    """One REST answer as parsed JSON."""
    res = subprocess.run(
        ["gh", "api", path],
        capture_output=True,
        text=True,
        # gh prints UTF-8 whatever the locale codepage (cp1252 on Windows).
        encoding="utf-8",
    )
    if res.returncode != 0:
        raise GhError(res.stderr.strip() or f"gh api {path} exited {res.returncode}")
    return json.loads(res.stdout)


def _pages(gh: Gh, path: str, key: str) -> list[dict[str, Any]]:
    """Every item under `key`, page by page: `--paginate` can stop after the
    first page without an error behind the cloud proxy. Ten full pages fail:
    a truncated list must not read as passed."""
    items: list[dict[str, Any]] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, 11):
        batch = gh(f"{path}{sep}per_page=100&page={page}")[key]
        items.extend(batch)
        if len(batch) < 100:
            return items
    raise GhError(f"more than 1000 items under {key}, read ten pages of 100")


def latest(
    check_runs: list[dict[str, Any]],
    workflow_runs: list[dict[str, Any]],
    statuses: list[dict[str, Any]],
) -> dict[str, tuple[str, str]]:
    """The newest result per check: key -> (outcome, link), outcome being
    `pending`, a check run's conclusion, or a status state."""
    workflow = {r["check_suite_id"]: r["name"] for r in workflow_runs}
    newest: dict[str, dict[str, Any]] = {}
    for run in check_runs:
        suite = run.get("check_suite", {}).get("id")
        app = (run.get("app") or {}).get("slug") or "app"
        key = f"{workflow.get(suite, app)} / {run['name']}"
        if key not in newest or run["id"] > newest[key]["id"]:
            newest[key] = run
    result = {
        key: (
            run["conclusion"] if run["status"] == "completed" else "pending",
            run.get("html_url") or run.get("details_url") or "",
        )
        for key, run in newest.items()
    }
    # A workflow's newest run on the head that is not completed is pending, also
    # while its check runs do not exist yet (a rerun that is only queued).
    newest_flow: dict[str, dict[str, Any]] = {}
    for flow in workflow_runs:
        if (
            flow["name"] not in newest_flow
            or flow["id"] > newest_flow[flow["name"]]["id"]
        ):
            newest_flow[flow["name"]] = flow
    for name, flow in newest_flow.items():
        if flow["status"] != "completed":
            result[f"{name} / (workflow run)"] = ("pending", flow.get("html_url") or "")
    # The combined status lists the newest status per context already.
    for status in statuses:
        # States: success, pending, failure, error.
        result[f"status / {status['context']}"] = (
            status["state"],
            status.get("target_url") or "",
        )
    return result


def summarize(checks: dict[str, tuple[str, str]]) -> tuple[str, list[str]]:
    """The overall state and the failed checks, each `name: outcome link`."""
    if not checks:
        return "no checks", []
    failed = [
        f"{key}: {outcome} {link}".rstrip()
        for key, (outcome, link) in sorted(checks.items())
        if outcome not in PASSED and outcome != "pending"
    ]
    if failed:
        return "failed", failed
    if any(outcome == "pending" for outcome, _ in checks.values()):
        return "running", []
    return "passed", []


def look(pr: int, gh: Gh = gh_api) -> tuple[str, str, str, list[str]]:
    """Head sha, state, counts and failed checks of `pr`."""
    head = gh(f"{REPO}/pulls/{pr}")["head"]["sha"]
    check_runs = _pages(
        gh, f"{REPO}/commits/{head}/check-runs?filter=all", "check_runs"
    )
    workflow_runs = _pages(gh, f"{REPO}/actions/runs?head_sha={head}", "workflow_runs")
    # The combined status pages its statuses too, 30 by default.
    statuses = _pages(gh, f"{REPO}/commits/{head}/status", "statuses")
    checks = latest(check_runs, workflow_runs, statuses)
    state, failed = summarize(checks)
    counts: dict[str, int] = {}
    for outcome, _ in checks.values():
        bucket = (
            "passed"
            if outcome in PASSED
            else "pending"
            if outcome == "pending"
            else "failed"
        )
        counts[bucket] = counts.get(bucket, 0) + 1
    text = ", ".join(f"{n} {bucket}" for bucket, n in sorted(counts.items()))
    return head, state, text, failed


def main(argv: list[str] | None = None, gh: Gh = gh_api) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pr", type=int)
    parser.add_argument("--wait", action="store_true", help="poll until done")
    parser.add_argument(
        "--timeout", type=float, default=30.0, help="minutes, with --wait"
    )
    parser.add_argument(
        "--grace", type=float, default=5.0, help="minutes to wait for a first check"
    )
    parser.add_argument("--interval", type=float, default=30.0, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    started = datetime.now(UTC)
    while True:
        try:
            head, state, counts, failed = look(args.pr, gh)
        except (GhError, KeyError, TypeError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 4
        waited = datetime.now(UTC) - started
        if not args.wait or state in ("passed", "failed"):
            break
        if state == "no checks" and waited > timedelta(minutes=args.grace):
            break
        if waited > timedelta(minutes=args.timeout):
            break
        time.sleep(args.interval)
    print(f"checks {head[:7]}: {state}" + (f" ({counts})" if counts else ""))
    for line in failed:
        print(f"  {line}")
    return EXIT[state]


if __name__ == "__main__":
    sys.exit(main())
