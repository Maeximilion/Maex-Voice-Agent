"""`scripts/dependency_check.sh` against a throwaway repository and a stand-in gh.

The script tells whether a Dependabot PR carries a current GO report of its dependency
qualification (docs/21 "Dependency qualification", #1142); the merge gate runs it. Every
test builds a bare origin whose `main` holds a pin file, and a PR ref `refs/pull/5/head`
that bumps it; the stand-in gh answers the GraphQL read of the PR and the REST calls from files and keeps
what `--post` sends. Needs bash, git and jq; under `make test` (api container) the tests
are skipped, in CI a missing tool is a failure.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.tests.test_scripts_backup import BASH

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "dependency_check.sh"
FAKE_GH = r"""#!/bin/sh
echo "$*" >> "$FAKE/asked"
# gh 2.45 (Ubuntu 24.04) has no closingIssuesReferences in `pr view --json`.
[ "$1" = pr ] && { echo 'Unknown JSON field: "closingIssuesReferences"' >&2; exit 1; }
[ "$2" = graphql ] && exec cat "$FAKE/pr.json"
method=GET path= body=
while [ $# -gt 0 ]; do
  case "$1" in
    --method) method=$2; shift ;;
    -F) body=${2#body=@}; method=${method#GET}; method=${method:-POST}; shift ;;
    --jq) shift ;;
    repos/*|user) path=$1 ;;
  esac
  shift
done
case "$path" in
  user) echo tester ;;
  */timeline*) cat "$FAKE/timeline.json" ;;
  */comments*)
    if [ -n "$body" ]; then cp "$body" "$FAKE/sent-$method"; echo '{}'
    else cat "$FAKE/comments.json"; fi ;;
  repos/*/issues/*) cat "$FAKE/issue-${path##*/}.json" ;;
esac
"""


@pytest.fixture
def dep(tmp_path):
    missing = next((t for t in ("git", "jq") if not shutil.which(t)), None)
    missing = "bash" if BASH is None else missing
    if missing:
        if os.environ.get("CI"):
            pytest.fail(f"dependency check tests need {missing}")
        pytest.skip(f"dependency check tests need {missing}")

    config = tmp_path / "gitconfig"
    config.write_text("", encoding="utf-8")
    fake = tmp_path / "fake"
    fake.mkdir()
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(FAKE_GH, encoding="utf-8", newline="\n")
    gh.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{gh.parent}{os.pathsep}{os.environ['PATH']}",
        "FAKE": str(fake),
        "GIT_CONFIG_GLOBAL": str(config),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def git(cwd: Path, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(work))

    def commit(files: dict[str, str], ref: str) -> str:
        for name, text in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text, encoding="utf-8")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", ", ".join(files))
        git(work, "push", "-q", "-f", str(origin), f"HEAD:{ref}")
        return git(work, "rev-parse", "HEAD")

    commit(
        {"api/requirements.txt": "fastapi==1.0.0\n", "docs/STATUS.md": "1\n"}, "main"
    )
    git(work, "switch", "-q", "-c", "dependabot/pip/api/fastapi")
    current = {
        "head": commit({"api/requirements.txt": "fastapi==1.0.1\n"}, "refs/pull/5/head")
    }

    def push(files: dict[str, str]) -> None:
        current["head"] = commit(files, "refs/pull/5/head")
        pr()

    def land_on_main(files: dict[str, str]) -> None:
        git(work, "switch", "-q", "main")
        commit(files, "main")
        git(work, "switch", "-q", "dependabot/pip/api/fastapi")
        git(work, "merge", "-q", "--no-edit", "main")
        git(work, "push", "-q", "-f", str(origin), "HEAD:refs/pull/5/head")
        current["head"] = git(work, "rev-parse", "HEAD")
        pr()

    def pr(closes: tuple[int, ...] = ()) -> None:
        body = {
            "url": f"{origin.as_posix()}/pull/5",
            "headRefOid": current["head"],
            "closingIssuesReferences": {"nodes": [{"number": c} for c in closes]},
        }
        (fake / "pr.json").write_text(json.dumps(body), encoding="utf-8")

    def comments(*bodies: str, who: str = "OWNER", login: str = "tester") -> None:
        items = [
            {
                "id": 40 + i,
                "user": {"login": login},
                "author_association": who,
                "updated_at": f"2026-12-11T10:0{i}:00Z",
                "body": body,
            }
            for i, body in enumerate(bodies)
        ]
        (fake / "comments.json").write_text(json.dumps(items), encoding="utf-8")

    def linked(*issues: dict) -> None:
        events = [{"event": "commented"}] + [
            {"event": "cross-referenced", "source": {"issue": issue}}
            for issue in issues
        ]
        (fake / "timeline.json").write_text(json.dumps(events), encoding="utf-8")

    def issue(number: int, body: str) -> None:
        (fake / f"issue-{number}.json").write_text(
            json.dumps({"number": number, "body": body}), encoding="utf-8"
        )

    def run(*args: str, folder: str = "."):
        assert BASH is not None  # checked at the top of this fixture
        return subprocess.run(
            [BASH, SCRIPT.as_posix(), "5", *args],
            cwd=work / folder,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )

    def fingerprint(folder: str = ".") -> str:
        line = run(folder=folder).stdout.splitlines()[0]
        assert line.startswith("fingerprint ")
        return line.split()[1]

    def report(
        fp: str, verdict: str = "GO", tier: str = "routine", text: str = ""
    ) -> str:
        return f"Dependency qualification: {tier} {verdict} {fp}\r\n\r\n{text}"

    pr()
    comments()
    linked()
    return SimpleNamespace(
        run=run,
        push=push,
        land_on_main=land_on_main,
        pr=pr,
        comments=comments,
        linked=linked,
        issue=issue,
        fingerprint=fingerprint,
        report=report,
        sent=lambda method: (fake / f"sent-{method}").read_text(encoding="utf-8"),
        was_sent=lambda method: (fake / f"sent-{method}").exists(),
        tmp=tmp_path,
    )


def test_a_pr_without_a_report_fails_and_names_the_way(dep):
    done = dep.run()
    assert done.returncode == 1
    assert done.stdout.startswith("fingerprint ")
    assert "has no dependency qualification report" in done.stderr
    assert "--post" in done.stderr


def test_a_current_go_report_passes(dep):
    dep.comments(dep.report(dep.fingerprint()))
    done = dep.run()
    assert done.returncode == 0, done.stderr
    assert "report routine GO" in done.stdout


def test_post_writes_one_report_and_edits_it_in_place(dep):
    text = dep.tmp / "report.md"
    text.write_text("Upstream: 1.0.1 is a stable patch.\n", encoding="utf-8")

    first = dep.run("--post", "routine", "GO", str(text))
    assert "report posted" in first.stdout
    sent = dep.sent("POST")
    assert sent.startswith(
        f"Dependency qualification: routine GO {dep.fingerprint()}\n\n"
    )
    assert sent.endswith("Upstream: 1.0.1 is a stable patch.\n")

    dep.comments(sent)  # what GitHub now holds
    assert dep.run().returncode == 0

    # A second run edits this account's comment instead of adding one.
    second = dep.run("--post", "elevated", "GO", str(text))
    assert "report updated" in second.stdout
    assert dep.sent("PATCH").startswith("Dependency qualification: elevated GO")
    assert "issues/comments/40" in (dep.tmp / "fake" / "asked").read_text(
        encoding="utf-8"
    )


def test_markdown_and_an_untouched_main_keep_it_current_code_makes_it_stale(dep):
    dep.comments(dep.report(dep.fingerprint()))
    dep.push({"docs/STATUS.md": "2\n"})  # the status bump
    dep.land_on_main({"api/other.py": "x = 1\n"})  # a merge from main
    assert dep.run().returncode == 0

    dep.push({"api/requirements.txt": "fastapi==1.0.2\n"})  # a Dependabot recreate
    done = dep.run()
    assert done.returncode == 1
    assert "the report is stale" in done.stderr


def test_no_go_a_bad_first_line_and_bad_arguments_fail(dep):
    dep.comments(dep.report(dep.fingerprint(), verdict="NO-GO"))
    done = dep.run()
    assert done.returncode == 1
    assert "NO-GO" in done.stderr

    dep.comments(dep.report(dep.fingerprint(), tier="trivial"))
    assert "first line is not" in dep.run().stderr

    assert dep.run("--post", "routine", "GO").returncode == 2
    assert dep.run("--post", "routine", "MAYBE", str(SCRIPT)).returncode == 2


def test_only_a_trusted_report_counts(dep):
    dep.comments(dep.report(dep.fingerprint()), who="NONE", login="stranger")
    assert "has no dependency qualification report" in dep.run().stderr


def test_the_report_names_every_open_trusted_issue_that_mentions_the_pr(dep):
    def issue(number: int, **extra) -> dict:
        base = {
            "number": number,
            "state": "open",
            "author_association": "OWNER",
            "title": f"qualify {number}",
            "body": "- [ ] runtime test\n- [x] upstream read\n",
        }
        return {**base, **extra}

    dep.linked(
        issue(1141),
        issue(90, state="closed"),
        issue(91, author_association="NONE"),
        issue(92, pull_request={"url": "x"}),
    )
    dep.comments(dep.report(dep.fingerprint(), text="Nothing linked."))
    done = dep.run()
    assert done.returncode == 1
    assert "linked #1141 open, 1 open items" in done.stdout
    assert "does not name open issue #1141" in done.stderr
    assert "#90" not in done.stderr + done.stdout
    assert "#91" not in done.stderr and "#92" not in done.stderr

    dep.comments(dep.report(dep.fingerprint(), text="Refs #1141: read."))
    assert dep.run().returncode == 0
    # #11410 is not #1141.
    dep.comments(dep.report(dep.fingerprint(), text="Refs #11410"))
    assert dep.run().returncode == 1


def test_closing_an_issue_with_an_open_checklist_fails(dep):
    dep.comments(dep.report(dep.fingerprint()))
    dep.pr(closes=(1141,))
    dep.issue(1141, "## Acceptance\n- [x] split\n  - [ ] migration drill\n")
    done = dep.run()
    assert done.returncode == 1
    assert "would close #1141, which has 1 open checklist items" in done.stderr

    dep.issue(1141, "- [x] split\n- [x] migration drill\n")
    assert dep.run().returncode == 0


def test_a_run_from_a_subfolder_sees_pins_elsewhere(dep):
    """Codex on #1200: `.` limited the diff to the folder the check ran in, so a
    run from api/ kept a report current after a deploy/ pin moved."""
    assert dep.fingerprint("api") == dep.fingerprint()
    dep.comments(dep.report(dep.fingerprint("api")))
    assert dep.run(folder="api").returncode == 0

    dep.push({"deploy/compose.yml": "image: ntfy:2.38.3\n"})
    done = dep.run(folder="api")
    assert done.returncode == 1
    assert "the report is stale" in done.stderr
