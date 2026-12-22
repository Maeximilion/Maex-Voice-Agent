#!/usr/bin/env python3
"""Add assignee and label to pull requests where they are missing.

Purpose: Every pull request gets the repo owner as assignee and a type label
         from its title (Conventional Commits: feat -> feature, fix -> bug, ...).
         That also covers old pull requests and those from bots. Only what is
         missing is set; existing labels stay, a second run changes nothing.
Usage  : python scripts/pr_metadata.py [--dry-run]
Env    : GITHUB_TOKEN       token with write access to issues and pull requests;
                            in the action the built-in one
         GITHUB_REPOSITORY  owner/name, set automatically in an action
Deps   : standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

API_URL = "https://api.github.com"

# Conventional Commit type -> existing type label of the repo. Only labels that exist:
# GitHub would silently create an unknown one when setting it.
TYPE_LABELS = {
    "feat": "feature",
    "fix": "bug",
    "docs": "docs",
    "chore": "chore",
    "ci": "chore",
    "build": "chore",
    "refactor": "refactor",
    "perf": "refactor",
    "test": "test",
}
TYPE_PREFIX = re.compile(r"^(?P<type>[a-z]+)(\([^)]*\))?!?:")


class MetadataError(RuntimeError):
    """GitHub could not be read or written."""


def derive_label(title: str) -> str | None:
    """The type label from the title. None if the title carries no known type -
    better no label than a guessed one."""
    match = TYPE_PREFIX.match(title.strip())
    return TYPE_LABELS.get(match.group("type")) if match else None


def missing(pull: dict, owner: str) -> dict[str, list[str]]:
    """What is missing on a pull request. Empty if there is nothing to do."""
    change: dict[str, list[str]] = {}
    if not pull.get("assignees"):
        change["assignees"] = [owner]
    if not pull.get("labels") and (label := derive_label(pull["title"])):
        change["labels"] = [label]
    return change


def rest(method: str, path: str, token: str, payload: dict | None = None):
    request = urllib.request.Request(
        f"{API_URL}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "maex-voice-agent-pr-metadata",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise MetadataError(f"{method} {path} -> {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise MetadataError(f"GitHub nicht erreichbar: {exc.reason}") from exc
    return json.loads(raw) if raw else {}


def all_pulls(repo: str, token: str) -> list[dict]:
    pulls: list[dict] = []
    page = 1
    while True:
        batch = rest(
            "GET", f"/repos/{repo}/pulls?state=all&per_page=100&page={page}", token
        )
        pulls.extend(batch)
        if len(batch) < 100:
            return pulls
        page += 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="Nur zeigen, was gesetzt wuerde."
    )
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repo:
        print(
            "GITHUB_TOKEN und GITHUB_REPOSITORY muessen gesetzt sein.", file=sys.stderr
        )
        return 2
    owner = repo.split("/")[0]

    try:
        changes = [
            (pull, change)
            for pull in all_pulls(repo, token)
            if (change := missing(pull, owner))
        ]
        for pull, change in changes:
            summary = ", ".join(
                f"{key}={','.join(values)}" for key, values in change.items()
            )
            print(f"#{pull['number']}: {summary}")
            if args.dry_run:
                continue
            # For pull requests, labels and assignees go through the issue endpoint.
            base = f"/repos/{repo}/issues/{pull['number']}"
            if "assignees" in change:
                rest(
                    "POST",
                    f"{base}/assignees",
                    token,
                    {"assignees": change["assignees"]},
                )
            if "labels" in change:
                rest("POST", f"{base}/labels", token, {"labels": change["labels"]})
    except MetadataError as exc:
        print(f"PR-Metadaten fehlgeschlagen: {exc}", file=sys.stderr)
        return 1

    verb = "wuerden ergaenzt" if args.dry_run else "ergaenzt"
    print(f"{len(changes)} Pull Requests {verb}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
