"""Menu intake of the operator dashboard (#572 PR 1, docs/23 §9): uploads are
judged by their first bytes, capped in size and count, stored under random ids,
served only as the sanitiser's PNG copies, and deleted on removal or after 14
days. Against a scratch operator database, as `test_dashboard_customers.py`;
the sanitiser's own work is `test_menu_sanitiser.py`."""

import importlib.util
import io
import json
import os
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError, OperationalError

from api.dashboard import intakes
from api.dashboard.config import settings
from api.dashboard.customers import add_customer
from api.dashboard.models import MenuIntake, MenuIntakeFile, OperatorAudit
from api.tests import test_dashboard_customers as base
from api.tests.test_dashboard_customers import (
    TOKEN_A,
    TOKEN_B,
    _config,
    _signed_in,
    _url,
)

operator_url = base.operator_url
sessions = base.sessions
clock = base.clock
client = base.client
factors = base.factors

ROOT = Path(__file__).resolve().parents[2]
JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"\x00" * 64
PDF = b"%PDF-1.7\n" + b"x" * 64
PNG_PAGE = b"\x89PNG\r\n\x1a\n" + b"page" * 8


def _sanitiser():
    spec = importlib.util.spec_from_file_location(
        "sanitiser_protocol", ROOT / "deploy" / "sanitiser" / "sanitiser.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def volume(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "operator_intake_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
def operator(client, sessions, factors, clock, volume):
    with sessions() as db:
        add_customer(db, "alpha", _url("alpha"), TOKEN_A)
        add_customer(db, "beta", _url("beta"), TOKEN_B)
        db.commit()
    _signed_in(client, factors, clock)
    return client


def _csrf(client) -> str:
    return client.cookies.get("ops_csrf", "")


def _open(client, key: str = "alpha") -> str:
    answer = client.post(
        f"/customers/{key}/intakes",
        data={"csrf_token": _csrf(client)},
        follow_redirects=False,
    )
    assert answer.status_code == 303, answer.text
    return answer.headers["location"].rsplit("/", 1)[1]


def _upload(client, intake: str, body: bytes, key: str = "alpha", token=None):
    return client.post(
        f"/customers/{key}/intakes/{intake}/files",
        content=body,
        headers={
            "Content-Type": "application/octet-stream",
            "X-CSRF-Token": _csrf(client) if token is None else token,
        },
    )


def _in(volume: Path, intake: str) -> list[str]:
    return sorted(p.name for p in (volume / intake / "in").iterdir())


def _sanitised(volume: Path, intake: str, file_id: str, pages: int) -> None:
    """What the sanitiser leaves for one file (its folder protocol)."""
    out = volume / intake / "out"
    out.mkdir(exist_ok=True)
    for n in range(1, pages + 1):
        (out / f"{file_id}-{n}.png").write_bytes(PNG_PAGE + str(n).encode())
    (out / f"{file_id}.json").write_text(json.dumps({"pages": pages}))


# --- the protocol and the table -----------------------------------------------


def test_the_dashboard_and_the_sanitiser_know_the_same_three_types():
    assert intakes.KINDS == _sanitiser().KINDS
    assert intakes.MAX_PAGES == _sanitiser().PAGES_PER_INTAKE


def test_op008_creates_both_tables_and_its_downgrade_drops_only_them(operator_url):
    cfg = _config(operator_url)
    engine = create_engine(operator_url)
    try:
        command.upgrade(cfg, "head")
        names = set(inspect(engine).get_table_names())
        assert {"menu_intakes", "menu_intake_files"} <= names
        command.downgrade(cfg, "op007")
        names = set(inspect(engine).get_table_names())
        assert not {"menu_intakes", "menu_intake_files"} & names
        assert "operator_customers" in names
        command.upgrade(cfg, "head")
        assert "menu_intake_files" in inspect(engine).get_table_names()
    finally:
        engine.dispose()


# --- upload -------------------------------------------------------------------


def test_an_upload_is_stored_under_a_random_id_with_its_row_and_audit(
    operator, sessions, volume
):
    intake = _open(operator)

    answer = _upload(operator, intake, JPEG)

    assert answer.status_code == 201
    file_id = answer.json()["file"]
    assert _in(volume, intake) == [file_id]
    assert (volume / intake / "in" / file_id).read_bytes() == JPEG
    with sessions() as db:
        row = db.get(MenuIntakeFile, uuid.UUID(file_id))
        assert (row.kind, row.size_bytes) == ("jpeg", len(JPEG))
        actions = db.scalars(select(OperatorAudit.action)).all()
    assert "menu.intake_opened" in actions
    assert "menu.intake_file_added" in actions


@pytest.mark.parametrize(
    "body",
    [
        b"GIF89a" + b"\0" * 20,
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        b"PK\x03\x04",
    ],
)
def test_a_file_of_another_type_is_refused_by_its_first_bytes(operator, volume, body):
    intake = _open(operator)

    answer = _upload(operator, intake, body)

    assert answer.status_code == 415
    assert "JPEG, PNG or PDF" in answer.json()["refused"]
    assert _in(volume, intake) == []


def test_an_empty_file_is_refused(operator, volume):
    intake = _open(operator)
    assert _upload(operator, intake, b"").status_code == 400
    assert _in(volume, intake) == []


def test_a_file_over_the_cap_is_refused_while_streaming_and_leaves_no_part(
    operator, volume, monkeypatch
):
    monkeypatch.setattr(intakes, "MAX_BYTES", 32)
    intake = _open(operator)

    def body():
        # No Content-Length: only the stream itself shows the size.
        yield JPEG[:16]
        yield JPEG[16:48]

    answer = operator.post(
        f"/customers/alpha/intakes/{intake}/files",
        content=body(),
        headers={"X-CSRF-Token": _csrf(operator)},
    )

    assert answer.status_code == 413
    assert _in(volume, intake) == []


def test_a_declared_length_over_the_cap_is_refused_before_reading(operator, volume):
    intake = _open(operator)
    answer = operator.post(
        f"/customers/alpha/intakes/{intake}/files",
        content=JPEG,
        headers={
            "X-CSRF-Token": _csrf(operator),
            "Content-Length": str(intakes.MAX_BYTES + 1),
        },
    )
    assert answer.status_code == 413
    assert _in(volume, intake) == []


def test_the_file_cap_of_an_intake_holds(operator, volume, monkeypatch):
    monkeypatch.setattr(intakes, "MAX_FILES", 2)
    intake = _open(operator)
    assert _upload(operator, intake, JPEG).status_code == 201
    assert _upload(operator, intake, PDF).status_code == 201

    answer = _upload(operator, intake, JPEG)

    assert answer.status_code == 409
    assert "2 files" in answer.json()["refused"]
    assert len(_in(volume, intake)) == 2


def test_an_upload_without_the_csrf_header_or_signed_out_is_refused(
    operator, volume, client
):
    intake = _open(operator)
    assert _upload(operator, intake, JPEG, token="").status_code == 403
    assert _upload(operator, intake, JPEG, token="forged").status_code == 403
    for name in list(operator.cookies.keys()):
        if "session" in name:
            operator.cookies.delete(name)
    assert _upload(operator, intake, JPEG).status_code == 401
    assert _in(volume, intake) == []


def test_an_intake_is_only_reachable_under_its_own_customer(operator, volume):
    intake = _open(operator, "alpha")
    assert _upload(operator, intake, JPEG, key="beta").status_code == 404
    assert operator.get(f"/customers/beta/intakes/{intake}").status_code == 404
    assert operator.get("/customers/alpha/intakes/not-an-id").status_code == 404
    assert _in(volume, intake) == []


def test_an_intake_for_an_unknown_customer_is_not_opened(operator, volume):
    answer = operator.post(
        "/customers/gamma/intakes",
        data={"csrf_token": _csrf(operator)},
        follow_redirects=False,
    )
    assert answer.status_code == 404
    assert list(volume.iterdir()) == []


# --- what is served -------------------------------------------------------------


def test_only_the_sanitised_png_is_served_inline_never_the_original(operator, volume):
    intake = _open(operator)
    file_id = _upload(operator, intake, PDF).json()["file"]
    pages = f"/customers/alpha/intakes/{intake}/pages/{file_id}"

    assert operator.get(f"{pages}/1").status_code == 404  # not sanitised yet
    _sanitised(volume, intake, file_id, 2)

    answer = operator.get(f"{pages}/2")
    assert answer.status_code == 200
    assert answer.content == PNG_PAGE + b"2"
    assert answer.headers["content-type"] == "image/png"
    assert answer.headers["content-disposition"].startswith("inline")
    assert answer.headers["x-content-type-options"] == "nosniff"
    for wrong in ("3", "0", "-1", "x"):
        assert operator.get(f"{pages}/{wrong}").status_code in (404, 422)
    page = operator.get(f"/customers/alpha/intakes/{intake}")
    assert page.status_code == 200
    assert f"{pages}/1" in page.text and f"{pages}/2" in page.text
    assert "0 KB" in page.text  # 73 bytes, never "0.0 MB"
    for answer in (page, operator.get(f"{pages}/1"), operator.get(f"{pages}/2")):
        assert PDF not in answer.content


def test_a_page_of_one_intake_is_not_served_under_another(operator, volume):
    first, second = _open(operator), _open(operator)
    file_id = _upload(operator, first, JPEG).json()["file"]
    _sanitised(volume, first, file_id, 1)
    # The same page copied into the other intake's folder is still not its file.
    _sanitised(volume, second, file_id, 1)

    path = f"/customers/alpha/intakes/{second}/pages/{file_id}/1"
    assert operator.get(path).status_code == 404


def test_a_refusal_of_the_sanitiser_shows_with_its_reason(operator, volume):
    intake = _open(operator)
    file_id = _upload(operator, intake, PDF).json()["file"]
    out = volume / intake / "out"
    out.mkdir()
    (out / f"{file_id}.json").write_text(
        json.dumps({"refused": "the PDF has 70 pages"})
    )

    page = operator.get(f"/customers/alpha/intakes/{intake}")

    assert "refused" in page.text and "the PDF has 70 pages" in page.text
    assert "/pages/" not in page.text


# --- deletion -------------------------------------------------------------------


def test_removing_an_intake_deletes_its_files_at_once(operator, sessions, volume):
    intake = _open(operator)
    file_id = _upload(operator, intake, JPEG).json()["file"]
    _sanitised(volume, intake, file_id, 1)

    answer = operator.post(
        f"/customers/alpha/intakes/{intake}/delete",
        data={"csrf_token": _csrf(operator)},
        follow_redirects=False,
    )

    assert answer.status_code == 303
    assert not (volume / intake).exists()
    with sessions() as db:
        assert db.get(MenuIntake, uuid.UUID(intake)).deleted_at is not None
    assert operator.get(f"/customers/alpha/intakes/{intake}").status_code == 404
    assert _upload(operator, intake, JPEG).status_code == 404


def test_prune_removes_intakes_untouched_for_14_days_and_stray_folders(
    sessions, volume, clock
):
    with sessions() as db:
        add_customer(db, "alpha", _url("alpha"), TOKEN_A)
        db.commit()
        old = intakes.create(db, "alpha", "maxi", clock.at - timedelta(days=15))
        fresh = intakes.create(db, "alpha", "maxi", clock.at - timedelta(days=13))
    stray, settling = volume / str(uuid.uuid4()), volume / str(uuid.uuid4())
    stray.mkdir()
    settling.mkdir()
    hour_ago = time.time() - 3700
    os.utime(stray, (hour_ago, hour_ago))
    os.utime(volume / str(old.id), (hour_ago, hour_ago))
    os.utime(volume / str(fresh.id), (hour_ago, hour_ago))

    with sessions() as db:
        assert intakes.prune(db, clock.at) == 1

    assert not (volume / str(old.id)).exists()
    assert (volume / str(fresh.id)).exists()
    assert not stray.exists()
    # A folder younger than an hour may belong to an intake whose row is not
    # committed yet.
    assert settling.exists()
    with sessions() as db:
        assert db.get(MenuIntake, old.id).deleted_at == clock.at
        assert db.get(MenuIntake, fresh.id).deleted_at is None
        why = db.scalars(
            select(OperatorAudit.detail).where(
                OperatorAudit.action == "menu.intake_removed"
            )
        ).one()
    assert why == {"intake": str(old.id), "why": "untouched for 14 days"}


def test_looking_at_an_intake_keeps_it(operator, sessions, volume, clock, factors):
    intake = _open(operator)
    clock.at += timedelta(days=10)
    _signed_in(operator, factors, clock)
    assert operator.get(f"/customers/alpha/intakes/{intake}").status_code == 200

    with sessions() as db:
        assert intakes.prune(db, clock.at + timedelta(days=10)) == 0
        assert intakes.prune(db, clock.at + timedelta(days=15)) == 1


# --- with the real sanitiser ----------------------------------------------------


def test_an_upload_goes_through_the_sanitiser_and_comes_back_without_exif(
    operator, volume
):
    """End to end: the dashboard stores, the sanitiser's child re-encodes, the
    dashboard serves the copy. Runs where Pillow is installed (CI's step for
    the sanitiser)."""
    image_module = pytest.importorskip("PIL.Image")
    pytest.importorskip("pypdfium2")
    photo = image_module.new("RGB", (30, 10), "green")
    exif = image_module.Exif()
    exif[0x010F] = "SecretCam"
    buffer = io.BytesIO()
    photo.save(buffer, "JPEG", exif=exif.tobytes())
    intake = _open(operator)
    file_id = _upload(operator, intake, buffer.getvalue()).json()["file"]

    assert _sanitiser().process_once(volume) == 1

    answer = operator.get(f"/customers/alpha/intakes/{intake}/pages/{file_id}/1")
    assert answer.status_code == 200
    assert b"SecretCam" not in answer.content
    with image_module.open(io.BytesIO(answer.content)) as copy:
        assert (copy.format, copy.size) == ("PNG", (30, 10))
        assert not copy.getexif()


def test_a_file_received_while_the_intake_was_removed_is_dropped(
    sessions, volume, clock
):
    """The upload streamed its file, then the operator removed the intake
    before the upload took the row lock: the file must not stay behind."""
    with sessions() as db:
        add_customer(db, "alpha", _url("alpha"), TOKEN_A)
        db.commit()
        intake = intakes.create(db, "alpha", "maxi", clock.at)
        intake_folder = volume / str(intake.id)
        part = intake_folder / "in" / "half.part"
        part.write_bytes(JPEG)
        intakes.remove(db, intake, "maxi", clock.at, "removed by the operator")
        # A second removal, the pruner's for example, changes nothing.
        intakes.remove(db, intake, "system", clock.at, "untouched for 14 days")
        with pytest.raises(intakes.Refused) as refused:
            intakes.admit(
                db, intake, uuid.uuid4(), part, "jpeg", len(JPEG), "maxi", clock.at
            )
        removals = db.scalars(
            select(OperatorAudit.actor).where(
                OperatorAudit.action == "menu.intake_removed"
            )
        ).all()
    assert refused.value.status == 409
    assert not part.exists() and not intake_folder.exists()
    assert removals == ["maxi"]


def test_a_link_in_the_sanitisers_folder_is_never_followed(operator, volume, tmp_path):
    """A sanitiser child taken over through a parser bug could plant links on
    the shared volume; the dashboard serves nothing they point at."""
    secret = tmp_path.parent / "dashboard-secret.txt"
    secret.write_text("not for the browser")
    intake = _open(operator)
    file_id = _upload(operator, intake, PDF).json()["file"]
    _sanitised(volume, intake, file_id, 2)
    out = volume / intake / "out"
    (out / f"{file_id}-1.png").unlink()
    (out / f"{file_id}-1.png").symlink_to(secret)
    pages = f"/customers/alpha/intakes/{intake}/pages/{file_id}"

    assert operator.get(f"{pages}/1").status_code == 404
    # The whole folder swapped for a link to somewhere else.
    out.rename(volume / intake / "moved")
    out.symlink_to(volume / intake / "moved")
    assert operator.get(f"{pages}/2").status_code == 404
    # And the intake's folder itself swapped for a link.
    (volume / intake).rename(volume / "elsewhere")
    (volume / intake).symlink_to(volume / "elsewhere")
    (volume / "elsewhere" / "out").unlink()
    (volume / "elsewhere" / "moved").rename(volume / "elsewhere" / "out")
    assert operator.get(f"{pages}/2").status_code == 404


# --- two requests at once (review of 07.12.2026) --------------------------------


def _two_sessions(sessions, clock):
    with sessions() as db:
        add_customer(db, "alpha", _url("alpha"), TOKEN_A)
        db.commit()
        intake = intakes.create(db, "alpha", "maxi", clock.at)
    return intake.id


def test_an_upload_sees_a_removal_another_request_committed(sessions, volume, clock):
    """Each request has its own session. The upload's session loaded the
    intake before the removal committed; under the lock it must see the
    removal, not its own earlier copy of the row."""
    intake_id = _two_sessions(sessions, clock)
    with sessions() as upload, sessions() as removal:
        seen = intakes.find(upload, "alpha", str(intake_id))
        assert seen is not None
        part = volume / str(intake_id) / "in" / "half.part"
        part.write_bytes(JPEG)
        upload.commit()

        gone = intakes.find(removal, "alpha", str(intake_id))
        assert gone is not None
        assert intakes.remove(removal, gone, "maxi", clock.at, "removed")
        # The removal committed; its folder delete has not run yet.
        part.parent.mkdir(parents=True)
        part.write_bytes(JPEG)

        with pytest.raises(intakes.Refused) as refused:
            intakes.admit(
                upload, seen, uuid.uuid4(), part, "jpeg", 70, "maxi", clock.at
            )
        assert refused.value.status == 409
        assert upload.scalars(select(MenuIntakeFile)).all() == []
    assert _in(volume, str(intake_id)) == []


def test_a_second_removal_from_another_session_changes_nothing(sessions, volume, clock):
    intake_id = _two_sessions(sessions, clock)
    with sessions() as first, sessions() as second:
        mine = intakes.find(first, "alpha", str(intake_id))
        theirs = intakes.find(second, "alpha", str(intake_id))
        assert mine is not None and theirs is not None
        first.commit()
        second.commit()
        assert intakes.remove(first, mine, "maxi", clock.at, "removed")
        assert not intakes.remove(second, theirs, "system", clock.at, "untouched")
        removals = second.scalars(
            select(OperatorAudit.actor).where(
                OperatorAudit.action == "menu.intake_removed"
            )
        ).all()
    assert removals == ["maxi"]


def test_a_part_whose_folder_went_meanwhile_is_a_conflict(sessions, volume, clock):
    """The folder went (a removal's rmtree) but the row still reads live to
    this transaction: the rename fails, and that is the removal's 409."""
    intake_id = _two_sessions(sessions, clock)
    with sessions() as db:
        intake = intakes.find(db, "alpha", str(intake_id))
        assert intake is not None
        part = volume / str(intake_id) / "in" / "gone.part"
        with pytest.raises(intakes.Refused) as refused:
            intakes.admit(db, intake, uuid.uuid4(), part, "pdf", 70, "maxi", clock.at)
    assert refused.value.status == 409


def test_a_file_whose_row_does_not_commit_is_deleted(
    sessions, volume, clock, monkeypatch
):
    intake_id = _two_sessions(sessions, clock)
    file_id = uuid.uuid4()
    with sessions() as db:
        intake = intakes.find(db, "alpha", str(intake_id))
        assert intake is not None
        part = volume / str(intake_id) / "in" / f"{file_id}.part"
        part.write_bytes(JPEG)

        def broken(*_args, **_kwargs):
            # The sanitiser took the renamed file before the commit failed.
            _sanitised(volume, str(intake_id), str(file_id), 2)
            raise RuntimeError("the audit table is gone")

        monkeypatch.setattr(intakes, "audit", broken)
        with pytest.raises(RuntimeError):
            intakes.admit(db, intake, file_id, part, "jpeg", 70, "maxi", clock.at)
        assert db.scalars(select(MenuIntakeFile)).all() == []
    assert _in(volume, str(intake_id)) == []
    assert list((volume / str(intake_id) / "out").iterdir()) == []


def test_a_file_whose_row_the_database_refuses_is_deleted(sessions, volume, clock):
    """The session does not autoflush: the row's INSERT must fail inside the
    cleanup, not in the commit that keeps files of an unknown outcome."""
    intake_id = _two_sessions(sessions, clock)
    file_id = uuid.uuid4()
    with sessions() as db:
        intake = intakes.find(db, "alpha", str(intake_id))
        assert intake is not None
        part = volume / str(intake_id) / "in" / f"{file_id}.part"
        part.write_bytes(JPEG)
        too_large = intakes.MAX_BYTES + 1  # ck_menu_intake_files_size
        with pytest.raises(IntegrityError):
            intakes.admit(
                db, intake, file_id, part, "jpeg", too_large, "maxi", clock.at
            )
    assert _in(volume, str(intake_id)) == []


def test_a_file_whose_commit_answer_got_lost_is_kept(sessions, volume, clock):
    """The server committed the row, then the connection dropped before its
    answer arrived: the row stays, so its file and pages must stay too."""
    intake_id = _two_sessions(sessions, clock)
    file_id = uuid.uuid4()
    with sessions() as db:
        intake = intakes.find(db, "alpha", str(intake_id))
        assert intake is not None
        part = volume / str(intake_id) / "in" / f"{file_id}.part"
        part.write_bytes(JPEG)
        real = db.commit

        def lost() -> None:
            real()
            _sanitised(volume, str(intake_id), str(file_id), 2)
            raise OperationalError("COMMIT", None, Exception("connection lost"))

        db.commit = lost  # type: ignore[method-assign]
        with pytest.raises(OperationalError):
            intakes.admit(db, intake, file_id, part, "jpeg", 70, "maxi", clock.at)
    with sessions() as db:
        intake = intakes.find(db, "alpha", str(intake_id))
        assert intake is not None
        listed = intakes.files(db, intake)
    assert [(f.id, f.pages) for f in listed] == [(file_id, 2)]
    assert _in(volume, str(intake_id)) == [str(file_id)]


def test_the_pruner_keeps_an_intake_touched_after_it_looked(
    sessions, volume, clock, monkeypatch
):
    """The pruner found the intake stale; before it took the lock, the
    operator opened the intake page."""
    with sessions() as db:
        add_customer(db, "alpha", _url("alpha"), TOKEN_A)
        db.commit()
        old = intakes.create(db, "alpha", "maxi", clock.at - timedelta(days=15))
    real = intakes.lock_row

    def touched_first(db, intake_id):
        with sessions() as other:
            row = other.get(MenuIntake, intake_id)
            intakes.touch(other, row, clock.at)
        return real(db, intake_id)

    monkeypatch.setattr(intakes, "lock_row", touched_first)
    with sessions() as db:
        assert intakes.prune(db, clock.at) == 0
        assert db.get(MenuIntake, old.id).deleted_at is None
    assert (volume / str(old.id)).exists()


def test_the_stray_sweep_touches_only_folders_named_like_an_intake(
    sessions, volume, clock, tmp_path_factory
):
    keep = tmp_path_factory.mktemp("keep")
    (keep / "precious").write_text("x")
    hour_ago = time.time() - 3700
    named_link = volume / str(uuid.uuid4())
    named_link.symlink_to(keep)
    other = volume / "lost+found"
    other.mkdir()
    upper = volume / str(uuid.uuid4()).upper()
    upper.mkdir()
    for path in (other, upper):
        os.utime(path, (hour_ago, hour_ago))
    os.utime(named_link, (hour_ago, hour_ago), follow_symlinks=False)

    with sessions() as db:
        assert intakes.prune(db, clock.at) == 0

    assert (keep / "precious").exists() and named_link.is_symlink()
    assert other.exists() and upper.exists()


# --- what the dashboard believes of the volume ------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        '{"pages": true}',
        '{"pages": 61}',
        '{"pages": -1}',
        "[1, 2]",
        '"pages"',
        '{"pages": 1}' + " " * intakes.RESULT_BYTES,
    ],
)
def test_an_odd_answer_of_the_sanitiser_shows_no_page(operator, volume, answer):
    intake = _open(operator)
    file_id = _upload(operator, intake, PDF).json()["file"]
    _sanitised(volume, intake, file_id, 1)
    (volume / intake / "out" / f"{file_id}.json").write_text(answer)

    page = operator.get(f"/customers/alpha/intakes/{intake}")
    image = operator.get(f"/customers/alpha/intakes/{intake}/pages/{file_id}/1")

    assert page.status_code == 200 and "/pages/" not in page.text
    assert image.status_code == 404


@pytest.mark.parametrize("what", ["result link", "result fifo", "page fifo", "loop"])
def test_no_link_or_fifo_on_the_volume_is_followed_or_waited_on(
    operator, volume, tmp_path_factory, what
):
    intake = _open(operator)
    file_id = _upload(operator, intake, PDF).json()["file"]
    _sanitised(volume, intake, file_id, 1)
    out = volume / intake / "out"
    result, page_file = out / f"{file_id}.json", out / f"{file_id}-1.png"
    if what == "result link":
        elsewhere = tmp_path_factory.mktemp("x") / "result.json"
        elsewhere.write_text('{"pages": 1}')
        result.unlink()
        result.symlink_to(elsewhere)
    elif what == "result fifo":
        result.unlink()
        os.mkfifo(result)
    elif what == "page fifo":
        page_file.unlink()
        os.mkfifo(page_file)
    else:
        page_file.unlink()
        page_file.symlink_to(page_file)

    answer = operator.get(f"/customers/alpha/intakes/{intake}/pages/{file_id}/1")

    assert answer.status_code == 404
    assert operator.get(f"/customers/alpha/intakes/{intake}").status_code == 200


def test_the_upload_button_waits_for_its_script_and_the_page_says_so(operator, volume):
    intake = _open(operator)
    file_id = _upload(operator, intake, PDF).json()["file"]
    _sanitised(volume, intake, file_id, 1)

    page = operator.get(f"/customers/alpha/intakes/{intake}").text

    assert '<button type="submit" class="primary" disabled>Upload</button>' in page
    assert "<noscript>" in page and "needs JavaScript" in page
    assert '<div role="alert"><ul id="intake-refusals"' in page
    # The visible caption names each thumbnail; a screen reader hears it once.
    assert 'alt="" loading="lazy"' in page and "File 1, page 1</span>" in page


# --- the pruner beside the dashboard ------------------------------------------------


def test_the_pruner_outlives_a_bad_round_and_stops_on_its_event(monkeypatch, caplog):
    rounds = []

    class _Db:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def prune(_db, _at):
        rounds.append(1)
        if len(rounds) == 1:
            raise RuntimeError("a bad round")
        return 0

    monkeypatch.setattr(intakes, "PRUNE_SECONDS", 0.01)
    monkeypatch.setattr(intakes, "SessionLocal", _Db)
    monkeypatch.setattr(intakes, "prune", prune)
    with caplog.at_level("ERROR"):
        stop = intakes.start()
        deadline = time.monotonic() + 5
        while len(rounds) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
    assert len(rounds) >= 3
    assert "Menu intake prune failed" in caplog.text
    stop.set()
    for thread in [t for t in threading.enumerate() if t.name == "intake-prune"]:
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_the_dashboard_starts_the_pruner_and_stops_it_with_the_app(monkeypatch):
    from fastapi.testclient import TestClient

    from api.dashboard import app as web

    stop = threading.Event()
    monkeypatch.setattr(intakes, "start", lambda: stop)
    with TestClient(web.app):
        assert not stop.is_set()
    assert stop.is_set()
