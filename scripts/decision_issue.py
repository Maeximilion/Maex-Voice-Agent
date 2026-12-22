#!/usr/bin/env python3
"""Collect open findings of the project maintenance in exactly one issue.

Purpose: The daily project maintenance corrects what it may and reports the rest in
         the job summary - nobody reads that on their own. From it this script
         maintains a single issue: create it when something is open, update it
         daily, close it when nothing is open any more. A mention only happens for
         new findings, not every day for the same ones.
Usage  : python scripts/decision_issue.py BEFUNDE.json [--dry-run]
         BEFUNDE.json is written by scripts/project_report.py --findings-json.
Env    : GITHUB_TOKEN       the built-in token of the action. Deliberately not the
                            PAT: a mention from one's own account triggers no
                            notification at GitHub, one from github-actions does.
         GITHUB_REPOSITORY  owner/name, set automatically in an action
         DECISION_MENTION   who is mentioned, default @<repo owner>
Deps   : standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass

API_URL = "https://api.github.com"
LABEL = "projektpflege"
TITLE = "Projektpflege: offene Entscheidungen"
INTRO = "Die taegliche Projektpflege hat Punkte, die sie nicht selbst entscheiden kann."
# The keys of the reported findings are stored invisibly in the issue. Only this
# way does the next run recognize what is new, without storage of its own.
KEYS_MARKER = re.compile(r"<!-- projektpflege-keys: ([0-9a-f,]*) -->")


class IssueError(RuntimeError):
    """The issue could not be read or written."""


@dataclass
class Plan:
    """What should happen to the issue. action: none, create, update, reopen or close."""

    action: str
    body: str | None = None
    comment: str | None = None


def finding_keys(findings: dict[str, list[dict]]) -> dict[str, str]:
    """Stable key per finding and entry, the value is the display line.

    Hashed, because titles contain arbitrary text and could break the HTML
    comment. The identity is carried by the ID of the board entry: the URL alone
    is not enough, because two copies of the same issue share it - exactly that is
    a duplicate, and a third copy must count as new. Without an ID (an issue that
    is missing on the board) the URL, for drafts without a URL the label.
    """
    keys = {}
    for heading, entries in findings.items():
        for entry in entries:
            identity = (
                f"{heading}|{entry.get('id') or entry.get('url') or entry['label']}"
            )
            key = hashlib.sha1(identity.encode()).hexdigest()[:12]
            keys[key] = f"{heading}: {entry['label']}"
    return keys


def parse_keys(body: str | None) -> set[str]:
    match = KEYS_MARKER.search(body or "")
    return set(filter(None, match.group(1).split(","))) if match else set()


def render_body(findings: dict[str, list[dict]], intro: str) -> str:
    lines = [intro, ""]
    for heading, entries in findings.items():
        lines.append(f"### {heading} ({len(entries)})")
        lines.append("")
        for entry in entries:
            link = (
                f"[{entry['label']}]({entry['url']})"
                if entry.get("url")
                else entry["label"]
            )
            lines.append(f"- [ ] {link}")
        lines.append("")
    lines.append(
        "Erledigen ueber `/project` oder direkt am Board. Das Issue aktualisiert sich "
        "taeglich und schliesst sich, sobald nichts mehr offen ist."
    )
    keys = ",".join(sorted(finding_keys(findings)))
    lines.append(f"<!-- projektpflege-keys: {keys} -->")
    return "\n".join(lines)


def plan(
    existing_body: str | None,
    findings: dict[str, list[dict]],
    mention: str,
    closed: bool = False,
) -> Plan:
    """The whole decision, without network.

    existing_body=None means: there never was an issue. closed=True means: there
    is one, but it is closed. Then it is reopened instead of created anew -
    otherwise every cycle of "done" and "something open again" would pile up one
    more issue.
    """
    if not findings:
        if existing_body is None or closed:
            return Plan("none")
        return Plan(
            "close", comment="Alle Punkte sind erledigt. Das Issue schliesst sich."
        )

    if closed:
        # On closing everything counted as done. What comes back is new again and
        # is mentioned, even if its key is still in the old text.
        current = finding_keys(findings)
        listing = "\n".join(f"- {current[key]}" for key in sorted(current))
        return Plan(
            "reopen",
            body=render_body(findings, INTRO),
            comment=f"{mention} Wieder offen:\n\n{listing}",
        )

    if existing_body is None:
        # The mention is in the text only on creation. Not on later changes of the
        # text - whoever is mentioned on every update soon reads nothing at all.
        return Plan("create", body=render_body(findings, f"{mention} {INTRO}"))

    body = render_body(findings, INTRO)
    current = finding_keys(findings)
    new = sorted(key for key in current if key not in parse_keys(existing_body))
    if new:
        listing = "\n".join(f"- {current[key]}" for key in new)
        return Plan(
            "update", body=body, comment=f"{mention} Neu dazugekommen:\n\n{listing}"
        )
    if body != existing_body:
        return Plan("update", body=body)
    return Plan("none")


def rest(
    method: str, path: str, token: str, payload: dict | None = None
) -> dict | list:
    request = urllib.request.Request(
        f"{API_URL}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "maex-voice-agent-decision-issue",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise IssueError(f"{method} {path} -> {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise IssueError(f"GitHub nicht erreichbar: {exc.reason}") from exc
    return json.loads(raw) if raw else {}


def apply(repo: str, token: str, issue: dict | None, todo: Plan) -> str:
    base = f"/repos/{repo}"
    if todo.action == "none":
        return "Issue unveraendert."
    if todo.action == "create":
        try:
            rest("POST", f"{base}/labels", token, {"name": LABEL, "color": "ededed"})
        except IssueError as exc:
            # 422: the label already exists. Any other error is real.
            if "422" not in str(exc):
                raise
        created = rest(
            "POST",
            f"{base}/issues",
            token,
            {"title": TITLE, "body": todo.body, "labels": [LABEL]},
        )
        return f"Issue angelegt: {created['html_url']}"

    assert issue is not None
    number = issue["number"]
    # Mention first, then write the text. The text carries the keys of what counts
    # as reported. If we wrote it first and the comment failed afterwards, the next
    # run would consider the points reported and never mention them. This way round
    # there is at most a duplicate mention on failure - the smaller mishap.
    if todo.comment:
        rest("POST", f"{base}/issues/{number}/comments", token, {"body": todo.comment})
    if todo.body is not None:
        update: dict = {"body": todo.body}
        if todo.action == "reopen":
            update["state"] = "open"
        rest("PATCH", f"{base}/issues/{number}", token, update)
    if todo.action == "close":
        rest(
            "PATCH",
            f"{base}/issues/{number}",
            token,
            {"state": "closed", "state_reason": "completed"},
        )
        return f"Issue #{number} geschlossen."
    return f"Issue #{number} aktualisiert" + (
        " mit Erwaehnung." if todo.comment else "."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("findings", help="JSON von project_report.py --findings-json")
    parser.add_argument(
        "--dry-run", action="store_true", help="Nur zeigen, was passieren wuerde."
    )
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    # The dry run needs the token too: without reading the existing issue it would
    # always see "create" or "none", never the "update", "reopen" or "close" of the real run.
    if not repo or not token:
        print(
            "GITHUB_TOKEN und GITHUB_REPOSITORY muessen gesetzt sein, auch fuer --dry-run.",
            file=sys.stderr,
        )
        return 2
    mention = os.environ.get("DECISION_MENTION") or f"@{repo.split('/')[0]}"

    with open(args.findings, encoding="utf-8") as handle:
        findings = json.load(handle)

    try:
        issues = rest(
            "GET",
            # state=all: a closed issue is found again too and reopened.
            # Newest first, so exactly one counts.
            f"/repos/{repo}/issues?state=all&labels={LABEL}&sort=created&direction=desc&per_page=5",
            token,
        )
        # Pull requests are in the same list, an issue has no pull_request field.
        issue = next((i for i in issues if "pull_request" not in i), None)
        # An issue with empty text returns body = null. That is not the same as
        # "no issue" and must not lead to a second issue.
        todo = plan(
            (issue.get("body") or "") if issue else None,
            findings,
            mention,
            closed=bool(issue) and issue.get("state") == "closed",
        )
        if args.dry_run:
            print(f"Geplant: {todo.action}")
            if todo.comment:
                print(f"Kommentar:\n{todo.comment}")
            return 0
        print(apply(repo, token, issue, todo))
    except IssueError as exc:
        print(f"Entscheidungs-Issue fehlgeschlagen: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
