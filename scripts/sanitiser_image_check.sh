#!/bin/sh
# Check the image of the menu upload sanitiser (#572, docs/23 §9): sealed as
# deploy/docker-compose.operator.yml seals it (no network, a read-only root,
# its own user, no capability, no new privileges), it turns one JPEG and one
# PDF into one PNG page each. A child that cannot lock itself out of the file
# system with Landlock refuses every file, so a pass also shows that Landlock
# works under Docker's default seccomp profile on this kernel.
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
import io, json, pathlib, sys, uuid
sys.path.insert(0, "/app")
import sanitiser
from PIL import Image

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
handled = sanitiser.process_once(root)
results = [json.loads(p.read_text()) for p in (intake / "out").glob("*.json")]
pages = sorted(p.name.rsplit("-", 1)[1] for p in (intake / "out").glob("*.png"))
print(f"sanitiser_image_check: handled {handled}, results {results}, pages {pages}")
sys.exit(0 if results == [{"pages": 1}] * 2 and pages == ["1.png"] * 2 else 1)
'

if docker run --rm --network none --read-only --user 10001:10001 \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --memory 1280m --pids-limit 16 \
    --tmpfs /intakes:rw,mode=1777,size=64m \
    "$image" python -I -c "$driver"; then
    echo "sanitiser_image_check: passed"
else
    echo "sanitiser_image_check: FAILED" >&2
    exit 1
fi
