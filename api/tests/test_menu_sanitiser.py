"""The sanitiser of menu uploads (#572, docs/23 §9): what comes out of a child is
a fresh PNG per page and a result file, nothing of the original's metadata, no
bomb decoded, no PDF script run and no attachment kept.

Pillow and pypdfium2 live in the sanitiser's image only (docs/23 §10), so the
main test run skips this file; CI runs it in a step of its own with
deploy/sanitiser/requirements.txt installed, where a skip fails the step.
"""

import importlib.util
import io
import json
import os
import resource
import signal
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

Image = pytest.importorskip("PIL.Image")
PngImagePlugin = pytest.importorskip("PIL.PngImagePlugin")
pytest.importorskip("pypdfium2")

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "sanitiser", ROOT / "deploy" / "sanitiser" / "sanitiser.py"
)
assert _spec is not None and _spec.loader is not None
sanitiser = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sanitiser)


def pdf_bytes(objects: list[bytes]) -> bytes:
    """A PDF with these objects (1 is the catalog) and a correct xref table."""
    out = io.BytesIO()
    out.write(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, xref)
    )
    return out.getvalue()


def _stream(data: bytes, head: bytes = b"") -> bytes:
    return b"<< %s/Length %d >>\nstream\n" % (head, len(data)) + data + b"\nendstream"


def plain_pdf(pages: int, catalog_extra: bytes = b"", extra: list[bytes] | None = None):
    """`pages` pages of 200 by 200 points, each a blue square; objects 1 to 3
    are catalog, page tree and content, the pages follow, then `extra`."""
    first_page = 4
    kids = b" ".join(b"%d 0 R" % (first_page + n) for n in range(pages))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R " + catalog_extra + b">>",
        b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, pages),
        _stream(b"0 0 1 rg 20 20 160 160 re f"),
    ]
    objects += [
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 3 0 R >>"
    ] * pages
    return pdf_bytes(objects + (extra or []))


def _intake(tmp_path: Path) -> Path:
    intake = tmp_path / str(uuid.uuid4())
    (intake / "in").mkdir(parents=True)
    return intake


def _put(intake: Path, data: bytes) -> Path:
    src = intake / "in" / str(uuid.uuid4())
    src.write_bytes(data)
    return src


def _out(intake: Path) -> list[str]:
    return sorted(p.name for p in (intake / "out").iterdir())


def _jpeg_with_exif() -> bytes:
    image = Image.new("RGB", (40, 20), "red")
    exif = Image.Exif()
    exif[0x010F] = "SecretCam"  # Make
    exif[0x0112] = 6  # Orientation: rotate 90 degrees on display
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif.tobytes(), comment=b"a comment")
    return buffer.getvalue()


def test_a_jpeg_becomes_one_png_without_exif_turned_upright(tmp_path):
    intake = _intake(tmp_path)
    src = _put(intake, _jpeg_with_exif())

    assert sanitiser.handle(src) == {"pages": 1}

    assert _out(intake) == [f"{src.name}-1.png", f"{src.name}.json"]
    page = (intake / "out" / f"{src.name}-1.png").read_bytes()
    assert b"SecretCam" not in page and b"a comment" not in page
    with Image.open(io.BytesIO(page)) as copy:
        assert copy.format == "PNG"
        assert not copy.getexif()
        assert copy.info.keys() <= {"dpi"}
        # The orientation was applied to the pixels, then dropped.
        assert copy.size == (20, 40)


def test_png_text_chunks_do_not_survive(tmp_path):
    info = PngImagePlugin.PngInfo()
    info.add_text("Author", "someone@example.com")
    buffer = io.BytesIO()
    Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(buffer, "PNG", pnginfo=info)
    intake = _intake(tmp_path)
    src = _put(intake, buffer.getvalue())

    assert sanitiser.handle(src) == {"pages": 1}

    page = (intake / "out" / f"{src.name}-1.png").read_bytes()
    assert b"someone@example.com" not in page
    with Image.open(io.BytesIO(page)) as copy:
        # Transparent became white, not black.
        assert copy.getpixel((0, 0)) == (255, 255, 255)


@pytest.mark.parametrize("side", [7_500, 11_000])
def test_a_decompression_bomb_is_refused_and_leaves_no_page(tmp_path, side):
    """Above the cap (7,500 squared is 56 million pixels) Pillow warns, above
    twice the cap it raises; both are a refusal. A one-bit image compresses to
    a few kilobytes."""
    buffer = io.BytesIO()
    Image.new("1", (side, side)).save(buffer, "PNG")
    assert len(buffer.getvalue()) < 100_000
    intake = _intake(tmp_path)
    src = _put(intake, buffer.getvalue())

    result = sanitiser.handle(src)

    assert "pixels" in result["refused"]
    assert _out(intake) == [f"{src.name}.json"]


def test_a_pdf_with_javascript_and_an_attachment_gives_only_its_pixels(tmp_path):
    secret = b"ATTACHED-SECRET-BYTES"
    js = b"app.launchURL('https://example.com/leak')"
    # Objects 5 to 7: the script, the file specification, the embedded file.
    pdf = plain_pdf(
        1,
        catalog_extra=(
            b"/OpenAction 5 0 R /AcroForm << /Fields [] >> "
            b"/Names << /EmbeddedFiles << /Names [(menu.txt) 6 0 R] >> >> "
        ),
        extra=[
            b"<< /S /JavaScript /JS (" + js + b") >>",
            b"<< /Type /Filespec /F (menu.txt) /EF << /F 7 0 R >> >>",
            _stream(secret, b"/Type /EmbeddedFile "),
        ],
    )
    intake = _intake(tmp_path)
    src = _put(intake, pdf)

    assert sanitiser.handle(src) == {"pages": 1}

    assert _out(intake) == [f"{src.name}-1.png", f"{src.name}.json"]
    page = (intake / "out" / f"{src.name}-1.png").read_bytes()
    assert secret not in page and b"launchURL" not in page
    with Image.open(io.BytesIO(page)) as copy:
        # 200 points at 200 dpi, the blue square drawn.
        assert copy.size == (556, 556)
        assert copy.getpixel((278, 278)) == (0, 0, 255)


def test_the_pages_of_an_intake_stop_at_sixty_across_files(tmp_path):
    intake = _intake(tmp_path)
    first = _put(intake, plain_pdf(40))
    assert sanitiser.handle(first) == {"pages": 40}

    second = _put(intake, plain_pdf(21))
    result = sanitiser.handle(second)

    assert result == {"refused": "the PDF has 21 pages, this intake has 20 of 60 left"}
    assert not list((intake / "out").glob(f"{second.name}-*"))
    third = _put(intake, plain_pdf(20))
    assert sanitiser.handle(third) == {"pages": 20}
    fourth = _put(intake, _jpeg_with_exif())
    assert "60 pages already" in sanitiser.handle(fourth)["refused"]


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"%PDF-1.7\nnot really a pdf", "cannot be opened"),
        (b"GIF89a" + b"\0" * 20, "not a JPEG, PNG or PDF"),
        (b"\xff\xd8\xff\xe0" + b"\0" * 50, sanitiser.UNREADABLE),
    ],
)
def test_a_broken_or_foreign_file_is_refused_with_its_reason(tmp_path, data, reason):
    intake = _intake(tmp_path)
    src = _put(intake, data)

    result = sanitiser.handle(src)

    assert reason in result["refused"]
    assert json.loads((intake / "out" / f"{src.name}.json").read_text()) == result


def test_a_child_that_crashes_is_logged_with_its_exit_and_stderr(tmp_path, capsys):
    intake = _intake(tmp_path)
    src = _put(intake, b"\xff\xd8\xff\xe0" + b"\0" * 50)

    assert sanitiser.handle(src) == {"refused": sanitiser.UNREADABLE}

    logged = capsys.readouterr().err
    assert f"child for {src.name} failed: exit 1" in logged
    assert "UnidentifiedImageError" in logged


def test_a_child_that_runs_too_long_is_ended_and_the_file_refused(tmp_path):
    intake = _intake(tmp_path)
    src = _put(intake, plain_pdf(3))

    assert sanitiser.handle(src, timeout=0.001) == {"refused": sanitiser.UNREADABLE}
    assert _out(intake) == [f"{src.name}.json"]


def test_the_service_takes_only_complete_files_of_the_dashboard_once(tmp_path):
    intake = _intake(tmp_path)
    done = _put(intake, _jpeg_with_exif())
    (intake / "in" / f"{uuid.uuid4()}.part").write_bytes(b"\x89PNG half")
    (intake / "in" / "not-an-id").write_bytes(b"%PDF-")
    stray = tmp_path / "stray" / "in"
    stray.mkdir(parents=True)
    (stray / str(uuid.uuid4())).write_bytes(b"%PDF-")

    assert sanitiser.process_once(tmp_path) == 1
    assert sanitiser.process_once(tmp_path) == 0
    assert _out(intake) == [f"{done.name}-1.png", f"{done.name}.json"]
    assert not (tmp_path / "stray" / "out").exists()


def test_sixteen_bit_grey_keeps_its_shade(tmp_path):
    """A 16-bit grey PNG (Pillow's mode I;16) converted straight to RGB clips
    every value above 255 to white; 40,000 of 65,535 is 156 of 255."""
    buffer = io.BytesIO()
    Image.new("I;16", (8, 4), 40000).save(buffer, "PNG")
    intake = _intake(tmp_path)
    src = _put(intake, buffer.getvalue())

    assert sanitiser.handle(src) == {"pages": 1}

    with Image.open(intake / "out" / f"{src.name}-1.png") as copy:
        assert copy.getpixel((0, 0)) == (156, 156, 156)


def test_a_large_transparent_image_is_shrunk_and_set_on_white(tmp_path):
    buffer = io.BytesIO()
    Image.new("RGBA", (5000, 100), (0, 0, 255, 0)).save(buffer, "PNG")
    intake = _intake(tmp_path)
    src = _put(intake, buffer.getvalue())

    assert sanitiser.handle(src) == {"pages": 1}

    with Image.open(intake / "out" / f"{src.name}-1.png") as copy:
        assert copy.size == (4096, 82)
        assert copy.getpixel((10, 10)) == (255, 255, 255)


# --- the child's confinement ------------------------------------------------------

CONFINED = """
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("s", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.confine()
seen = {}
for name, attempt in (
    ("read", lambda: open(sys.argv[2], "rb").read()),
    ("write", lambda: open(sys.argv[3], "wb").write(b"x")),
    ("list", lambda: os.listdir(sys.argv[4])),
    ("make", lambda: os.mkdir(os.path.join(sys.argv[4], "made"))),
    ("remove", lambda: os.unlink(sys.argv[2])),
):
    try:
        attempt()
        seen[name] = "allowed"
    except PermissionError:
        seen[name] = "denied"
sys.stdout.write(json.dumps(seen))
"""


def test_a_confined_child_can_open_write_or_list_no_path(tmp_path):
    """After `confine` the child has no file system: an exploited parser
    cannot read another customer's intake, plant a file or look around.
    What it was given before (stdin and stdout) still works."""
    other = _intake(tmp_path)
    original = _put(other, b"%PDF- another customer's menu")
    planted = other / "out-planted.png"

    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            CONFINED,
            str(ROOT / "deploy" / "sanitiser" / "sanitiser.py"),
            str(original),
            str(planted),
            str(tmp_path),
        ],
        capture_output=True,
        check=True,
    )

    assert json.loads(done.stdout) == dict.fromkeys(
        ("read", "write", "list", "make", "remove"), "denied"
    )
    assert original.exists() and not planted.exists()
    assert not (tmp_path / "made").exists()


def test_without_landlock_the_child_refuses_rather_than_parse(tmp_path):
    script = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('s', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "def missing():\n"
        "    raise OSError(38, 'Landlock is not available')\n"
        "module.confine = missing\n"
        "sys.exit(module.child(60))\n"
    )
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            script,
            str(ROOT / "deploy" / "sanitiser" / "sanitiser.py"),
        ],
        input=_jpeg_with_exif(),
        capture_output=True,
        check=True,
    )

    (size,) = struct.unpack(">I", done.stdout[:4])
    assert json.loads(done.stdout[4 : 4 + size]) == {"refused": sanitiser.NOT_CONFINED}
    assert len(done.stdout) == 4 + size


# --- the service outlives its child (#1322 V1) --------------------------------------

SIGNALS_ITS_PARENT = """
import importlib.util, json, os, signal, sys
spec = importlib.util.spec_from_file_location("s", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
abi = module.confine()
try:
    os.kill(os.getppid(), signal.SIGCONT)
    seen = "sent"
except PermissionError:
    seen = "denied"
sys.stdout.write(json.dumps([abi, seen]))
"""


def test_a_confined_child_can_signal_its_parent_only_before_landlock_abi_6():
    """SIGCONT does nothing to a running process, so the test process is a safe
    target; the kernel refuses every signal or none. Below ABI 6 the parent's own
    SIG_IGN and its place as PID 1 hold (the test below, and
    scripts/sanitiser_image_check.sh)."""
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            SIGNALS_ITS_PARENT,
            str(ROOT / "deploy" / "sanitiser" / "sanitiser.py"),
        ],
        capture_output=True,
        check=True,
    )

    abi, seen = json.loads(done.stdout)
    assert seen == ("denied" if abi >= 6 else "sent")


def _answer(intake: Path, src: Path) -> dict[str, object]:
    result = intake / "out" / f"{src.name}.json"
    deadline = time.monotonic() + 30
    while not result.exists():
        assert time.monotonic() < deadline, "the service gave no answer"
        time.sleep(0.05)
    return json.loads(result.read_text())


def test_the_running_service_ignores_an_interrupt(tmp_path):
    intake = _intake(tmp_path)
    before = _put(intake, _jpeg_with_exif())
    service = subprocess.Popen(
        [sys.executable, "-I", str(ROOT / "deploy" / "sanitiser" / "sanitiser.py")],
        env={**os.environ, "INTAKE_ROOT": str(tmp_path)},
    )
    try:
        assert _answer(intake, before) == {"pages": 1}
        service.send_signal(signal.SIGINT)
        after = _put(intake, _jpeg_with_exif())
        assert _answer(intake, after) == {"pages": 1}
        assert service.poll() is None
    finally:
        service.kill()
        service.wait()


def test_a_child_may_start_no_process():
    """A process the child left behind would keep its stdout and stderr open
    after the child is killed, and the parent would wait for their end for ever."""
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import resource as r; print(r.getrlimit(r.RLIMIT_NPROC))",
        ],
        preexec_fn=sanitiser._limits,
        capture_output=True,
        text=True,
        check=True,
    )

    assert done.stdout == "(0, 0)\n"


def test_a_file_that_keeps_ending_the_service_is_refused_on_the_next_start(
    tmp_path, monkeypatch, capsys
):
    """Each start of the service that dies in the same file counts; then the
    file is refused without a child and the queue goes on."""
    intake = _intake(tmp_path)
    deadly, waiting = _put(intake, _jpeg_with_exif()), _put(intake, _jpeg_with_exif())
    os.utime(deadly, ns=(1_000_000_000, 1_000_000_000))
    real = sanitiser._run_child

    class Died(BaseException):
        """Stands in for the end of the whole service."""

    def run_child(src, *args):
        if src == deadly:
            raise Died
        return real(src, *args)

    monkeypatch.setattr(sanitiser, "_run_child", run_child)
    for _ in range(sanitiser.TRIES):
        with pytest.raises(Died):
            sanitiser.process_once(tmp_path)
        assert not (intake / "out" / f"{deadly.name}.json").exists()

    assert sanitiser.process_once(tmp_path) == 1

    assert _out(intake) == sorted(
        [f"{deadly.name}.json", f"{waiting.name}-1.png", f"{waiting.name}.json"]
    )
    assert _answer(intake, deadly) == {"refused": sanitiser.UNREADABLE}
    assert _answer(intake, waiting) == {"pages": 1}
    logged = capsys.readouterr().err
    assert deadly.name in logged and "the service ended 3 times" in logged


def test_a_file_interrupted_once_is_still_sanitised(tmp_path, monkeypatch):
    """A `docker stop` or a reboot in the middle of a file costs it nothing."""
    intake = _intake(tmp_path)
    src = _put(intake, _jpeg_with_exif())

    def stopped(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as during:
        during.setattr(sanitiser, "_run_child", stopped)
        with pytest.raises(KeyboardInterrupt):
            sanitiser.process_once(tmp_path)

    assert sanitiser.process_once(tmp_path) == 1
    assert _out(intake) == [f"{src.name}-1.png", f"{src.name}.json"]


def test_a_full_disk_the_service_outlives_uses_up_no_try(tmp_path, monkeypatch):
    intake = _intake(tmp_path)
    src = _put(intake, _jpeg_with_exif())

    def full(*args):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as during:
        during.setattr(sanitiser, "_write_result", full)
        for _ in range(sanitiser.TRIES + 1):
            assert sanitiser.process_once(tmp_path) == 0

    assert sanitiser.process_once(tmp_path) == 1
    assert _answer(intake, src) == {"pages": 1}


def test_the_service_restarts_when_its_own_limits_were_changed(tmp_path, monkeypatch):
    """A process of the same user may lower the parent's limits (prlimit), and
    no process gets a hard limit back: only a restart does. The next file is
    left for the restarted service."""
    intake = _intake(tmp_path)
    first, second = _put(intake, _jpeg_with_exif()), _put(intake, _jpeg_with_exif())
    os.utime(first, ns=(1_000_000_000, 1_000_000_000))
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    real = sanitiser.handle

    def handle(src, *args):
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft - 1, hard))
        return real(src, *args)

    monkeypatch.setattr(sanitiser, "handle", handle)
    try:
        with pytest.raises(SystemExit, match="limits"):
            sanitiser.process_once(tmp_path)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    assert (intake / "out" / f"{first.name}.json").exists()
    assert not (intake / "out" / f"{second.name}.json").exists()


# --- what the parent takes from a child ---------------------------------------------


def _frames(*frames: bytes) -> io.BytesIO:
    return io.BytesIO(b"".join(struct.pack(">I", len(f)) + f for f in frames))


PAGE = sanitiser.PNG + b"pixels"


def test_the_parent_writes_the_pages_the_child_sends(tmp_path):
    stream = _frames(b'{"pages": 2}', PAGE + b"1", PAGE + b"2")

    assert sanitiser._receive(stream, tmp_path, "f", 2) == {"pages": 2}

    assert (tmp_path / "f-2.png").read_bytes() == PAGE + b"2"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["f-1.png", "f-2.png"]


@pytest.mark.parametrize(
    "frames",
    [
        (b'{"pages": 3}', PAGE, PAGE, PAGE),  # more than the intake has left
        (b'{"pages": 0}',),
        (b'{"pages": true}', PAGE),
        (b'{"pages": 1, "refused": "x"}', PAGE),
        (b'{"refused": 7}',),
        (b"[1]",),
        (b"not json",),
        (b'{"pages": 1}', b"GIF89a not a png"),
        (b'{"pages": 2}', PAGE),  # ends early
        (b'{"pages": 1}', PAGE, b"more"),  # something after the last page
    ],
)
def test_the_parent_refuses_an_answer_outside_the_protocol(tmp_path, frames):
    with pytest.raises(sanitiser._Broken):
        sanitiser._receive(_frames(*frames), tmp_path, "f", 2)


def test_the_parent_reads_no_frame_over_its_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(sanitiser, "PAGE_BYTES", 100)
    stream = io.BytesIO(
        struct.pack(">I", 12) + b'{"pages": 1}' + struct.pack(">I", 101)
    )
    with pytest.raises(sanitiser._Broken, match="more than 100"):
        sanitiser._receive(stream, tmp_path, "f", 1)
    huge = io.BytesIO(struct.pack(">I", sanitiser.RESULT_BYTES + 1))
    with pytest.raises(sanitiser._Broken):
        sanitiser._receive(huge, tmp_path, "f", 1)


def test_the_pages_of_a_file_stop_at_the_output_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(sanitiser, "CHILD_OUTPUT", len(PAGE) * 2 - 1)
    stream = _frames(b'{"pages": 2}', PAGE, PAGE)
    with pytest.raises(sanitiser._Broken, match="bytes of pages"):
        sanitiser._receive(stream, tmp_path, "f", 2)


# --- the service's round ------------------------------------------------------------


def test_the_earlier_upload_gets_the_page_budget_first(tmp_path):
    intake = _intake(tmp_path)
    later, earlier = _put(intake, plain_pdf(40)), _put(intake, plain_pdf(40))
    os.utime(earlier, ns=(1_000_000_000, 1_000_000_000))
    os.utime(later, ns=(2_000_000_000, 2_000_000_000))
    (intake / "in" / str(uuid.uuid4())).symlink_to(earlier)

    assert sanitiser.waiting(tmp_path) == [earlier, later]
    assert sanitiser.process_once(tmp_path) == 2

    result = json.loads((intake / "out" / f"{later.name}.json").read_text())
    assert json.loads((intake / "out" / f"{earlier.name}.json").read_text()) == {
        "pages": 40
    }
    assert "20 of 60 left" in result["refused"]


def test_one_file_that_fails_the_parent_does_not_stop_the_round(
    tmp_path, monkeypatch, capsys
):
    intake = _intake(tmp_path)
    first, second = _put(intake, _jpeg_with_exif()), _put(intake, _jpeg_with_exif())
    os.utime(first, ns=(1_000_000_000, 1_000_000_000))
    real = sanitiser.handle

    def handle(src, *args):
        if src == first:
            raise RuntimeError("disk trouble")
        return real(src, *args)

    monkeypatch.setattr(sanitiser, "handle", handle)

    assert sanitiser.process_once(tmp_path) == 1

    assert json.loads((intake / "out" / f"{first.name}.json").read_text()) == {
        "refused": sanitiser.UNREADABLE
    }
    assert (intake / "out" / f"{second.name}-1.png").exists()
    assert "disk trouble" in capsys.readouterr().err


def test_the_page_count_ignores_results_that_are_links_fifos_or_odd(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    # Each result has its original, so only its own oddity can skip it.
    (tmp_path / "in").mkdir()
    for stem in "abcde":
        (tmp_path / "in" / stem).write_bytes(b"%PDF-")
    (out / "a.json").write_text('{"pages": 5}')
    (out / "b.json").write_text('{"pages": true}')
    (out / "c.json").write_text('{"pages": 9}' + " " * sanitiser.RESULT_BYTES)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text('{"pages": 50}')
    (out / "d.json").symlink_to(elsewhere)
    os.mkfifo(out / "e.json")

    assert sanitiser._pages_used(out, "none") == 5


def test_pages_of_a_rolled_back_upload_do_not_count(tmp_path):
    """The dashboard removes an original whose row never committed; the pages
    the service already made for it must not use up the intake's budget."""
    intake = _intake(tmp_path)
    gone = _put(intake, plain_pdf(50))
    assert sanitiser.handle(gone) == {"pages": 50}
    gone.unlink()

    assert sanitiser.handle(_put(intake, plain_pdf(20))) == {"pages": 20}
