"""The sanitiser of menu uploads (#572, docs/23 §9, decision 1 of 22.11.2026).

    python sanitiser.py               # the service: watches INTAKE_ROOT for ever
    python sanitiser.py one PAGES_LEFT  # one file on stdin, in a child

One long-lived service of the operator stack, sealed by Compose (no network, a
read-only root, a non-root user, no capability, limits of memory, CPU and pids).
It never parses an upload itself: each file goes to a fresh child process with
its own limits of memory and CPU time, so a crash or an exploit of a parser ends
with that child. Only the child imports Pillow and pypdfium2, and before it
reads a byte of the file it locks itself out of every file system with Landlock:
it gets the file on stdin, hands the pages back on stdout, and cannot open,
write or list any path, so a parser taken over reaches no other intake. The
parent writes every file on the volume.

The folder protocol with the dashboard (`api/dashboard/intakes.py`), one folder
per intake under INTAKE_ROOT, every name a random id the dashboard chose:

    <intake>/in/<file>           the original as uploaded, written by the dashboard
                                 (as <file>.part first, renamed when complete)
    <intake>/out/<file>-<n>.png  page n (from 1) of that file, re-encoded here
    <intake>/out/<file>.json     written last: {"pages": n} or {"refused": why}
    <intake>/out/<file>.tries    a byte per try, gone once the service outlived one

What the child writes on stdout, each frame a 4-byte big-endian length and its
bytes: first the result as JSON, {"pages": n} or {"refused": why}, then for
pages the n PNG pages in order.

Images are decoded and saved again as PNG: EXIF, ICC, text chunks and every
other piece of metadata stay behind, the pixel count is capped against
decompression bombs. A PDF is rasterised page by page; its forms are never
initialised, so no script of it runs, and attachments, links and forms are not
part of the rendered pixels. Nothing but these copies leaves the child.
"""

import ctypes
import io
import json
import math
import os
import resource
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid
import warnings
from pathlib import Path
from typing import IO, Any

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
# Limits of one child. Its address space holds Python with both libraries, a
# decode of MAX_PIXELS (200 MB as RGBA) and the copies a conversion makes.
# 60 A4 pages of scan-like noise took 20 s of CPU on the workbench (07.12.2026);
# 180 s leaves room for a slower server core, a hang still ends.
CHILD_SECONDS = 180
CHILD_MEMORY = 1024 * 1024 * 1024
# What the parent takes from one child: a page of 4096 by 4096 pixels of noise
# is about 50 MB as PNG; all pages of one file together stay under 256 MiB.
PAGE_BYTES = 64 * 1024 * 1024
CHILD_OUTPUT = 256 * 1024 * 1024
RESULT_BYTES = 4096
# A file in which the service itself ended this often is refused: it must not hold
# up the queue for ever. More than one, as a `docker stop` or a reboot in the
# middle of a file counts too.
TRIES = 3

KINDS = {
    b"\xff\xd8\xff": "jpeg",
    b"\x89PNG\r\n\x1a\n": "png",
    b"%PDF-": "pdf",
}
UNREADABLE = "the file could not be read safely"
NOT_CONFINED = (
    "the sanitiser cannot lock its parser out of the file system (no Landlock "
    "in this kernel), so it did not open the file"
)
PNG = b"\x89PNG\r\n\x1a\n"


def kind(head: bytes) -> str | None:
    """The type by the first bytes, never by name or declared type."""
    for magic, name in KINDS.items():
        if head.startswith(magic):
            return name
    return None


# --- the child: one file, imported libraries, limits set by the parent --------


class Refused(Exception):
    pass


# Landlock (linux/landlock.h): the same numbers on x86_64 and arm64.
_CREATE_RULESET, _RESTRICT_SELF = 444, 446
_CREATE_RULESET_VERSION = 1
_PR_SET_NO_NEW_PRIVS = 38
_SCOPE_SIGNAL = 1 << 1


def confine() -> int:
    """Take every file system right this kernel's Landlock knows from this
    process for good, with no rule that gives one back: no path can be opened,
    written, listed, made or removed any more; open descriptors stay usable.
    From ABI 6 (Linux 6.12) it can signal no process outside itself either.
    Returns the Landlock ABI; OSError where there is none."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    abi = libc.syscall(_CREATE_RULESET, None, 0, _CREATE_RULESET_VERSION)
    if abi < 1:
        raise OSError(ctypes.get_errno(), "Landlock is not available")
    # ABI 1: execute to make-symlink (13 rights); 2: refer; 3: truncate;
    # 5: ioctl on devices.
    rights = (1 << 13) - 1
    for version, right in ((2, 1 << 13), (3, 1 << 14), (5, 1 << 15)):
        if abi >= version:
            rights |= right
    # File system rights, network rights (none handled), scopes; an older kernel
    # knows only the first field.
    attributes = (ctypes.c_uint64 * 3)(rights, 0, _SCOPE_SIGNAL)
    size = ctypes.sizeof(attributes) if abi >= 6 else 8
    ruleset = libc.syscall(_CREATE_RULESET, attributes, size, 0)
    if ruleset < 0:
        raise OSError(ctypes.get_errno(), "Landlock refused the ruleset")
    try:
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "no_new_privs refused")
        if libc.syscall(_RESTRICT_SELF, ruleset, 0) != 0:
            raise OSError(ctypes.get_errno(), "Landlock refused to restrict")
    finally:
        os.close(ruleset)
    return int(abi)


def _png(image: Any) -> bytes:
    from PIL import Image

    # A new image from the pixels alone: nothing of the source's info travels.
    clean = Image.frombytes("RGB", image.size, image.tobytes())
    buffer = io.BytesIO()
    clean.save(buffer, format="PNG")
    return buffer.getvalue()


def _image(data: bytes, fmt: str) -> bytes:
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    # Between one and two times the cap Pillow only warns; here that is a refusal.
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    try:
        with Image.open(io.BytesIO(data), formats=[fmt.upper()]) as opened:
            opened.load()
            image = ImageOps.exif_transpose(opened)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as bomb:
        raise Refused(f"the image has more than {MAX_PIXELS:,} pixels") from bomb
    if image.mode.startswith("I"):
        # 16-bit grey: converted as it is, every value above 255 turns white.
        image = image.point(lambda value: value / 256).convert("L")
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        # Shrunk first, so only one full-size RGBA copy is ever made.
        image = image.convert("RGBA")
        image.thumbnail((LONG_SIDE, LONG_SIDE))
        backdrop = Image.new("RGBA", image.size, "white")
        image = Image.alpha_composite(backdrop, image)
    image = image.convert("RGB")
    image.thumbnail((LONG_SIDE, LONG_SIDE))
    return _png(image)


def _pdf(data: bytes, pages_left: int, emit: Any) -> None:
    import pypdfium2 as pdfium

    try:
        document = pdfium.PdfDocument(data)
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
        emit(json.dumps({"pages": count}).encode())
        for index in range(count):
            page = document[index]
            width, height = page.get_size()
            scale = PDF_DPI / 72
            if width * height * scale * scale > MAX_PIXELS:
                scale = math.sqrt(MAX_PIXELS / (width * height))
            # Forms were never initialised: may_draw_forms only states it.
            image = page.render(scale=scale, may_draw_forms=False).to_pil()
            image = image.convert("RGB")
            image.thumbnail((LONG_SIDE, LONG_SIDE))
            emit(_png(image))
            page.close()
    finally:
        document.close()


def one(data: bytes, pages_left: int, emit: Any) -> None:
    """Sanitise one file's bytes: emit the result, then each page's PNG."""
    try:
        found = kind(data[:8])
        if found is None:
            raise Refused("not a JPEG, PNG or PDF")
        if found == "pdf":
            _pdf(data, pages_left, emit)
            return
        if pages_left < 1:
            raise Refused(f"this intake has its {PAGES_PER_INTAKE} pages already")
        page = _image(data, found)
        emit(json.dumps({"pages": 1}).encode())
        emit(page)
    except Refused as refused:
        emit(json.dumps({"refused": str(refused)}).encode())


def child(pages_left: int) -> int:
    """The child's whole run: load the parsers, lock the file systems away,
    only then read the file from stdin."""
    out = sys.stdout.buffer

    def emit(frame: bytes) -> None:
        out.write(struct.pack(">I", len(frame)) + frame)
        out.flush()

    import pypdfium2  # noqa: F401  loaded here: no file can be opened later
    from PIL import Image

    Image.init()
    try:
        confine()
    except OSError:
        emit(json.dumps({"refused": NOT_CONFINED}).encode())
        return 0
    one(sys.stdin.buffer.read(), pages_left, emit)
    return 0


# --- the parent: the service, no parser imported ------------------------------


def _limits() -> None:
    """Run in the child between fork and exec."""
    resource.setrlimit(resource.RLIMIT_AS, (CHILD_MEMORY, CHILD_MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (CHILD_SECONDS, CHILD_SECONDS))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # No process or thread of its own: one that outlived it would hold its stdout
    # and stderr open, and the parent would wait for their end for ever.
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))


def _own_limits() -> list[tuple[int, int]]:
    names = [name for name in dir(resource) if name.startswith("RLIMIT_")]
    return [resource.getrlimit(getattr(resource, name)) for name in names]


def _is_id(name: str) -> bool:
    try:
        return str(uuid.UUID(name)) == name
    except ValueError:
        return False


def _open(path: Path) -> IO[bytes]:
    """A regular file, never through a link, never blocking on a FIFO."""
    handle = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise OSError(f"{path.name} is not a regular file")
    return handle


def _pages_used(out: Path, but: str) -> int:
    """Pages of the intake's other files. A result whose original is gone
    does not count: the dashboard rolled that upload back (its commit failed
    after this service had already taken the file), so no row shows it."""
    used = 0
    for result in out.glob("*.json"):
        if result.stem == but or not (out.parent / "in" / result.stem).exists():
            continue
        try:
            with _open(result) as handle:
                text = handle.read(RESULT_BYTES + 1)
            if len(text) > RESULT_BYTES:
                continue
            pages = json.loads(text).get("pages", 0)
        except (OSError, ValueError, AttributeError):
            continue
        used += pages if isinstance(pages, int) and not isinstance(pages, bool) else 0
    return used


def _drop_pages(out: Path, file_id: str) -> None:
    for left in out.glob(f"{file_id}-*"):
        left.unlink(missing_ok=True)


class _Broken(Exception):
    """The child's stdout is not the protocol: short, too long or malformed."""


def _exactly(stream: IO[bytes], size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise _Broken("the child's answer ended early")
    return data


def _frame_size(stream: IO[bytes], cap: int) -> int:
    size = int.from_bytes(_exactly(stream, 4), "big")
    if size > cap:
        raise _Broken(f"a frame of {size} bytes, more than {cap}")
    return size


def _receive(
    stream: IO[bytes], out: Path, file_id: str, pages_left: int
) -> dict[str, object]:
    """Read the child's frames and write its pages; what it may say is checked
    here, since the child is the side a parser bug could have taken over."""
    try:
        result = json.loads(_exactly(stream, _frame_size(stream, RESULT_BYTES)))
    except ValueError as problem:
        raise _Broken("the result is not JSON") from problem
    if (
        isinstance(result, dict)
        and set(result) == {"refused"}
        and isinstance(result["refused"], str)
    ):
        return result
    pages = result.get("pages") if isinstance(result, dict) else None
    if not (
        isinstance(pages, int)
        and not isinstance(pages, bool)
        and 0 < pages <= pages_left
        and set(result) == {"pages"}
    ):
        raise _Broken(f"a result outside the protocol: {result!r:.200}")
    total = 0
    for number in range(1, pages + 1):
        size = _frame_size(stream, PAGE_BYTES)
        total += size
        if total > CHILD_OUTPUT:
            raise _Broken(f"more than {CHILD_OUTPUT} bytes of pages")
        part = out / f"{file_id}-{number}.png.part"
        with part.open("wb") as written:
            first = _exactly(stream, min(size, 1024 * 1024))
            if not first.startswith(PNG):
                raise _Broken(f"page {number} is not a PNG")
            written.write(first)
            left = size - len(first)
            while left:
                chunk = _exactly(stream, min(left, 1024 * 1024))
                written.write(chunk)
                left -= len(chunk)
        part.replace(out / f"{file_id}-{number}.png")
    if stream.read(1):
        raise _Broken("more after the last page")
    return {"pages": pages}


def _tail(stream: IO[bytes], kept: bytearray) -> None:
    """Drain the child's stderr, keeping its last 2,000 bytes for the log."""
    for chunk in iter(lambda: stream.read(4096), b""):
        kept += chunk
        del kept[:-2000]


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _run_child(
    src: Path, out: Path, file_id: str, pages_left: int, timeout: float
) -> dict[str, object] | None:
    with _open(src) as original:
        # The original is the child's stdin: it reads the file through this
        # descriptor, as it can open no path itself.
        child_process = subprocess.Popen(
            [sys.executable, "-I", __file__, "one", str(pages_left)],
            stdin=original,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            preexec_fn=_limits,
            env={"PATH": "/usr/bin:/bin"},
        )
    assert child_process.stdout is not None and child_process.stderr is not None
    stopper = threading.Timer(timeout, child_process.kill)
    stopper.start()
    errors = bytearray()
    drain = threading.Thread(target=_tail, args=(child_process.stderr, errors))
    drain.start()
    result: dict[str, object] | None = None
    problem = ""
    try:
        result = _receive(child_process.stdout, out, file_id, pages_left)
    except _Broken as broken:
        problem = str(broken)
    finally:
        if result is None:
            child_process.kill()
        code = child_process.wait()
        stopper.cancel()
        drain.join()
        child_process.stdout.close()
        child_process.stderr.close()
    if code != 0 or problem:
        _say(
            f"sanitiser child for {file_id} failed: exit {code}, {problem or 'no answer'}; "
            f"stderr: {errors.decode(errors='replace')[-1000:]!r}"
        )
        return None
    return result


def handle(src: Path, timeout: float = CHILD_SECONDS + 15) -> dict[str, object]:
    """Sanitise one waiting file in a child and write its result file."""
    file_id = src.name
    out = src.parent.parent / "out"
    out.mkdir(exist_ok=True)
    _drop_pages(out, file_id)
    pages_left = PAGES_PER_INTAKE - _pages_used(out, file_id)
    result = _run_child(src, out, file_id, pages_left, timeout) or {
        "refused": UNREADABLE
    }
    if "refused" in result:
        _drop_pages(out, file_id)
    _write_result(out, file_id, result)
    return result


def _write_result(out: Path, file_id: str, result: dict[str, object]) -> None:
    written = out / f"{file_id}.json.part"
    written.write_text(json.dumps(result))
    written.replace(out / f"{file_id}.json")


def waiting(root: Path) -> list[Path]:
    """Complete originals without a result, the earliest upload first, so the
    intake's page budget goes to the files in the order they came."""
    found = []
    for src in root.glob("*/in/*"):
        if not (_is_id(src.parent.parent.name) and _is_id(src.name)):
            continue  # a .part still being written, or nothing of the dashboard's
        try:
            seen = src.lstat()
            if (src.parent.parent / "out" / f"{src.name}.json").exists():
                continue
        except FileNotFoundError:
            continue  # its intake was removed meanwhile
        if stat.S_ISREG(seen.st_mode):
            found.append((seen.st_mtime_ns, src.name, src))
    return [src for _, _, src in sorted(found)]


def _begin(tries: Path) -> None:
    tries.parent.mkdir(exist_ok=True)
    with tries.open("ab") as counted:
        counted.write(b".")
        if counted.tell() > TRIES:
            raise RuntimeError(f"the service ended {TRIES} times during this file")


def process_once(root: Path = ROOT) -> int:
    handled = 0
    limits = _own_limits()
    for src in waiting(root):
        tries = src.parent.parent / "out" / f"{src.name}.tries"
        try:
            _begin(tries)
            handle(src)
            handled += 1
        except FileNotFoundError:
            pass  # the intake was deleted while it waited
        except Exception as problem:  # noqa: BLE001  one bad file stops no other
            _say(f"sanitiser failed on {src.name}: {problem!r:.300}")
            try:
                out = src.parent.parent / "out"
                out.mkdir(exist_ok=True)
                _drop_pages(out, src.name)
                _write_result(out, src.name, {"refused": UNREADABLE})
            except OSError as again:
                _say(f"sanitiser could not refuse {src.name}: {again!r:.300}")
        # A child of the same user may lower this process's limits (prlimit), and
        # a hard limit never comes back: only a restart by Compose brings it.
        if _own_limits() != limits:
            sys.exit(f"sanitiser restarts: its limits changed during {src.name}")
        tries.unlink(missing_ok=True)
    return handled


def main(argv: list[str]) -> int:
    if argv[:1] == ["one"]:
        return child(int(argv[1]))
    # The child runs as the same user and may signal this process (#1322 V1). As
    # PID 1 of the container the kernel drops every signal from inside it that has
    # no handler, SIGKILL too; only SIGINT has one, Python's own. So never add a
    # handler here, for SIGTERM neither: `docker stop` ends the service with
    # SIGKILL after its grace period, and a file cut off is begun again.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    while True:
        try:
            process_once()
        except OSError as problem:
            _say(f"sanitiser round failed: {problem}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
