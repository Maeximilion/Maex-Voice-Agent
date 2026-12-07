"""The sanitiser of menu uploads (#572, docs/23 §9, decision 1 of 22.11.2026).

    python sanitiser.py            # the service: watches INTAKE_ROOT for ever
    python sanitiser.py one SRC OUT FILE_ID PAGES_LEFT   # one file, in a child

One long-lived service of the operator stack, sealed by Compose (no network, a
read-only root, a non-root user, no capability, limits of memory, CPU and pids).
It never parses an upload itself: each file goes to a fresh child process with
its own limits of memory, CPU time and written bytes, so a crash or an exploit of
a parser ends with that child. Only the child imports Pillow and pypdfium2.

The folder protocol with the dashboard (`api/dashboard/intakes.py`), one folder
per intake under INTAKE_ROOT, every name a random id the dashboard chose:

    <intake>/in/<file>           the original as uploaded, written by the dashboard
                                 (as <file>.part first, renamed when complete)
    <intake>/out/<file>-<n>.png  page n (from 1) of that file, re-encoded here
    <intake>/out/<file>.json     written last: {"pages": n} or {"refused": why}

Images are decoded and saved again as PNG: EXIF, ICC, text chunks and every
other piece of metadata stay behind, the pixel count is capped against
decompression bombs. A PDF is rasterised page by page; its forms are never
initialised, so no script of it runs, and attachments, links and forms are not
part of the rendered pixels. Nothing but these copies leaves the child.
"""

import json
import math
import os
import resource
import subprocess
import sys
import time
import uuid
import warnings
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("INTAKE_ROOT", "/intakes"))
POLL_SECONDS = 2.0
# The intake's page cap (docs/23 §9); the dashboard caps files and bytes.
PAGES_PER_INTAKE = 60
# Per image or rendered page: an A4 page at 200 dpi is about 3.9 million pixels,
# a 48 megapixel phone photo fits as well.
MAX_PIXELS = 50_000_000
# What a page keeps: enough to read small print, small enough to show and send on.
LONG_SIDE = 4096
PDF_DPI = 200
# Limits of one child. The address space covers a 50 MP RGBA decode twice over.
# 60 A4 pages of scan-like noise took 20 s of CPU on the workbench (07.12.2026);
# 180 s leaves room for a slower server core, a hang still ends.
CHILD_SECONDS = 180
CHILD_MEMORY = 1024 * 1024 * 1024
CHILD_WRITTEN = 256 * 1024 * 1024

KINDS = {
    b"\xff\xd8\xff": "jpeg",
    b"\x89PNG\r\n\x1a\n": "png",
    b"%PDF-": "pdf",
}
UNREADABLE = "the file could not be read safely"


def kind(head: bytes) -> str | None:
    """The type by the first bytes, never by name or declared type."""
    for magic, name in KINDS.items():
        if head.startswith(magic):
            return name
    return None


# --- the child: one file, imported libraries, limits set by the parent --------


class Refused(Exception):
    pass


def _save(image: Any, out: Path, file_id: str, number: int) -> None:
    target = out / f"{file_id}-{number}.png"
    part = out / f"{file_id}-{number}.png.part"
    image.save(part, format="PNG")
    part.replace(target)


def _image(src: Path, fmt: str, out: Path, file_id: str) -> int:
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    # Between one and two times the cap Pillow only warns; here that is a refusal.
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    try:
        with Image.open(src, formats=[fmt.upper()]) as opened:
            opened.load()
            image = ImageOps.exif_transpose(opened)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as bomb:
        raise Refused(f"the image has more than {MAX_PIXELS:,} pixels") from bomb
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        backdrop = Image.new("RGBA", image.size, "white")
        image = Image.alpha_composite(backdrop, image.convert("RGBA"))
    image = image.convert("RGB")
    image.thumbnail((LONG_SIDE, LONG_SIDE))
    # A new image from the pixels alone: nothing of the source's info travels.
    clean = Image.frombytes("RGB", image.size, image.tobytes())
    _save(clean, out, file_id, 1)
    return 1


def _pdf(src: Path, out: Path, file_id: str, pages_left: int) -> int:
    import pypdfium2 as pdfium
    from PIL import Image

    try:
        document = pdfium.PdfDocument(str(src))
    except pdfium.PdfiumError as problem:
        raise Refused("the PDF cannot be opened (damaged or password)") from problem
    try:
        count = len(document)
        if count == 0:
            raise Refused("the PDF has no page")
        if count > pages_left:
            raise Refused(
                f"the PDF has {count} pages, this intake has {pages_left} of "
                f"{PAGES_PER_INTAKE} left"
            )
        for index in range(count):
            page = document[index]
            width, height = page.get_size()
            scale = PDF_DPI / 72
            if width * height * scale * scale > MAX_PIXELS:
                scale = math.sqrt(MAX_PIXELS / (width * height))
            # Forms were never initialised: may_draw_forms only states it.
            rendered = page.render(scale=scale, may_draw_forms=False).to_pil()
            image = rendered.convert("RGB")
            image.thumbnail((LONG_SIDE, LONG_SIDE))
            clean = Image.frombytes("RGB", image.size, image.tobytes())
            _save(clean, out, file_id, index + 1)
            page.close()
        return count
    finally:
        document.close()


def one(src: Path, out: Path, file_id: str, pages_left: int) -> dict[str, object]:
    """Sanitise one file into `out`; what the parent writes as its result."""
    with src.open("rb") as handle:
        found = kind(handle.read(8))
    try:
        if found is None:
            raise Refused("not a JPEG, PNG or PDF")
        if found == "pdf":
            return {"pages": _pdf(src, out, file_id, pages_left)}
        if pages_left < 1:
            raise Refused(f"this intake has its {PAGES_PER_INTAKE} pages already")
        return {"pages": _image(src, found, out, file_id)}
    except Refused as refused:
        return {"refused": str(refused)}


# --- the parent: the service, no parser imported ------------------------------


def _limits() -> None:
    """Run in the child between fork and exec."""
    resource.setrlimit(resource.RLIMIT_AS, (CHILD_MEMORY, CHILD_MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (CHILD_SECONDS, CHILD_SECONDS))
    resource.setrlimit(resource.RLIMIT_FSIZE, (CHILD_WRITTEN, CHILD_WRITTEN))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _is_id(name: str) -> bool:
    try:
        return str(uuid.UUID(name)) == name
    except ValueError:
        return False


def _pages_used(out: Path, but: str) -> int:
    used = 0
    for result in out.glob("*.json"):
        if result.stem == but:
            continue
        try:
            pages = json.loads(result.read_text()).get("pages", 0)
        except (OSError, ValueError, AttributeError):
            continue
        used += pages if isinstance(pages, int) else 0
    return used


def _drop_pages(out: Path, file_id: str) -> None:
    for left in out.glob(f"{file_id}-*"):
        left.unlink(missing_ok=True)


def handle(src: Path, timeout: float = CHILD_SECONDS + 15) -> dict[str, object]:
    """Sanitise one waiting file in a child and write its result file."""
    file_id = src.name
    out = src.parent.parent / "out"
    out.mkdir(exist_ok=True)
    _drop_pages(out, file_id)
    pages_left = PAGES_PER_INTAKE - _pages_used(out, file_id)
    try:
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                __file__,
                "one",
                str(src),
                str(out),
                file_id,
                str(pages_left),
            ],
            capture_output=True,
            timeout=timeout,
            preexec_fn=_limits,
            env={"PATH": "/usr/bin:/bin"},
            check=False,
        )
        result = json.loads(done.stdout) if done.returncode == 0 else None
    except (subprocess.TimeoutExpired, ValueError):
        result = None
    if not isinstance(result, dict) or not (
        isinstance(result.get("pages"), int) or isinstance(result.get("refused"), str)
    ):
        result = {"refused": UNREADABLE}
    if "refused" in result:
        _drop_pages(out, file_id)
    written = out / f"{file_id}.json.part"
    written.write_text(json.dumps(result))
    written.replace(out / f"{file_id}.json")
    return result


def waiting(root: Path) -> list[Path]:
    """Complete originals without a result, oldest intake first."""
    found = []
    for src in sorted(root.glob("*/in/*")):
        if not (_is_id(src.parent.parent.name) and _is_id(src.name)):
            continue  # a .part still being written, or nothing of the dashboard's
        if not (src.parent.parent / "out" / f"{src.name}.json").exists():
            found.append(src)
    return found


def process_once(root: Path = ROOT) -> int:
    handled = 0
    for src in waiting(root):
        try:
            handle(src)
            handled += 1
        except FileNotFoundError:
            continue  # the intake was deleted while it waited
    return handled


def main(argv: list[str]) -> int:
    if argv[:1] == ["one"]:
        src, out, file_id, pages_left = argv[1:5]
        print(json.dumps(one(Path(src), Path(out), file_id, int(pages_left))))
        return 0
    while True:
        try:
            process_once()
        except OSError as problem:
            print(f"sanitiser round failed: {problem}", file=sys.stderr, flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
