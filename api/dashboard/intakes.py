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
import shutil
import threading
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.core.logging import error_text, get_logger, log
from api.dashboard.access import audit
from api.dashboard.config import settings
from api.dashboard.db import SessionLocal
from api.dashboard.models import MenuIntake, MenuIntakeFile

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


class Refused(Exception):
    """An upload the dashboard does not keep, with the reason the operator reads."""

    def __init__(self, reason: str, status: int) -> None:
        super().__init__(reason)
        self.status = status


@dataclass(frozen=True)
class FileState:
    id: uuid.UUID
    kind: str
    size_bytes: int
    added_at: datetime
    # Both None while the sanitiser has not answered.
    pages: int | None
    refused: str | None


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
                    raise Refused(f"larger than {MAX_BYTES // (1024 * 1024)} MB", 413)
                if len(head) < 8:
                    head += chunk[: 8 - len(head)]
                out.write(chunk)
        found = kind(head)
        if size == 0:
            raise Refused("the file is empty", 400)
        if found is None:
            raise Refused("not a JPEG, PNG or PDF (judged by its first bytes)", 415)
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
    once cannot pass the file cap together, and only while the intake lives."""
    try:
        locked = db.scalar(
            select(MenuIntake).where(MenuIntake.id == intake.id).with_for_update()
        )
        if locked is None or locked.deleted_at is not None:
            raise Refused("this intake was removed", 409)
        count = db.scalar(
            select(func.count()).where(MenuIntakeFile.intake_id == intake.id)
        )
        if (count or 0) >= MAX_FILES:
            raise Refused(f"this intake has its {MAX_FILES} files already", 409)
        part.replace(part.with_name(str(file_id)))
    except BaseException:
        db.rollback()
        part.unlink(missing_ok=True)
        raise
    db.add(
        MenuIntakeFile(
            id=file_id, intake_id=intake.id, kind=found, size_bytes=size, added_at=at
        )
    )
    locked.touched_at = at
    audit(
        db,
        actor,
        "menu.intake_file_added",
        {"intake": str(intake.id), "file": str(file_id), "kind": found, "bytes": size},
        target=intake.customer_key,
    )
    db.commit()


def _result(intake: MenuIntake, file_id: uuid.UUID) -> tuple[int | None, str | None]:
    path = folder(intake) / "out" / f"{file_id}.json"
    try:
        result = json.loads(path.read_text())
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError):
        return None, "the sanitiser's answer is unreadable"
    pages, refused = result.get("pages"), result.get("refused")
    if isinstance(pages, int) and pages > 0:
        return pages, None
    return None, refused if isinstance(refused, str) else "no page came out"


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


def page(db: Session, intake: MenuIntake, file_id: str, number: int) -> Path | None:
    """The sanitised copy of one page, never anything from `in/`."""
    found = _id(file_id)
    if found is None or number < 1:
        return None
    row = db.get(MenuIntakeFile, found)
    if row is None or row.intake_id != intake.id:
        return None
    pages, _ = _result(intake, found)
    if pages is None or number > pages:
        return None
    name = f"{found}-{number}.png"
    path = folder(intake) / "out" / name
    # The sanitiser shares the volume: a link it planted anywhere below the
    # root (after an exploit of a parser) must not hand out another file.
    if path.resolve() != root().resolve() / str(intake.id) / "out" / name:
        return None
    return path if path.is_file() else None


def remove(db: Session, intake: MenuIntake, actor: str, at: datetime, why: str) -> None:
    """Mark the intake gone under its row lock, then delete its folder: an
    upload that takes the lock after this sees `deleted_at` and drops its file,
    one that took it before has its file deleted here with the rest. A file
    still streaming leaves at most a folder `prune` removes as a stray."""
    locked = db.scalar(
        select(MenuIntake).where(MenuIntake.id == intake.id).with_for_update()
    )
    if locked is None or locked.deleted_at is not None:
        db.rollback()
        return
    locked.deleted_at = at
    audit(
        db,
        actor,
        "menu.intake_removed",
        {"intake": str(intake.id), "why": why},
        target=intake.customer_key,
    )
    db.commit()
    shutil.rmtree(folder(intake), ignore_errors=True)


def prune(db: Session, at: datetime) -> int:
    """Remove intakes untouched for KEEP, and folders no live intake owns."""
    stale = db.scalars(
        select(MenuIntake).where(
            MenuIntake.deleted_at.is_(None), MenuIntake.touched_at < at - KEEP
        )
    ).all()
    for intake in stale:
        remove(db, intake, SYSTEM, at, "untouched for 14 days")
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
            if (
                left.is_dir()
                and left.name not in owned
                and left.stat().st_mtime < settled
            ):
                shutil.rmtree(left, ignore_errors=True)
    return len(stale)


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
