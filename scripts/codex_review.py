#!/usr/bin/env python3
"""Where Codex's review of a pull request's head stands, optionally waiting for it.

/ship step 2 and every fix round (docs/21_REVIEW_AUTOMATION.md "Working rules in force"):

    python3 scripts/codex_review.py 371          # one look
    python3 scripts/codex_review.py 371 --wait   # until done, stalled or timed out

Prints one line, `codex <head>: <state>`, plus the unresolved findings when
there are any. Exit 0 clean, 1 findings, 2 not done yet (running, or no review
of this head started), 3 stalled, 4 an API call failed. Needs an authenticated
`gh`, stdlib only. The review threads come over GraphQL; where Claude Code's
cloud sessions refuse GraphQL, over the REST route their proxy serves.

Codex starts by itself on "PR opened" and on every push ("New commits") and is
done in 4 to 8 minutes, so `@codex review` after a push only duplicates it. A
run can hang without any sign: on PR #371 (26.10.2026) two runs stayed
"running" with no review, comment or reaction, one of them with no manual
request at all. Both had thread replies (each a review on the head) posted
within seconds of the push; the runs without such replies finished. Hence:
answer review threads before the push, and treat "stalled" (running for more
than 10 minutes, or no review of the head started within 10 minutes of
waiting) as the one case for a single `@codex review`. That request restarts the
10 minutes: Codex keeps the old "running since" in its summary, and on PR #381
(27.10.2026) the wait read "stalled" at once and the merge went ahead 25 seconds
before the clean review of the head. This script never comments.

How the result shows (seen on #370 and #371): the bot's summary comment carries
`codex-review-state:v1 {...}`; done is `"status":"completed"`, whose
`commit_sha` is the head, or null on a review with findings. Findings come as a
review by the bot whose `commit_id` is the head, with inline comments; a clean
review leaves `has_any_findings: false` and a +1 on the pull request.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

BOT = "chatgpt-codex-connector[bot]"
REPO = "repos/{owner}/{repo}"  # gh fills in the repository of the checkout
# Measured runs took 0:54, 1:56, 3:50 and 6:38 minutes (#370, #371): 1.5 times
# the slowest, so a hung run is named within minutes, not after a long wait.
STALLED_AFTER = timedelta(minutes=10)
_STATE = re.compile(r"codex-review-state:v1 (\{.*?\}\}) -->")
_SINCE = re.compile(r'Running\*\* since <relative-time datetime="([^"]+)"')

EXIT = {
    "clean": 0,
    "clean, threads resolved": 0,
    "findings": 1,
    "open threads": 1,
    "running": 2,
    "not started": 2,
    "stalled": 3,
    "declined": 3,
}
# Unresolved review threads, first comment each (plain REST cannot tell
# resolved; the cloud proxy's `ccr/review_threads` can, see `_rest_threads`).
THREADS = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isResolved
          comments(first: 1) {
            nodes {
              databaseId path line originalLine body
              author { login }
              pullRequestReview { databaseId }
            }
          }
        }
      }
    }
  }
}
"""

Gh = Callable[[str], list[dict[str, Any]]]
Gq = Callable[[int], list[dict[str, Any]]]


class GhError(Exception):
    pass


def gh_api(path: str) -> list[dict[str, Any]]:
    """Every item of a REST list (all pages), or a single object as one item."""
    res = subprocess.run(
        [
            "gh",
            "api",
            "--paginate",
            path,
            "--jq",
            'if type == "array" then .[] else . end',
        ],
        capture_output=True,
        text=True,
        # gh prints UTF-8; the locale codepage (cp1252 on Windows) crashed on Codex's emojis.
        encoding="utf-8",
    )
    if res.returncode != 0:
        raise GhError(res.stderr.strip() or f"gh api {path} exited {res.returncode}")
    return [json.loads(line) for line in res.stdout.splitlines() if line.strip()]


def _graphql_threads(pr: int) -> list[dict[str, Any]]:
    """Every review thread over GraphQL, each with its first comment, over all
    pages: past the first 100 threads a new finding must not go unseen (Codex
    PR #373)."""
    res = subprocess.run(
        [
            "gh",
            "api",
            "graphql",
            "--paginate",
            "--jq",
            ".data.repository.pullRequest.reviewThreads.nodes[]",
            "-F",
            "owner={owner}",
            "-F",
            "name={repo}",
            "-F",
            f"number={pr}",
            "-f",
            f"query={THREADS}",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if res.returncode != 0:
        raise GhError(res.stderr.strip() or f"gh api graphql exited {res.returncode}")
    return [json.loads(line) for line in res.stdout.splitlines() if line.strip()]


def _rest_threads(pr: int, gh: Gh = gh_api) -> list[dict[str, Any]]:
    """The same threads in the same shape without GraphQL, which Claude Code's
    cloud sessions refuse: their proxy serves `ccr/review_threads` (resolved
    state and comment ids per thread), and the review comments carry author,
    place, text and review id. That route exists only behind the proxy, so it
    is the fallback, not the first try."""
    by_id = {c["id"]: c for c in gh(f"{REPO}/pulls/{pr}/comments?per_page=100")}
    nodes = []
    for thread in gh(f"{REPO}/pulls/{pr}/ccr/review_threads"):
        ids = thread.get("comment_ids") or []
        first = by_id.get(ids[0]) if ids else None
        comments = []
        if first is not None:
            comments.append(
                {
                    "databaseId": first["id"],
                    "path": first.get("path"),
                    "line": first.get("line"),
                    "originalLine": first.get("original_line"),
                    "body": first.get("body", ""),
                    # GraphQL names a bot without the "[bot]" REST adds.
                    "author": {"login": first["user"]["login"].removesuffix("[bot]")},
                    "pullRequestReview": {
                        "databaseId": first.get("pull_request_review_id")
                    },
                }
            )
        nodes.append(
            {"isResolved": thread["resolved"], "comments": {"nodes": comments}}
        )
    return nodes


def gh_threads(pr: int) -> list[dict[str, Any]]:
    """The first comment of every unresolved review thread by Codex: GraphQL
    first (it works wherever gh is logged in), REST when GraphQL is refused."""
    try:
        nodes = _graphql_threads(pr)
    except GhError as graphql_error:
        try:
            nodes = _rest_threads(pr)
        except GhError as rest_error:
            raise GhError(
                f"{graphql_error}; REST fallback: {rest_error}"
            ) from rest_error
    return [
        t["comments"]["nodes"][0]
        for t in nodes
        if not t["isResolved"]
        and t["comments"]["nodes"]
        and t["comments"]["nodes"][0]["author"]["login"] == BOT.removesuffix("[bot]")
    ]


def _code(summary: str | None) -> dict[str, Any]:
    match = _STATE.search(summary or "")
    return json.loads(match.group(1))["code_review"] if match else {}


def state(
    head: str,
    summary: str | None,
    reviews: list[dict[str, Any]],
    now: datetime,
    asked: datetime | None = None,
) -> str:
    """Codex's state for `head` from its summary comment and its reviews.

    The state comment decides. A review by the bot on the head only stands in
    for the commit a completed state left out (`commit_sha: null`, PR #371): a
    reply of Codex to an old thread is a review on the head too, also while the
    run is going on (Codex PR #373). `asked` is the newest `@codex review`
    comment: a running review is timed from it when it came later."""
    code = _code(summary)
    sha, status = code.get("commit_sha"), code.get("status")
    if sha == head and status == "running":
        since = _SINCE.search(summary or "")
        started = datetime.fromisoformat(since.group(1)) if since else now
        if asked and asked > started:
            started = asked
        return "stalled" if now - started > STALLED_AFTER else "running"
    if status == "completed" and sha == head:
        return "findings" if code.get("has_any_findings") else "clean"
    on_head = any(r["user"]["login"] == BOT and r["commit_id"] == head for r in reviews)
    if status == "completed" and sha is None and on_head:
        return "findings"
    return "not started"


def look(
    pr: int, gh: Gh = gh_api, gq: Gq = gh_threads, now: datetime | None = None
) -> tuple[str, str, list[dict[str, Any]]]:
    """Head sha, state and Codex's unresolved threads, each marked `new` when it
    came with the review of this head.

    Codex's "findings" also count threads of earlier heads that were answered
    but never resolved (PR #371: a head without any new finding read
    `has_any_findings: true`), and the merge gate refuses while the state says
    unresolved. Such a head reads "open threads", or "clean, threads resolved"
    once none is left: Codex does not update its state when a thread is
    resolved, so the merge gate still needs a comment `Merge gate: <sha>`."""
    now = now or datetime.now(UTC)
    head = gh(f"{REPO}/pulls/{pr}")[0]["head"]["sha"]
    every = gh(f"{REPO}/issues/{pr}/comments?per_page=100")
    bot = [c for c in every if c["user"]["login"] == BOT]
    requests = [
        c["created_at"]
        for c in every
        if c["user"]["login"] != BOT and "@codex review" in c["body"]
    ]
    comments = [c for c in bot if _STATE.search(c["body"])]
    summary = max(comments, key=lambda c: c["updated_at"])["body"] if comments else None
    if not comments and bot:
        # Codex answered instead of reviewing (PR #373: the description named
        # `@codex review`, Codex took it for a task and asked for an
        # environment, then reviewed none of the pushes). Its words say why.
        reply = max(bot, key=lambda c: c["created_at"])
        if requests and max(requests) > reply["created_at"]:
            return head, "not started", []  # asked again after the answer
        first = reply["body"].strip().split("\n", 1)[0]
        return head, "declined", [{"reply": first}]
    reviews = gh(f"{REPO}/pulls/{pr}/reviews?per_page=100")
    asked = datetime.fromisoformat(max(requests)) if requests else None
    current = state(head, summary, reviews, now, asked)
    if current != "findings":
        return head, current, []
    ids = {
        r["id"] for r in reviews if r["user"]["login"] == BOT and r["commit_id"] == head
    }
    threads = [
        {**c, "new": (c.get("pullRequestReview") or {}).get("databaseId") in ids}
        for c in gq(pr)
    ]
    if not any(t["new"] for t in threads):
        if _code(summary).get("commit_sha") != head:
            # The bot's review on the head made no thread of its own: a reply,
            # not a result. Nothing says this head was reviewed.
            return head, "not started", []
        current = "open threads" if threads else "clean, threads resolved"
    return head, current, threads


def _title(body: str) -> str:
    """The headline of a finding: its first line without the badge and bold
    (`**<sub><sub>![P2 Badge](...)</sub></sub>  Title**`), so P0 to P2 stay."""
    line = body.split("\n", 1)[0]
    badge = re.search(r"!\[(P\d) Badge\]", line)
    line = re.sub(r"!\[[^\]]*\]\([^)]*\)|</?sub>|\*\*", "", line).strip()
    return f"{badge.group(1)} {line}" if badge else line[:100]


def main(argv: list[str] | None = None, gh: Gh = gh_api, gq: Gq = gh_threads) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pr", type=int)
    parser.add_argument(
        "--wait", action="store_true", help="poll until done or stalled"
    )
    parser.add_argument(
        "--timeout", type=float, default=12.0, help="minutes, with --wait"
    )
    parser.add_argument("--interval", type=float, default=30.0, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    started = datetime.now(UTC)
    while True:
        try:
            head, current, findings = look(args.pr, gh, gq)
        except (GhError, KeyError, IndexError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 4
        waited = datetime.now(UTC) - started
        if current == "not started" and waited > STALLED_AFTER:
            current = "stalled"
        done = current in EXIT and current not in ("running", "not started")
        if done or not args.wait or waited > timedelta(minutes=args.timeout):
            break
        time.sleep(args.interval)
    print(f"codex {head[:7]}: {current}")
    if current == "declined":
        print(f"  Codex answered: {findings[0]['reply']}")
        print(
            "  A PR description or comment that names `@codex` makes it a task; "
            "remove the mention, then one comment `@codex review`"
        )
        return EXIT[current]
    for c in findings:
        where = f"{c['path']}:{c.get('line') or c.get('originalLine')}"
        older = "" if c["new"] else " (earlier head: resolve it once answered)"
        print(f"  {c['databaseId']} {where} {_title(c['body'])}{older}")
    if current == "stalled":
        print("  one comment `@codex review` (never a second one)")
    if current == "clean, threads resolved":
        print(
            "  Codex's state still counts the resolved threads; the merge gate needs "
            f"a comment that opens with `Merge gate: {head}`"
        )
    return EXIT[current]


if __name__ == "__main__":
    sys.exit(main())
