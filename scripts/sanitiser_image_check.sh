#!/bin/sh
# Check the image of the menu upload sanitiser (#572, docs/23 §9): sealed as
# deploy/docker-compose.operator.yml seals it (no network, a read-only root,
# its own user, no capability, no new privileges), it turns one JPEG and one
# PDF into one PNG page each. A child that cannot lock itself out of the file
# system with Landlock refuses every file, so a pass also shows that Landlock
# works under Docker's default seccomp profile on this kernel. Before that a
# harmless child sends the service (PID 1 here as there) every signal there is:
# the service goes on. The child can start no process and leave no System V
# memory behind, and once confined it can send no signal either where the kernel
# has Landlock ABI 6 (#1322 V1).
#
#   sh scripts/sanitiser_image_check.sh <image>
#
# One container, removed at the end; the intake folder is a tmpfs in it.
# Exit 0 when both files come out as pages, 1 when not, 2 on wrong use.
set -eu

image=${1:-}
if [ -z "$image" ]; then
    echo "usage: sh scripts/sanitiser_image_check.sh <image>" >&2
    exit 2
fi

driver='
import io, json, pathlib, subprocess, sys, uuid
sys.path.insert(0, "/app")
import sanitiser
from PIL import Image

signals_its_parent = """
import ctypes, os, signal, sys
sys.path.insert(0, "/app")
import sanitiser
libc = ctypes.CDLL(None)
create = 0o1600  # IPC_CREAT, read and write for the user; the key 0 is private
if (libc.shmget(0, 4096, create), libc.msgget(0, create), libc.semget(0, 1, create)) != (-1, -1, -1):
    sys.exit("the child made a System V object")
for number in signal.valid_signals():
    os.kill(1, number)
try:
    os.fork()
    sys.exit("the child started a process")
except BlockingIOError:
    pass
abi = sanitiser.confine()
try:
    os.kill(1, signal.SIGCONT)
    confined = "may still signal"
except PermissionError:
    confined = "may not signal"
print(f"sent every signal, then under Landlock ABI {abi} {confined}")
sys.exit(abi >= 6 and confined != "may not signal")
"""
root = pathlib.Path("/intakes")
intake = root / str(uuid.uuid4())
(intake / "in").mkdir(parents=True)
photo = io.BytesIO()
Image.new("RGB", (40, 20), "red").save(photo, "JPEG")
pdf = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)
for data in (photo.getvalue(), pdf):
    (intake / "in" / str(uuid.uuid4())).write_bytes(data)
process_once = sanitiser.process_once


def one_round():
    """What the service runs in its loop, here one time after the signals."""
    sent = subprocess.run(
        [sys.executable, "-I", "-c", signals_its_parent],
        preexec_fn=sanitiser._limits, capture_output=True, text=True,
    )
    print(f"sanitiser_image_check: the child {sent.stdout.strip()} {sent.stderr[-500:]}")
    if sent.returncode != 0:
        sys.exit("sanitiser_image_check: the child was not held as expected")
    handled = process_once(root)
    results = [json.loads(p.read_text()) for p in (intake / "out").glob("*.json")]
    pages = sorted(p.name.rsplit("-", 1)[1] for p in (intake / "out").glob("*.png"))
    print(f"sanitiser_image_check: handled {handled}, results {results}, pages {pages}")
    sys.exit(0 if results == [{"pages": 1}] * 2 and pages == ["1.png"] * 2 else 1)


sanitiser.process_once = one_round
sanitiser.main([])
'

if docker run --rm --network none --read-only --user 10001:10001 \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --memory 1280m --pids-limit 16 --init=false \
    --sysctl kernel.shmmni=0 --sysctl kernel.msgmni=0 \
    --sysctl "kernel.sem=0 0 0 0" \
    --tmpfs /intakes:rw,mode=1777,size=64m \
    "$image" python -I -c "$driver"; then
    echo "sanitiser_image_check: passed"
else
    echo "sanitiser_image_check: FAILED" >&2
    exit 1
fi
