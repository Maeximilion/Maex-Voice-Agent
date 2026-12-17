"""`.claude/hooks/merge_gate.sh` against a throwaway repository and a stand-in gh.

PR #339 was merged straight after a fix round without the status bump (docs/HISTORY.md),
so the gate blocks `gh pr merge` until CI, the sync with `main`, the bump and a clean
review hold on the head commit. Every test builds a bare origin whose `main` carries a
status version and a pull ref `refs/pull/7/head` for the branch, and a stand-in gh that
answers the REST reads (the PR, its check runs, workflow runs, commit statuses and
comments, page by page) from files. Since #1274 the gate reads REST only, so cloud
sessions, which refuse GraphQL, pass it too, and it also takes the REST merge over
`gh api`. Needs bash, git and jq; under `make test` (api container) the tests are
skipped, in CI a missing tool is a failure.
"""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.tests.test_scripts_backup import BASH

HOOK = Path(__file__).resolve().parents[2] / ".claude" / "hooks" / "merge_gate.sh"
CODEX = "chatgpt-codex-connector[bot]"


def check(
    name: str,
    conclusion: str | None = "success",
    *,
    id: int = 1,
    status: str = "completed",
    suite: int = 1,
    app: str = "github-actions",
) -> dict:
    """A check run as the REST check-runs listing gives it."""
    return {
        "id": id,
        "name": name,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "check_suite": {"id": suite},
        "app": {"slug": app},
    }


GREEN = [check("test", id=1), check("docs", "skipped", id=2)]
# Workflow name per check suite id, as the workflow runs listing gives it.
FLOWS = {1: "CI", 2: "Nightly", 3: "PR title"}
# The REST merge, braces doubled for str.format.
REST = (
    "gh api -X PUT repos/{{owner}}/{{repo}}/pulls/7/merge "
    "-f sha={sha} -f merge_method=merge"
)


@pytest.fixture
def gate(tmp_path):
    missing = next((t for t in ("git", "jq") if not shutil.which(t)), None)
    missing = "bash" if BASH is None else missing
    if missing:
        if os.environ.get("CI"):
            pytest.fail(f"merge gate tests need {missing}")
        pytest.skip(f"merge gate tests need {missing}")

    empty_config = tmp_path / "gitconfig"
    empty_config.write_text("", encoding="utf-8")
    fake = tmp_path / "fake"
    fake.mkdir()
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    # GraphQL only for scripts/dependency_check.sh; the gate itself reads REST. Page
    # n > 1 of a listing comes from `<name>.<n>.json`. The timeline answers with the
    # comments, which hold no cross-reference.
    gh.write_text(
        """#!/bin/sh
echo "$*" >> "$FAKE/asked"
[ "$2" = graphql ] && exec cat "$FAKE/view.json"
for a; do case $a in repos/*) path=$a ;; esac; done
case $path in
  */check-runs*) f=check-runs ;;
  */actions/runs*) f=runs ;;
  */status | */status?*) f=status ;;
  */comments* | */timeline*) f=comments ;;
  */pulls/*) f=pr ;;
  *) echo "unexpected gh $*" >&2; exit 1 ;;
esac
page=$(echo "$path" | sed -n 's/.*[?&]page=\\([0-9]*\\).*/\\1/p')
[ "${page:-1}" = 1 ] || f=$f.$page
exec cat "$FAKE/$f.json"
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{gh.parent}{os.pathsep}{os.environ['PATH']}",
        "FAKE": str(fake),
        "GIT_CONFIG_GLOBAL": str(empty_config),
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

    origin, work, checkout = tmp_path / "origin.git", tmp_path / "work", tmp_path / "co"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(work))
    git(work, "remote", "add", "origin", str(origin))

    def commit(name: str, version: str | None = None) -> str:
        status = work / "docs" / "01_STATUS.md"
        status.parent.mkdir(exist_ok=True)
        if version:
            status.write_text(
                f"> Status: 21.10.2026 · Status version: {version}\n", encoding="utf-8"
            )
        (work / "work.txt").write_text(f"{name}\n", encoding="utf-8")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", name)
        return git(work, "rev-parse", "HEAD")

    def land_on_main(name: str) -> None:
        git(work, "switch", "-q", "main")
        commit(name)
        git(work, "push", "-q", "origin", "main")

    base = commit("first", "1.0.0")
    git(work, "push", "-q", "origin", "main")
    git(work, "switch", "-q", "-c", "feature")
    head = commit("feature", "1.0.1")
    git(work, "push", "-q", "origin", "HEAD:refs/pull/7/head")

    def side_branch(number: int, *files: str, version: str | None = None) -> str:
        """A branch off main that changes only `files`, and the status version if given."""
        git(work, "switch", "-q", "-c", f"side-{number}", "main")
        for name in files:
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(f"{number}\n", encoding="utf-8")
        if version:
            header = f"> Status: 21.10.2026 · Status version: {version}\n"
            if (
                version == "prepended"
            ):  # a higher number in a note above the real header
                header = "<!-- Status version: 9.0.0 -->\n> Status: 21.10.2026 · Status version: 1.0.0\n"
            (work / "docs" / "01_STATUS.md").write_text(header, encoding="utf-8")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", f"side {number}")
        git(work, "push", "-q", "origin", f"HEAD:refs/pull/{number}/head")
        sha = git(work, "rev-parse", "HEAD")
        git(work, "switch", "-q", "feature")
        return sha

    def stacked() -> str:
        """The PR stacked on `pred`, after `pred` merged into main with a merge
        commit: the head holds all of main but that commit."""
        git(work, "switch", "-q", "-c", "pred", "main")
        pred = commit("predecessor", "1.0.1")
        git(work, "switch", "-q", "-c", "stacked")
        sha = commit("stacked", "1.0.2")
        git(work, "push", "-q", "-f", "origin", "HEAD:refs/pull/7/head")
        git(work, "switch", "-q", "main")
        git(work, "merge", "-q", "--no-ff", "--no-edit", pred)
        git(work, "push", "-q", "origin", "main")
        git(work, "switch", "-q", "feature")
        return sha

    def land_file_on_main(name: str) -> None:
        git(work, "switch", "-q", "main")
        (work / name).write_text("main\n", encoding="utf-8")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", name)
        git(work, "push", "-q", "origin", "main")
        git(work, "switch", "-q", "feature")

    generated = side_branch(8, "README.md", ".github/assets/flow.svg")
    code = side_branch(9, "README.md", "api/app.py")
    versions = {
        v: (n, side_branch(n, "api/app.py", version=v))
        for n, v in ((10, "1.0.00"), (11, "1.0.0.1"), (12, "1.0.10"), (13, "prepended"))
    }
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    hook = checkout / ".claude" / "hooks" / "merge_gate.sh"
    hook.parent.mkdir(parents=True)
    shutil.copyfile(HOOK, hook)

    current = {"sha": head}

    def write(name: str, body) -> None:
        (fake / f"{name}.json").write_text(json.dumps(body), encoding="utf-8")

    def pr(
        checks=GREEN,
        branch="feature",
        sha=None,
        number=7,
        base="main",
        statuses=(),
        more_checks=None,
        flow_runs=None,
    ) -> None:
        """`more_checks`: a second page of check runs; the first then holds 100.
        `flow_runs`: extra workflow runs, each `(id, suite, workflow name, status)`."""
        current["sha"] = sha or head
        url = f"{origin.as_posix()}/pull/{number}"
        write(
            "pr",
            {
                "number": number,
                "html_url": url,
                "head": {"sha": current["sha"], "ref": branch},
                "base": {"ref": base},
            },
        )
        write("view", {"url": url, "headRefOid": current["sha"]})
        write("check-runs", {"total_count": len(checks), "check_runs": list(checks)})
        (fake / "check-runs.2.json").unlink(missing_ok=True)
        if more_checks is not None:
            write("check-runs.2", {"check_runs": more_checks})
        flows = [
            {"id": s, "name": n, "check_suite_id": s, "status": "completed"}
            for s, n in FLOWS.items()
        ]
        flows += [
            {"id": i, "name": n, "check_suite_id": s, "status": st}
            for i, s, n, st in flow_runs or ()
        ]
        write("runs", {"workflow_runs": flows})
        write("status", {"state": "pending", "statuses": list(statuses)})

    def comments(*items: dict, page_two: list | None = None) -> None:
        """`page_two`: a second page of comments; the first then needs 100."""
        write("comments", list(items))
        (fake / "comments.2.json").unlink(missing_ok=True)
        if page_two is not None:
            write("comments.2", page_two)

    def codex(sha: str, open_findings: bool | None = False, at: str = "08:00") -> dict:
        state = {
            "code_review": {
                "commit_sha": sha,
                "has_unresolved_findings": open_findings,
                "status": "completed",
            }
        }
        body = f"<!-- codex-review-state:v1 {json.dumps(state)} -->\n\n## Codex"
        return {
            "user": {"login": CODEX},
            "author_association": "NONE",
            "updated_at": f"2026-10-21T{at}:00Z",
            "body": body,
        }

    def run(
        command: str | None = None, folder: Path = checkout, shims: Path | None = None
    ):
        """`folder` is the hook input's cwd, where the command would run. `shims`: a
        folder of stand-in tools that come first on the PATH."""
        assert BASH is not None  # checked at the top of this fixture
        sha = current["sha"]
        command = (command or "gh pr merge 7 --merge --match-head-commit {sha}").format(
            sha=sha
        )
        payload = json.dumps(
            {
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "cwd": str(folder),
            }
        )
        return subprocess.run(
            [BASH, hook.as_posix()],
            input=payload,
            cwd=tmp_path,
            env={**env, "PATH": f"{shims}{os.pathsep}{env['PATH']}"} if shims else env,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )

    def renamed() -> str:
        """A branch that moves a code file onto README.md."""
        git(work, "switch", "-q", "-c", "side-14", "main")
        git(work, "mv", "work.txt", "README.md")
        git(work, "commit", "-q", "-m", "move")
        git(work, "push", "-q", "origin", "HEAD:refs/pull/14/head")
        sha = git(work, "rev-parse", "HEAD")
        git(work, "switch", "-q", "feature")
        return sha

    pr()
    comments(codex(head))
    return SimpleNamespace(
        git=git,
        checkout=checkout,
        base=base,
        head=head,
        generated=generated,
        code=code,
        versions=versions,
        pr=pr,
        comments=comments,
        codex=codex,
        run=run,
        land_on_main=land_on_main,
        land_file_on_main=land_file_on_main,
        stacked=stacked,
        renamed=renamed,
        asked=fake / "asked",
    )


def test_a_ready_pr_passes(gate):
    assert gate.run().returncode == 0


def test_other_commands_pass_without_asking_github(gate):
    for command in (
        "git status",
        "git merge origin/main",
        "gh pr view 7 && git merge origin/main",
        "gh pr view 7 --json mergeable,mergeStateStatus",
        "gh api repos/{{owner}}/{{repo}}/pulls/7 --jq .mergeable",
        "gh api repos/{{owner}}/{{repo}}/pulls/7 --jq .merged",
        'gh api repos/{{owner}}/{{repo}}/issues/7/comments -f body="Merge gate: abc"',
    ):
        assert gate.run(command).returncode == 0
    mention = gate.run('git commit -m "docs: gh pr merge needs a gate"')
    assert mention.returncode == 2
    assert "gh pr merg[e]" in mention.stderr
    assert not gate.asked.exists()


def test_a_pending_or_failed_check_blocks(gate):
    gate.pr(checks=[*GREEN, check("lint", status="in_progress", id=3)])
    done = gate.run()
    assert done.returncode == 2
    assert "CI / lint: in_progress" in done.stderr

    # A legacy commit status counts too.
    gate.pr(statuses=[{"context": "ci/legacy", "state": "failure"}])
    assert "ci/legacy: failure" in gate.run().stderr
    gate.pr(statuses=[{"context": "ci/legacy", "state": "pending"}])
    assert "ci/legacy: pending" in gate.run().stderr
    gate.pr(statuses=[{"context": "ci/legacy", "state": "success"}])
    assert gate.run().returncode == 0

    # A check of an app outside GitHub Actions goes by the app's name.
    gate.pr(checks=[*GREEN, check("scan", "failure", id=4, suite=9, app="guard")])
    assert "guard / scan: failure" in gate.run().stderr

    gate.pr(checks=[])
    assert "no check reported yet" in gate.run().stderr


def test_a_check_that_ran_twice_counts_by_its_newest_run(gate):
    """The newest run has the higher id, whatever order the runs finished in."""

    def title(conclusion: str | None, id: int, status: str = "completed") -> dict:
        return check("title", conclusion, id=id, status=status, suite=3)

    # Cancelled after its successor won: the cancelled run is still the older one.
    for checks in (
        [title("success", 11), title("cancelled", 10)],
        [title("cancelled", 10), title("success", 11)],
    ):
        gate.pr(checks=[*GREEN, *checks])
        assert gate.run().returncode == 0

    gate.pr(checks=[*GREEN, title("success", 10), title("failure", 11)])
    done = gate.run()
    assert done.returncode == 2
    assert "PR title / title: failure" in done.stderr

    # The same job name in another workflow is a check of its own.
    other = check("title", "failure", id=5, suite=2)
    gate.pr(checks=[*GREEN, title("success", 11), other])
    done = gate.run()
    assert done.returncode == 2
    assert "Nightly / title: failure" in done.stderr

    # A rerun still queued is the newest run.
    gate.pr(checks=[*GREEN, title("success", 10), title(None, 12, status="queued")])
    done = gate.run()
    assert done.returncode == 2
    assert "PR title / title: queued" in done.stderr


def test_every_page_of_check_runs_and_comments_counts(gate):
    """`--paginate` can stop after the first page behind the cloud proxy, so the
    gate asks page by page while a page is full."""
    full = [check(f"job {i}", id=100 + i) for i in range(100)]
    gate.pr(checks=full, more_checks=[check("late", "failure", id=300)])
    done = gate.run()
    assert done.returncode == 2
    assert "CI / late: failure" in done.stderr

    gate.pr(checks=full, more_checks=[check("late", id=300)])
    assert gate.run().returncode == 0
    assert "page=2" in gate.asked.read_text("utf-8")

    # Codex's state on the second page of comments.
    chatter = {
        "user": {"login": "someone"},
        "author_association": "NONE",
        "updated_at": "2026-10-21T07:00:00Z",
        "body": "note",
    }
    gate.comments(*[chatter] * 100, page_two=[gate.codex(gate.head)])
    assert gate.run().returncode == 0
    gate.comments(*[chatter] * 99, gate.codex(gate.head, open_findings=True))
    assert gate.run().returncode == 2


def test_a_listing_past_ten_full_pages_blocks(gate):
    """Codex on #1277: a newer review on page eleven must not go unread, so ten
    full pages block instead of passing on what they hold."""
    chatter = {
        "user": {"login": "someone"},
        "author_association": "NONE",
        "updated_at": "2026-10-21T07:00:00Z",
        "body": "note",
    }
    gate.comments(gate.codex(gate.head), *[chatter] * 99)
    page = json.dumps([chatter] * 100)
    for n in range(2, 11):
        (gate.asked.parent / f"comments.{n}.json").write_text(page, encoding="utf-8")
    done = gate.run()
    assert done.returncode == 2
    assert "comments could not be read: more than 1000 items" in done.stderr


def test_a_failed_status_on_the_second_page_blocks(gate):
    """Codex on #1277: the combined status lists 30 contexts to a page by default,
    so the gate reads its statuses page by page as well."""
    ok = [{"context": f"ci/{i}", "state": "success"} for i in range(100)]
    gate.pr(statuses=ok)
    page_two = {"statuses": [{"context": "ci/late", "state": "failure"}]}
    (gate.asked.parent / "status.2.json").write_text(json.dumps(page_two), "utf-8")
    done = gate.run()
    assert done.returncode == 2
    assert "ci/late: failure" in done.stderr


def test_a_failed_read_blocks(gate):
    (gate.asked.parent / "status.json").unlink()
    done = gate.run()
    assert done.returncode == 2
    assert "the commit statuses could not be read" in done.stderr


def test_a_branch_behind_main_blocks(gate):
    gate.land_on_main("later")
    done = gate.run()
    assert done.returncode == 2
    assert "behind main" in done.stderr


def test_a_stacked_pr_whose_predecessor_merged_passes(gate):
    """Maxi, 28.10.2026: the head lacks only main's merge commit of the PR it
    was stacked on; merging main changes no file, so no new round is needed."""
    head = gate.stacked()
    gate.pr(sha=head)
    gate.comments(gate.codex(head))

    assert gate.run().returncode == 0


def test_a_stacked_pr_blocks_when_main_has_more(gate):
    head = gate.stacked()
    gate.land_file_on_main("other.txt")
    gate.pr(sha=head)
    gate.comments(gate.codex(head))

    done = gate.run()
    assert done.returncode == 2
    assert "behind main" in done.stderr


def test_the_gate_fetches_from_the_repository_gh_picked(gate, tmp_path):
    # A fork clone whose origin knows neither main's history nor the pull ref,
    # while gh's default repository is the upstream named in the PR's URL.
    fork = tmp_path / "fork.git"
    gate.git(tmp_path, "init", "-q", "--bare", str(fork))
    gate.git(gate.checkout, "remote", "set-url", "origin", str(fork))
    assert gate.run().returncode == 0


def test_the_gate_checks_the_folder_the_command_runs_in(gate, tmp_path):
    # Not a clone of the repository: the head cannot be fetched there.
    (tmp_path / "elsewhere").mkdir()
    done = gate.run(folder=tmp_path / "elsewhere")
    assert done.returncode == 2
    assert "could not be fetched" in done.stderr


def test_an_unbumped_head_blocks_except_on_the_weekly_readme_branch(gate):
    # A head with main's own status version: main's commit itself.
    gate.pr(sha=gate.base)
    gate.comments(gate.codex(gate.base))
    done = gate.run()
    assert done.returncode == 2
    assert "not bumped (1.0.0 on main, 1.0.0" in done.stderr

    weekly = "chore/readme-weekly-2026-10-25"
    gate.pr(sha=gate.generated, number=8, branch=weekly)
    gate.comments(gate.codex(gate.generated))
    assert gate.run().returncode == 0

    # The name alone does not exempt a branch that changes more than generated files.
    gate.pr(sha=gate.code, number=9, branch=weekly)
    gate.comments(gate.codex(gate.code))
    done = gate.run()
    assert done.returncode == 2
    assert "not bumped" in done.stderr


@pytest.mark.parametrize(
    ("version", "bumped"),
    [("1.0.00", False), ("1.0.0.1", False), ("1.0.10", True), ("prepended", False)],
)
def test_the_bump_compares_three_numbers(gate, version, bumped):
    number, sha = gate.versions[version]
    gate.pr(sha=sha, number=number)
    gate.comments(gate.codex(sha))
    done = gate.run()
    assert (done.returncode == 0) == bumped, done.stderr
    assert ("not bumped" in done.stderr) != bumped


def test_a_pr_into_another_base_blocks(gate):
    gate.pr(base="release")
    done = gate.run()
    assert done.returncode == 2
    assert "targets release" in done.stderr


def test_the_bottom_of_a_native_stack_merges_by_gh_stack(gate):
    """GitHub refuses `gh pr merge` for a PR in a stack (#503, 03.11.2026)."""
    assert gate.run("gh stack merge 7 --merge --yes").returncode == 0


def test_gh_stack_merge_meets_the_same_checks(gate):
    gate.comments(gate.codex(gate.head, open_findings=True))

    assert gate.run("gh stack merge 7 --merge --yes").returncode == 2


def test_a_pr_higher_up_a_stack_does_not_merge(gate):
    """`gh stack merge <pr>` takes all below it along: only the bottom PR, which
    targets main, may be named."""
    gate.pr(base="task/below")

    done = gate.run("gh stack merge 7 --merge --yes")

    assert done.returncode == 2
    assert "targets task/below" in done.stderr


@pytest.mark.parametrize(
    "command",
    [
        "gh stack merge",
        "gh stack merge --yes",
        "gh stack merge 7",
        "gh stack merge 7 --yes",
        "gh stack merge 7 --squash --yes",
        "cd /tmp && gh stack merge 7 --merge --yes",
        'git commit -m "gh stack merge 7"',
    ],
)
def test_gh_stack_merge_passes_only_in_its_one_form(gate, command):
    done = gate.run(command)

    assert done.returncode == 2
    assert not gate.asked.exists()


def test_the_review_must_be_clean_on_the_head(gate):
    gate.comments(gate.codex("0" * 40))
    done = gate.run()
    assert done.returncode == 2
    assert f'"Merge gate: {gate.head}"' in done.stderr
    assert "completed independent review" in done.stderr
    assert "Claude's own review" not in done.stderr

    gate.comments(gate.codex(gate.head, open_findings=True))
    assert gate.run().returncode == 2

    # Only Codex's newest state counts, whatever order the comments come in.
    clean, later = gate.codex(gate.head), gate.codex(gate.head, True, at="09:00")
    gate.comments(later, clean)
    assert gate.run().returncode == 2
    gate.comments({**clean, "updated_at": "2026-10-21T10:00:00Z"}, later)
    assert gate.run().returncode == 0

    # A clean review can leave the findings field null, as Codex did on PR #353.
    gate.comments(gate.codex(gate.head, open_findings=None))
    assert gate.run().returncode == 0


def test_a_merge_gate_comment_counts_only_from_the_owner_or_a_collaborator(gate):
    note = f"Merge gate: {gate.head}, completed independent review and triage."
    outsider = {
        "user": {"login": "someone"},
        "author_association": "NONE",
        "created_at": "2026-10-21T11:00:00Z",
        "body": note,
    }
    gate.comments(outsider)
    assert gate.run().returncode == 2

    owner = {**outsider, "user": {"login": "maxi"}, "author_association": "OWNER"}
    gate.comments(outsider, owner)
    assert gate.run().returncode == 0

    quoted = {**owner, "body": f"The rule says to post\n{note}"}
    gate.comments(quoted)
    assert gate.run().returncode == 2

    # Seven characters could match another commit; the marker names the full sha.
    for body in (f"Merge gate: {gate.head[:7]}", f"Merge gate: {gate.head}0"):
        gate.comments({**owner, "body": body})
        assert gate.run().returncode == 2

    # A Codex state with findings that came after the marker wins over it.
    findings = gate.codex(gate.head, True, at="12:00")
    gate.comments(owner, findings)
    assert gate.run().returncode == 2
    # A marker after those findings is the review loop limits decision and counts.
    gate.comments(findings, {**owner, "created_at": "2026-10-21T13:00:00Z"})
    assert gate.run().returncode == 0


ONE_FORM = "the gate takes only"


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("gh pr merge feature --merge --match-head-commit {sha}", ONE_FORM),
        ("gh pr merge --merge 7 --match-head-commit {sha}", ONE_FORM),
        ("gh pr merge 7 --merge", ONE_FORM),
        ("gh pr merge 7 --merge --match-head-commit abc1234", ONE_FORM),
        ("gh pr merge 7 --auto --merge --match-head-commit {sha}", ONE_FORM),
        ("gh pr merge 7 --squash --match-head-commit {sha}", ONE_FORM),
        ("gh pr merge 7 --merge --match-head-commit {sha} --rebase", ONE_FORM),
        ("if gh pr merge 7 --merge --match-head-commit {sha}; then :; fi", ONE_FORM),
        ("command gh pr merge 7 --merge --match-head-commit {sha}", ONE_FORM),
        ("gh pr \\\nmerge 7 --merge --match-head-commit {sha}", ONE_FORM),
        (
            "cd .\ngh pr merge 8 --merge\ntrue && "
            "gh pr merge 7 --merge --match-head-commit {sha}",
            ONE_FORM,
        ),
        (
            "gh pr merge https://github.com/other/repo/pull/7 "
            "--merge --match-head-commit {sha}",
            ONE_FORM,
        ),
        ("GH pr merge 7 --merge --match-head-commit {sha}", ONE_FORM),
        ("gh pr `\nmerge 7 --squash", ONE_FORM),
        ("gh -R someone/fork pr merge 7 --merge --match-head-commit {sha}", ONE_FORM),
        ("gh pr -R someone/fork merge 7 --merge --match-head-commit {sha}", ONE_FORM),
        ("gh --repo a/b pr merge 7 --merge --match-head-commit {sha}", ONE_FORM),
        ("cd ../other && gh pr merge 7 --merge --match-head-commit {sha}", ONE_FORM),
        ("gh.exe pr merge 7 --squash", ONE_FORM),
        ("gh pr merge 7 --merge --match-head-commit " + "0" * 40, "the PR's head is"),
    ],
)
def test_the_command_must_pin_the_pr_and_its_head(gate, command, reason):
    done = gate.run(command)
    assert done.returncode == 2
    assert reason in done.stderr


def test_a_stalled_gate_blocks_but_a_missing_script_does_not(gate, tmp_path):
    """onFailure "block" turns a timeout or crash into a block. A session whose
    CLAUDE_PROJECT_DIR points elsewhere (moved after start) has no script there;
    that must not block every shell command."""
    settings = json.loads((HOOK.parents[1] / "settings.json").read_text("utf-8"))
    [entry] = [
        hook
        for group in settings["hooks"]["PreToolUse"]
        for hook in group["hooks"]
        if "merge_gate.sh" in hook["command"]
    ]
    assert entry["onFailure"] == "block"
    assert BASH is not None  # checked at the top of the gate fixture
    done = subprocess.run(
        [BASH, "-c", entry["command"]],
        input='{"tool_input": {"command": "gh pr merge 7 --merge"}}',
        env={**os.environ, "CLAUDE_PROJECT_DIR": str(tmp_path / "elsewhere")},
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stderr


def test_a_dependabot_pr_needs_a_current_qualification_report(gate):
    """#1142: on a dependabot/* branch the gate runs scripts/dependency_check.sh;
    any other branch never reaches it (the checkout of the other tests has none)."""
    script = HOOK.parents[2] / "scripts" / "dependency_check.sh"
    (gate.checkout / "scripts").mkdir()
    shutil.copyfile(script, gate.checkout / "scripts" / "dependency_check.sh")
    gate.pr(branch="dependabot/pip/api/fastapi")
    done = gate.run()
    assert done.returncode == 2
    assert "has no dependency qualification report" in done.stderr

    # The fingerprint the script computes: git's blob id of the PR's diff-tree
    # outside Markdown (here work.txt; docs/01_STATUS.md is left out).
    gate.git(gate.checkout, "fetch", "-q", "origin", "refs/pull/7/head")
    tree = gate.git(
        gate.checkout,
        "diff-tree",
        "-r",
        "--no-renames",
        gate.base,
        gate.head,
        "--",
        ".",
        ":!*.md",
    )
    data = (tree + "\n").encode()
    fingerprint = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
    report = {
        "user": {"login": "Maeximilion"},
        "author_association": "OWNER",
        "created_at": "2026-10-21T09:00:00Z",
        "updated_at": "2026-10-21T09:00:00Z",
        "body": f"Dependency qualification: routine GO {fingerprint}\n\nPatch.",
    }
    gate.comments(gate.codex(gate.head), report)
    done = gate.run()
    assert done.returncode == 0, done.stderr

    gate.comments(
        gate.codex(gate.head),
        {**report, "body": "Dependency qualification: routine GO " + "0" * 40},
    )
    done = gate.run()
    assert done.returncode == 2
    assert "the report is stale" in done.stderr


def test_the_rest_merge_passes_on_a_ready_pr(gate):
    """#1274, Maxi's option A on #1276 (13.12.2026): where GraphQL is refused, a
    session merges over REST; the words may come in any order."""
    for command in (
        REST,
        "gh api --method PUT repos/{{owner}}/{{repo}}/pulls/7/merge "
        "--raw-field merge_method=merge --field sha={sha}",
        "gh api repos/{{owner}}/{{repo}}/pulls/7/merge "
        "-F sha={sha} -X PUT -F merge_method=merge",
    ):
        done = gate.run(command)
        assert done.returncode == 0, (command, done.stderr)


def test_the_rest_merge_meets_the_same_checks(gate):
    gate.comments(gate.codex(gate.head, open_findings=True))
    assert "no clean review" in gate.run(REST).stderr
    gate.comments(gate.codex(gate.head))

    gate.pr(checks=[*GREEN, check("lint", "failure", id=3)])
    assert "CI / lint: failure" in gate.run(REST).stderr

    gate.pr(base="release")
    assert "targets release" in gate.run(REST).stderr

    gate.pr()
    gate.land_on_main("later")
    assert "behind main" in gate.run(REST).stderr


def test_the_rest_merge_must_name_the_current_head(gate):
    done = gate.run(REST.replace("{sha}", "0" * 40))
    assert done.returncode == 2
    assert "the PR's head is" in done.stderr


PUT = "gh api -X PUT repos/{{owner}}/{{repo}}/pulls/7/merge"


@pytest.mark.parametrize(
    "command",
    [
        f"{PUT} -f merge_method=merge",
        f"{PUT} -f sha=abc1234 -f merge_method=merge",
        f"{PUT} -f sha={{sha}} -f merge_method=squash",
        f"{PUT} -f sha={{sha}} -f merge_method=rebase",
        f"{PUT} -f sha={{sha}}",
        f"{PUT} -f sha={{sha}} -f sha={{sha}} -f merge_method=merge",
        f"{PUT} -f sha={{sha}} -f merge_method=merge -f commit_title=x",
        f"{PUT} -f sha={{sha}} -f merge_method=merge --input body.json",
        f"{PUT} -f sha={{sha}} -f merge_method=merge -H Accept:x",
        f"{PUT} -f sha={{sha}} -f merge_method=merge --hostname example.com",
        f"{PUT} -f sha={{sha}} -f merge_method=merge -X POST",
        "gh api repos/{{owner}}/{{repo}}/pulls/7/merge -f sha={sha} -f merge_method=merge",
        "gh api -X POST repos/{{owner}}/{{repo}}/pulls/7/merge -f sha={sha} -f merge_method=merge",
        "gh api -X put repos/{{owner}}/{{repo}}/pulls/7/merge -f sha={sha} -f merge_method=merge",
        "gh api --method=PUT repos/{{owner}}/{{repo}}/pulls/7/merge -f sha={sha} -f merge_method=merge",
        "gh api -X PUT repos/someone/fork/pulls/7/merge -f sha={sha} -f merge_method=merge",
        "gh api -X PUT repos/{{owner}}/{{repo}}/pulls/feature/merge -f sha={sha} -f merge_method=merge",
        "gh api -X PUT /repos/{{owner}}/{{repo}}/pulls/7/merge -f sha={sha} -f merge_method=merge",
        "gh api -X PUT 'repos/{{owner}}/{{repo}}/pulls/7/merge' -f sha={sha} -f merge_method=merge",
        "gh api -X POST repos/{{owner}}/{{repo}}/merges -f base=main -f head=feature",
        "gh api -X POST repos/{{owner}}/{{repo}}/merge-upstream -f branch=main",
        "gh api graphql -f query='mutation {{ mergePullRequest(input: {{}}) {{ x }} }}'",
        "gh api graphql -f query='mutation {{ enablePullRequestAutoMerge(input: {{}}) }}'",
        "gh api graphql -f query='mutation {{ enqueuePullRequest(input: {{}}) }}'",
        f"cd .. && {REST}",
        f"{REST} && true",
        f"{REST}\ngh pr view 7",
        f"GH_REPO=someone/fork {REST}",
        f"GH {REST[3:]}",
        f"gh.exe {REST[3:]}",
        f'git commit -m "{PUT}"',
    ],
)
def test_every_other_gh_api_merge_is_blocked(gate, command):
    done = gate.run(command)
    assert done.returncode == 2
    assert ONE_FORM in done.stderr
    assert not gate.asked.exists()


def shim(tmp_path: Path, tool: str, args: str) -> Path:
    """A folder with a `tool` that fails when its arguments match the case pattern `args`, else runs the real one."""
    real = shutil.which(tool)
    folder = tmp_path / f"shim-{tool}"
    folder.mkdir()
    script = folder / tool
    script.write_text(
        f'#!/bin/sh\ncase "$*" in {args}) echo "stand-in failure" >&2; exit 1;; esac\nexec {real} "$@"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return folder


def test_a_jq_error_in_the_ci_summary_blocks(gate, tmp_path):
    """The CI summary read an empty result as green; a jq error left it empty."""
    done = gate.run(shims=shim(tmp_path, "jq", "*group_by*"))
    assert done.returncode == 2
    assert "the CI summary could not be computed" in done.stderr


def test_a_queued_workflow_run_without_a_check_run_blocks(gate):
    """A PR body edit re-runs pr-title on the head; until its check run exists the
    old green "title" must not count."""
    old = check("title", id=10, suite=3)
    gate.pr(checks=[*GREEN, old], flow_runs=[(30, 4, "PR title", "queued")])
    done = gate.run()
    assert done.returncode == 2
    assert "PR title (workflow run): queued" in done.stderr

    # An older run of the workflow that is still queued is history.
    gate.pr(checks=[*GREEN, old], flow_runs=[(1, 5, "PR title", "queued")])
    assert gate.run().returncode == 0


def test_a_file_moved_onto_readme_is_no_weekly_exemption(gate):
    weekly = "chore/readme-weekly-2026-10-25"
    sha = gate.renamed()
    gate.pr(sha=sha, number=14, branch=weekly)
    gate.comments(gate.codex(sha))
    done = gate.run()
    assert done.returncode == 2
    assert "not bumped" in done.stderr


def test_a_failing_diff_blocks_the_weekly_branch(gate, tmp_path):
    gate.pr(sha=gate.generated, number=8, branch="chore/readme-weekly-2026-10-25")
    gate.comments(gate.codex(gate.generated))
    done = gate.run(shims=shim(tmp_path, "git", "diff*"))
    assert done.returncode == 2
    assert "could not be listed" in done.stderr
