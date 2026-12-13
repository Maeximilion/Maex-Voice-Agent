"""A run step that pipes sets `shell: bash`: GitHub's default `bash -e {0}` has
no pipefail, so a failed command before a pipe gives a green step. Only an
explicit `shell: bash` runs `bash -eo pipefail {0}` (project-maintenance.yml,
outside-prs.yml in the repo audit of 13.12.2026)."""

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

# Steps whose pipes are safe without pipefail, each with its reason.
EXEMPT = {
    # An empty file list builds everything, so a failed diff never skips a job.
    ("ci.yml", "changes", "diff"),
    # `echo | grep -q` in a condition: pipefail would turn echo's SIGPIPE into a no-match.
    ("ci.yml", "checks", "Status-Sync prüfen"),
    # The pipe sits in a command substitution with `|| true`; pipefail changes nothing.
    ("ci.yml", "checks", "No tracked env file"),
}


def _steps():
    """Yield (key, step, shell) for every step of every workflow."""
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        default = (workflow.get("defaults") or {}).get("run", {}).get("shell")
        for job_name, job in workflow["jobs"].items():
            job_default = (job.get("defaults") or {}).get("run", {}).get("shell")
            for step in job.get("steps", []):
                key = (path.name, job_name, step.get("name") or step.get("id"))
                yield key, step, step.get("shell") or job_default or default


def test_every_piping_run_step_sets_bash():
    unsafe = []
    for key, step, shell in _steps():
        code = "\n".join(
            line
            for line in step.get("run", "").splitlines()
            if not line.lstrip().startswith("#")
        )
        piped = re.search(r"(?<!\|)\|(?!\|)", code)
        if piped and shell != "bash" and key not in EXEMPT:
            unsafe.append(key)
    assert not unsafe, f"pipe without shell: bash (no pipefail): {unsafe}"


def test_every_exemption_still_exists():
    # A renamed step leaves a stale entry that a new step of the old name would slip through.
    assert not EXEMPT - {key for key, _, _ in _steps()}
