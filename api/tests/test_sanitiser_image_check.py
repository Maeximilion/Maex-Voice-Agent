"""scripts/sanitiser_image_check.sh: the check of the menu upload sanitiser's
image (#572). The real run needs Docker and the image (CI's docker-smoke job);
here a fake `docker` on PATH stands in, so what the script decides is tested:
the container is sealed as Compose seals the service, the driver it runs is
valid Python, and a failed run fails the check.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "sanitiser_image_check.sh"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")

# Keeps every argument on a line of its own; the run fails with FAIL set.
FAKE_DOCKER = """#!/bin/sh
for argument in "$@"; do printf '%s\\n----\\n' "$argument"; done > "$FAKE_STATE/args"
[ -z "${FAIL:-}" ]
"""


def _run(tmp_path, *args, fail=False):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_STATE": str(tmp_path),
        **({"FAIL": "1"} if fail else {}),
    }
    return subprocess.run(
        ["sh", str(SCRIPT), *args], env=env, capture_output=True, text=True
    )


def _args(tmp_path) -> list[str]:
    return (tmp_path / "args").read_text().split("\n----\n")[:-1]


def test_the_container_is_sealed_as_compose_seals_the_service(tmp_path):
    done = _run(tmp_path, "maex-sanitiser:ci")

    assert done.returncode == 0, done.stderr
    assert "passed" in done.stdout
    args = _args(tmp_path)
    assert args[:2] == ["run", "--rm"]
    for flag in (
        ["--network", "none"],
        ["--read-only"],
        ["--cap-drop", "ALL"],
        ["--security-opt", "no-new-privileges:true"],
        ["--pids-limit", "16"],
    ):
        index = args.index(flag[0])
        assert args[index : index + len(flag)] == flag
    compose = yaml.safe_load(
        (ROOT / "deploy" / "docker-compose.operator.yml").read_text()
    )["services"]["sanitiser"]
    assert args[args.index("--user") + 1] == compose["user"]
    assert args[args.index("--memory") + 1] == compose["mem_limit"]
    # The service stays PID 1, which no signal from inside the container ends
    # (#1322 V1); said outright, as the Docker daemon may default to an init.
    assert compose["init"] is False and "command" not in compose
    assert "--init=false" in args
    given = {args[n + 1] for n, flag in enumerate(args) if flag == "--sysctl"}
    assert given == {f"{name}={value}" for name, value in compose["sysctls"].items()}
    assert set(compose["sysctls"]) == {"kernel.shmmni", "kernel.msgmni", "kernel.sem"}
    assert "-v" not in args and "--volume" not in args
    image = args.index("maex-sanitiser:ci")
    assert args[image + 1 : image + 3] == ["python", "-I"]
    compile(args[image + 4], "driver", "exec")


def test_a_failed_run_fails_the_check(tmp_path):
    done = _run(tmp_path, "maex-sanitiser:ci", fail=True)

    assert done.returncode == 1
    assert "FAILED" in done.stderr


def test_without_an_image_it_says_how_to_use_it(tmp_path):
    done = _run(tmp_path)

    assert done.returncode == 2
    assert "usage" in done.stderr
    assert not (tmp_path / "args").exists()
