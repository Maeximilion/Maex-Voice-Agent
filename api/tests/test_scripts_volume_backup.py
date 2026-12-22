"""`scripts/volume_backup.sh` against real scratch Docker volumes (#1141).

The copy of n8n's volume holds the stored credentials and their key, so it must be
encrypted, read back before it counts, and a restore must leave the volume alone
whenever it cannot finish. Needs bash, gpg and a Docker daemon: skipped locally
where one is missing, failed in CI.
"""

import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "volume_backup.sh"
# The script's own image, so a scratch volume is set up by what it runs.
(IMAGE,) = re.findall(r"^IMAGE=(\S+)$", SCRIPT.read_text(), re.M)


def test_the_helper_container_is_pinned_offline_and_without_spare_capabilities():
    """#1158 E2: the container sees n8n's credential volume. Its image comes by
    digest, it has no network, keeps only the capabilities tar needs and never
    DAC_READ_SEARCH (#1158 E5); every `docker run` of the script goes through it."""
    text = SCRIPT.read_text()
    assert re.fullmatch(r"alpine:3\.\d+@sha256:[0-9a-f]{64}", IMAGE)
    (run,) = re.findall(r"^RUN=\((.*)\)$", text, re.M)
    assert run.split() == [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
    ]
    assert "docker run" not in text.replace(f"RUN=({run})", "")
    assert text.count('"${RUN[@]}"') == 2
    added = set(re.findall(r"--cap-add (\w+)", text))
    assert added == {"CHOWN", "DAC_OVERRIDE", "FOWNER"}


def test_the_helper_image_is_the_base_of_the_asterisk_image():
    """#1322 E1: Dependabot moves the Dockerfile only, so the script's digest
    would stay behind without anybody noticing."""
    dockerfile = REPO_ROOT / "deploy" / "asterisk" / "image" / "Dockerfile"
    bases = re.findall(r"^FROM (alpine:\S+)", dockerfile.read_text("utf-8"), re.M)
    assert bases, "deploy/asterisk/image/Dockerfile has no `FROM alpine:` line"
    assert set(bases) == {IMAGE}, (
        "the Alpine pins differ: set IMAGE in scripts/volume_backup.sh and every "
        "`FROM alpine:` line of deploy/asterisk/image/Dockerfile to the same tag and "
        f"digest, the newer one (Dockerfile: {bases}, script: {IMAGE})"
    )


@pytest.fixture(scope="module")
def _tools():
    missing = [t for t in ("bash", "gpg", "docker") if shutil.which(t) is None]
    if (
        not missing
        and subprocess.run(["docker", "info"], capture_output=True).returncode
    ):
        missing = ["a running Docker daemon"]
    if missing:
        message = f"volume backup tests need {', '.join(missing)}"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)


def _in_volume(volume: str, script: str) -> str:
    done = subprocess.run(
        ["docker", "run", "--rm", "-v", f"{volume}:/d", IMAGE, "sh", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


@pytest.fixture
def volume(_tools):
    name = f"maex-test-volume-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["docker", "volume", "create", name], capture_output=True, check=True
    )
    _in_volume(
        name,
        "echo key > /d/config && chmod 600 /d/config && mkdir /d/storage"
        " && echo data > /d/storage/f && chown -R 1000:1000 /d",
    )
    yield name
    subprocess.run(["docker", "rm", "-f", f"{name}-user"], capture_output=True)
    subprocess.run(["docker", "volume", "rm", "-f", name], capture_output=True)


def _passphrase(tmp_path: Path, text: str) -> Path:
    path = tmp_path / f"pass-{uuid.uuid4().hex[:6]}"
    path.write_text(text + "\n")
    path.chmod(0o600)
    return path


@pytest.fixture
def env(_tools, tmp_path):
    return {
        **os.environ,
        "BACKUP_DIR": str(tmp_path / "out"),
        "BACKUP_PASSPHRASE_FILE": str(
            _passphrase(tmp_path, "correct horse battery staple")
        ),
        "BACKUP_ENV_FILE": os.devnull,
    }


def _run(env, *args, cwd=None):
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        cwd=cwd,
    )


def _listing(volume: str) -> str:
    return _in_volume(
        volume,
        "cd /d && find . | sort | while read p; do stat -c '%n %u:%g %a' \"$p\"; done"
        " && cat /d/config /d/storage/f",
    )


def _save(env, volume) -> Path:
    done = _run(env, "save", "n8n", "--volume", volume)
    assert done.returncode == 0, done.stderr
    (copy,) = Path(env["BACKUP_DIR"]).glob(f"volume_{volume}_*.tar.gz.gpg")
    return copy


def test_a_copy_is_encrypted_and_brings_the_volume_back_as_it_was(env, volume):
    before = _listing(volume)
    copy = _save(env, volume)
    assert copy.read_bytes()[:2] != b"\x1f\x8b", (
        "a gzip header: the copy is not encrypted"
    )
    assert b"key" not in copy.read_bytes()
    assert oct(copy.stat().st_mode & 0o777) == "0o600"
    _in_volume(volume, "echo changed > /d/config && rm -r /d/storage && touch /d/new")

    done = _run(env, "restore", str(copy), "n8n", "--volume", volume)

    assert done.returncode == 0, done.stderr
    assert _listing(volume) == before


def test_a_copy_restored_into_a_new_volume_keeps_the_owner_of_its_root(env, volume):
    copy = _save(env, volume)
    fresh = f"{volume}-fresh"
    subprocess.run(
        ["docker", "volume", "create", fresh], capture_output=True, check=True
    )
    try:
        done = _run(env, "restore", str(copy), "n8n", "--volume", fresh)

        assert done.returncode == 0, done.stderr
        assert _listing(fresh) == _listing(volume)
    finally:
        subprocess.run(["docker", "volume", "rm", "-f", fresh], capture_output=True)


def test_a_restore_with_the_wrong_passphrase_leaves_the_volume_alone(
    env, volume, tmp_path
):
    copy = _save(env, volume)
    _in_volume(volume, "echo changed > /d/config")
    after_change = _listing(volume)

    done = _run(
        {**env, "BACKUP_PASSPHRASE_FILE": str(_passphrase(tmp_path, "wrong"))},
        "restore",
        str(copy),
        "n8n",
        "--volume",
        volume,
    )

    assert done.returncode == 1
    assert "cannot be read with this passphrase" in done.stderr
    assert _listing(volume) == after_change


def test_a_restore_refuses_while_a_container_uses_the_volume(env, volume):
    copy = _save(env, volume)
    subprocess.run(
        [
            "docker",
            "create",
            "--name",
            f"{volume}-user",
            "-v",
            f"{volume}:/d",
            IMAGE,
            "true",
        ],
        capture_output=True,
        check=True,
    )
    _in_volume(volume, "echo changed > /d/config")
    after_change = _listing(volume)

    done = _run(env, "restore", str(copy), "n8n", "--volume", volume)

    assert done.returncode == 1
    assert "still uses volume" in done.stderr
    assert _listing(volume) == after_change


def test_a_volume_that_does_not_exist_keeps_no_copy_and_is_not_created(env):
    name = f"maex-test-missing-{uuid.uuid4().hex[:8]}"

    done = _run(env, "save", "n8n", "--volume", name)

    assert done.returncode == 1
    assert not Path(env["BACKUP_DIR"]).exists() or not any(
        Path(env["BACKUP_DIR"]).iterdir()
    )
    assert (
        subprocess.run(
            ["docker", "volume", "inspect", name], capture_output=True
        ).returncode
        != 0
    )


def test_a_copy_is_only_written_with_a_passphrase(env, volume):
    done = _run(
        {**env, "BACKUP_PASSPHRASE_FILE": ""}, "save", "n8n", "--volume", volume
    )

    assert done.returncode == 2
    assert "BACKUP_PASSPHRASE_FILE is not set" in done.stderr


def test_the_volume_is_found_by_service_without_a_container(env, volume, tmp_path):
    """Before a restore the service's container is removed; the name comes from the
    project's configuration."""
    project = tmp_path / "stack"
    project.mkdir()
    (project / "docker-compose.yml").write_text(
        f"services:\n  n8n:\n    image: {IMAGE}\n    volumes: [data:/d]\n"
        f"volumes:\n  data:\n    name: {volume}\n"
    )

    done = _run(env, "save", "n8n", cwd=project)

    assert done.returncode == 0, done.stderr
    assert f"saved {volume} " in done.stdout


def test_outside_a_compose_project_the_lookup_stops_the_run(env, tmp_path):
    done = _run(env, "save", "n8n", cwd=tmp_path)

    assert done.returncode == 2
    assert "finds no project here" in done.stderr
    assert "does not exist" not in done.stderr
