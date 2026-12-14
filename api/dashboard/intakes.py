"""Menu intakes of the operator dashboard (#572 PR 1, docs/23 §9).

The operator uploads a customer's menu as JPEG, PNG or PDF files. The dashboard
never parses one: it checks the first bytes, caps size and count, and stores the
file under a random id in the intake's folder on the operator stack's private
volume. The sanitiser service (`deploy/sanitiser/sanitiser.py`, where the folder
protocol is written down) re-encodes each file into PNG pages in a sealed
child process; only those pages are ever served, never an original.

An intake goes with its files when the operator removes it and 14 days after
its last touch (an upload or a look at it); `prune` also removes folders no
live intake owns (a customer removed, a crash between write and commit).
"""

import json
import logging
import os
import shutil
import stat
import threading
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.core.i18n import Say
from api.core.logging import error_text, get_logger, log
from api.dashboard.access import audit
from api.dashboard.config import settings
from api.dashboard.db import SessionLocal
from api.dashboard.models import MenuIntake, MenuIntakeFile
from api.dashboard.text import say

logger = get_logger("api.dashboard.intakes")

MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 40
# Counted by the sanitiser, which is the only one that opens a PDF.
MAX_PAGES = 60
KEEP = timedelta(days=14)
PRUNE_SECONDS = 3600
# The same three as the sanitiser's `KINDS`; test_dashboard_intakes compares them.
KINDS = {
    b"\xff\xd8\xff": "jpeg",
    b"\x89PNG\r\n\x1a\n": "png",
    b"%PDF-": "pdf",
}
SYSTEM = "system"
# The sanitiser's result file is a line of JSON; a page a PNG of at most
# 4096 by 4096 pixels (deploy/sanitiser/sanitiser.py, PAGE_BYTES).
RESULT_BYTES = 4096
PAGE_BYTES = 64 * 1024 * 1024


class Refused(Exception):
    """An upload the dashboard does not keep, with the reason the operator reads."""

    def __init__(self, reason: str | Say, status: int) -> None:
        super().__init__(reason)
        # The words the operator reads, a fixed sentence of this module.
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class FileState:
    id: uuid.UUID
    kind: str
    size_bytes: int
    added_at: datetime
    # Both None while the sanitiser has not answered.
    pages: int | None
    refused: str | Say | None


def root() -> Path:
    return Path(settings.operator_intake_dir)


def folder(intake: MenuIntake) -> Path:
    return root() / str(intake.id)


def kind(head: bytes) -> str | None:
    """The type by the first bytes, never by name or declared type."""
    for magic, name in KINDS.items():
        if head.startswith(magic):
            return name
    return None


def _id(text: str) -> uuid.UUID | None:
    try:
        found = uuid.UUID(text)
    except ValueError:
        return None
    return found if str(found) == text else None


def lock_row(db: Session, intake_id: uuid.UUID) -> MenuIntake | None:
    """The intake's row under its lock, as the database has it now: without
    populate_existing the session's earlier copy would hide a `deleted_at`
    another request committed meanwhile."""
    return db.scalar(
        select(MenuIntake)
        .where(MenuIntake.id == intake_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


def _read(path: Path, cap: int) -> bytes | None:
    """A regular file's bytes, never through a link (the last part of the
    path), never blocking on a FIFO, never more than `cap`; None otherwise."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = handle.read(cap + 1)
    return data if len(data) <= cap else None


def create(db: Session, key: str, actor: str, at: datetime) -> MenuIntake:
    intake = MenuIntake(
        id=uuid.uuid4(),
        customer_key=key,
        created_by=actor,
        created_at=at,
        touched_at=at,
    )
    (folder(intake) / "in").mkdir(parents=True)
    db.add(intake)
    audit(db, actor, "menu.intake_opened", {"intake": str(intake.id)}, target=key)
    db.commit()
    return intake


def find(db: Session, key: str, intake_id: str) -> MenuIntake | None:
    """A live intake of this customer, or None for anything else."""
    found = _id(intake_id)
    if found is None:
        return None
    return db.scalar(
        select(MenuIntake).where(
            MenuIntake.id == found,
            MenuIntake.customer_key == key,
            MenuIntake.deleted_at.is_(None),
        )
    )


def live(db: Session, key: str) -> list[tuple[MenuIntake, int]]:
    """The customer's live intakes, newest first, with their file counts."""
    counted = (
        select(MenuIntake, func.count(MenuIntakeFile.id))
        .outerjoin(MenuIntakeFile, MenuIntakeFile.intake_id == MenuIntake.id)
        .where(MenuIntake.customer_key == key, MenuIntake.deleted_at.is_(None))
        .group_by(MenuIntake.id)
        .order_by(MenuIntake.created_at.desc())
    )
    return [(intake, count) for intake, count in db.execute(counted)]


def touch(db: Session, intake: MenuIntake, at: datetime) -> None:
    intake.touched_at = at
    db.commit()


async def receive(
    chunks: AsyncIterator[bytes], intake: MenuIntake
) -> tuple[uuid.UUID, Path, str, int]:
    """Stream one upload into a `.part` file of the intake, never more than
    MAX_BYTES; the sanitiser does not look at a `.part`. Refused with the part
    removed when it is too large, empty or of another type."""
    file_id = uuid.uuid4()
    part = folder(intake) / "in" / f"{file_id}.part"
    size = 0
    head = b""
    try:
        with part.open("xb") as out:
            async for chunk in chunks:
                size += len(chunk)
                if size > MAX_BYTES:
                    raise Refused(
                        say("menu.too_large", mb=MAX_BYTES // (1024 * 1024)), 413
                    )
                if len(head) < 8:
                    head += chunk[: 8 - len(head)]
                out.write(chunk)
        found = kind(head)
        if size == 0:
            raise Refused(say("menu.empty_file"), 400)
        if found is None:
            raise Refused(say("menu.wrong_type"), 415)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return file_id, part, found, size


def admit(
    db: Session,
    intake: MenuIntake,
    file_id: uuid.UUID,
    part: Path,
    found: str,
    size: int,
    actor: str,
    at: datetime,
) -> None:
    """Keep a received file: under the intake's row lock, so two uploads at
    once cannot pass the file cap together, and only while the intake lives.
    A file whose row fails before the commit is deleted again, original or
    part; one whose commit raises is kept, as that row may exist."""
    final = part.with_name(str(file_id))
    try:
        locked = lock_row(db, intake.id)
        if locked is None or locked.deleted_at is not None:
            raise Refused(say("menu.intake_gone"), 409)
        count = db.scalar(
            select(func.count()).where(MenuIntakeFile.intake_id == intake.id)
        )
        if (count or 0) >= MAX_FILES:
            raise Refused(say("menu.intake_files_full", n=MAX_FILES), 409)
        try:
            part.replace(final)
        except FileNotFoundError as gone:
            # Its folder went with a removal that committed before the lock.
            raise Refused(say("menu.intake_gone"), 409) from gone
        db.add(
            MenuIntakeFile(
                id=file_id,
                intake_id=intake.id,
                kind=found,
                size_bytes=size,
                added_at=at,
            )
        )
        locked.touched_at = at
        audit(
            db,
            actor,
            "menu.intake_file_added",
            {
                "intake": str(intake.id),
                "file": str(file_id),
                "kind": found,
                "bytes": size,
            },
            target=intake.customer_key,
        )
        # No autoflush: a refused row must fail here, inside the cleanup.
        db.flush()
    except BaseException:
        db.rollback()
        part.unlink(missing_ok=True)
        final.unlink(missing_ok=True)
        # The sanitiser may have taken it already: its pages go too.
        for made in (folder(intake) / "out").glob(f"{file_id}*"):
            made.unlink(missing_ok=True)
        raise
    # Outside the cleanup: a commit that raises may still have reached the
    # server (its answer lost), and its row must not lose its file
    # (importer.CommitOutcomeUnknownError keeps the same doubt).
    # shortcut: a commit that truly failed leaves its file in the intake's
    # folder until the intake goes; check the row if such orphans ever pile up.
    db.commit()


def _result(
    intake: MenuIntake, file_id: uuid.UUID
) -> tuple[int | None, str | Say | None]:
    path = folder(intake) / "out" / f"{file_id}.json"
    unreadable = None, say("menu.sanitiser_unreadable")
    try:
        text = _read(path, RESULT_BYTES)
        result = json.loads(text) if text is not None else None
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError):
        return unreadable
    if not isinstance(result, dict):
        return unreadable
    pages, refused = result.get("pages"), result.get("refused")
    if isinstance(pages, int) and not isinstance(pages, bool):
        return (pages, None) if 0 < pages <= MAX_PAGES else unreadable
    return None, refused if isinstance(refused, str) else say("menu.no_page")


def files(db: Session, intake: MenuIntake) -> list[FileState]:
    rows = db.scalars(
        select(MenuIntakeFile)
        .where(MenuIntakeFile.intake_id == intake.id)
        .order_by(MenuIntakeFile.added_at, MenuIntakeFile.id)
    )
    return [
        FileState(
            row.id, row.kind, row.size_bytes, row.added_at, *_result(intake, row.id)
        )
        for row in rows
    ]


def page(db: Session, intake: MenuIntake, file_id: str, number: int) -> bytes | None:
    """The sanitised copy of one page, never anything from `in/`."""
    found = _id(file_id)
    if found is None or number < 1:
        return None
    row = db.get(MenuIntakeFile, found)
    if row is None or row.intake_id != intake.id:
        return None
    pages, _ = _result(intake, row.id)
    if pages is None or number > pages:
        return None
    # Built from the database's ids and a bounded page number only.
    name = f"{row.id}-{int(number)}.png"
    out = os.path.normpath(os.path.join(root().resolve(), str(intake.id), "out"))
    path = os.path.normpath(os.path.join(out, name))
    if not path.startswith(out + os.sep):
        return None
    # The sanitiser shares the volume: a link planted anywhere below the root
    # (after an exploit of it) must not hand out another file. The page is
    # read from the one descriptor opened without following a link.
    try:
        if os.path.realpath(path) != path:
            return None
        return _read(Path(path), PAGE_BYTES)
    except (OSError, RuntimeError, RecursionError):
        return None


def remove(
    db: Session,
    intake: MenuIntake,
    actor: str,
    at: datetime,
    why: str,
    untouched_before: datetime | None = None,
) -> bool:
    """Mark the intake gone under its row lock, then delete its folder: an
    upload that takes the lock after this sees `deleted_at` and drops its file,
    one that took it before has its file deleted here with the rest. A file
    still streaming leaves at most a folder `prune` removes as a stray. With
    `untouched_before` (the pruner) an intake touched since is kept."""
    locked = lock_row(db, intake.id)
    if (
        locked is None
        or locked.deleted_at is not None
        or (untouched_before is not None and locked.touched_at >= untouched_before)
    ):
        db.rollback()
        return False
    locked.deleted_at = at
    # The review's rows go with the files they were read from.
    locked.draft = None
    audit(
        db,
        actor,
        "menu.intake_removed",
        {"intake": str(intake.id), "why": why},
        target=intake.customer_key,
    )
    db.commit()
    shutil.rmtree(folder(intake), ignore_errors=True)
    return True


def prune(db: Session, at: datetime) -> int:
    """Remove intakes untouched for KEEP, and folders no live intake owns."""
    stale = db.scalars(
        select(MenuIntake).where(
            MenuIntake.deleted_at.is_(None), MenuIntake.touched_at < at - KEEP
        )
    ).all()
    removed = sum(
        remove(db, intake, SYSTEM, at, "untouched for 14 days", at - KEEP)
        for intake in stale
    )
    if root().is_dir():
        owned = {
            str(i)
            for i in db.scalars(
                select(MenuIntake.id).where(MenuIntake.deleted_at.is_(None))
            )
        }
        # An hour of grace: `create` makes the folder before its row commits.
        settled = time.time() - 3600
        for left in root().iterdir():
            # Only what `create` could have made: a folder named by an intake
            # id, never a link or anything else someone put on the volume.
            if _id(left.name) is None or left.name in owned:
                continue
            try:
                seen = left.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(seen.st_mode) and seen.st_mtime < settled:
                shutil.rmtree(left, ignore_errors=True)
    return removed


def _run(stop: threading.Event) -> None:
    while True:
        try:
            with SessionLocal() as db:
                prune(db, datetime.now(UTC))
        except Exception as problem:  # noqa: BLE001  the pruner outlives a bad round
            log(
                logger,
                logging.ERROR,
                "Menu intake prune failed",
                error=error_text(problem),
            )
        if stop.wait(PRUNE_SECONDS):
            return


def start() -> threading.Event:
    """Start the pruner beside the dashboard; the event stops it."""
    stop = threading.Event()
    threading.Thread(
        target=_run, args=(stop,), name="intake-prune", daemon=True
    ).start()
    return stop
