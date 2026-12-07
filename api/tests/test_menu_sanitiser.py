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
