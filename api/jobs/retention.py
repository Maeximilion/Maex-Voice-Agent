"""Deletion job (docs/03 "Loeschkonzept", T-11.2): personal data goes when its period ends.

`python -m api.jobs.retention` runs one pass; the dispatcher process
(`api/jobs/cold_path.py`) runs one every RETENTION_INTERVAL_SECONDS. A pass
only does what is due, so passes can repeat and a missed one is caught up.

Rows stay and lose their personal fields: the statistics of calls, the items,
prices and times of orders (L18), the reason of a callback. Required text
fields become empty strings, so no column changes and no migration is needed.
Periods are settings (api/config.py), decided by Maxi with the legal check on
20.10.2026 (docs/09 §1 L8, L13). One log line per pass names what it changed.
"""

import logging
import typing
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    CursorResult,
    Select,
    Text,
    UpdateBase,
    and_,
    case,
    cast,
    delete,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.orm import Session

from api.config import settings
from api.core.logging import configure_logging, error_text, get_logger, log
from api.core.time import business_day, business_day_bounds_utc, to_local, tz, utcnow
from api.db import SessionLocal
from api.domain.access.sessions import DEVICE_DAYS, FAILURES_FORGOTTEN, SESSION_DAYS
from api.domain.calls import recordings
from api.domain.calls.recordings import delete_file
from api.domain.customers.personal import (
    CALLBACK_GONE,
    ORDER_DAY,
    ORDER_GONE,
    thin_payload,
)
from api.domain.menu.wishes import HEALTH_NOTE, HEALTH_NOTE_RE
from api.models import (
    AuditLog,
    Call,
    Callback,
    ConsentLog,
    Customer,
    DataSubjectRequest,
    GuiDevice,
    GuiLoginFailure,
    GuiSession,
    Order,
    OrderItem,
    OutboxEvent,
    Recording,
    Reservation,
    Tenant,
)

logger = get_logger("api.jobs.retention")

# A note about the guest's health (`wishes.HEALTH_NOTE`): the whole note goes;
# "ohne Zwiebeln" alone stays until the guest details go.
ALLERGY = HEALTH_NOTE

UNSENT_EXPIRED = "payload removed after {days} days unsent, never sent"
# `done_by` of the duplicate open cards migration 047 closed with `done_at =
# now()`: nobody marked them done, so their period counts from the creation
# (#1158 D3), on a stack that ran 047 late too.
MIGRATION_CLOSED = "migration:047"
# One audit row per tenant for each step that failed in a pass, read by the
# monitor's alarm (api/jobs/monitor.py): only the step's name, no guest data.
STEP_FAILED = "retention.step_failed"
_ALLERGY_RE = HEALTH_NOTE_RE


def purge(session: Session, now: datetime) -> dict[str, int]:
    """One pass over every period. Commits; returns what changed per period.

    Each period runs in a savepoint of its own: one that fails (a broken time
    zone of a tenant, say) is logged by name and rolled back, and the others
    still delete (ultrareview PR #371). The failed names go to the audit log
    too, where the monitor raises the operator's alarm."""
    steps: dict[str, Callable[[], int | dict[str, int]]] = {
        "allergy_notes": lambda: _allergy_notes(
            session, now, settings.retention_allergy_note_days
        ),
        "guest_details": lambda: _guest_details(
            session, now - timedelta(days=settings.retention_guest_details_days)
        ),
        "caller_ids": lambda: _run(
            session,
            update(Call)
            .where(
                Call.started_at
                < now - timedelta(days=settings.retention_caller_id_days),
                Call.caller_id.is_not(None),
            )
            .values(caller_id=None),
        ),
        "callbacks": lambda: _run(
            session,
            update(Callback)
            .where(
                # From "done"; a callback never done from its creation
                # (Maxi, 26.10.2026): nobody calls back after the period.
                case(
                    (Callback.done_by == MIGRATION_CLOSED, Callback.created_at),
                    else_=func.coalesce(Callback.done_at, Callback.created_at),
                )
                < now - timedelta(days=settings.retention_callback_days),
                or_(Callback.phone != "", Callback.summary != ""),
            )
            .values(**CALLBACK_GONE),
        ),
        # For real: the addresses go with it, an order keeps only cleared
        # links (migration 018), and an objection hangs on the number. A row
        # only a draft made goes with the guest details of that draft instead
        # of after 24 months: no order, and no contact since it was written.
        # Both columns take `now()` of the same insert. A contact moves
        # `last_contact_at` only on a row with an order counted or a block
        # (`domain/customers/contact.py`, security re-audit 02.11.2026,
        # evening), so a draft's row keeps this mark through its own line's
        # pickups and callbacks, and through those of the number's owner when
        # a booking from another line wrote it.
        "customers": lambda: _run(
            session,
            delete(Customer).where(
                or_(
                    Customer.last_contact_at
                    < now - timedelta(days=settings.retention_customer_days),
                    and_(
                        Customer.order_count == 0,
                        Customer.last_contact_at == Customer.created_at,
                        Customer.last_contact_at
                        < now - timedelta(days=settings.retention_guest_details_days),
                    ),
                )
            ),
        ),
        "outbox_payloads": lambda: _outbox_payloads(session, now),
        "outbox_rows": lambda: _run(
            session,
            delete(OutboxEvent).where(
                OutboxEvent.created_at
                < now - timedelta(days=settings.retention_outbox_row_days)
            ),
        ),
        "audit_entries": lambda: _run(
            session,
            delete(AuditLog).where(
                AuditLog.at < now - timedelta(days=settings.retention_audit_log_days)
            ),
        ),
        "recordings": lambda: _recordings(session, now),
        "consent_answers": lambda: _consent_answers(
            session, now, settings.retention_consent_log_years
        ),
        "request_details": lambda: _run(
            session,
            update(DataSubjectRequest)
            .where(
                DataSubjectRequest.answered_at
                + func.make_interval(0, settings.retention_request_details_months)
                < now,
                DataSubjectRequest.verification_note.is_not(None),
            )
            .values(verification_note=None),
        ),
        "request_rows": lambda: _request_rows(session, now),
        # The login of the view (#570): a session nobody used for 30 days is
        # over anyway, and a client address is kept only while it may still
        # count towards a wait.
        "gui_sessions": lambda: _run(
            session,
            delete(GuiSession).where(
                GuiSession.last_seen_at <= now - timedelta(days=SESSION_DAYS)
            ),
        ),
        "gui_devices": lambda: _run(
            session,
            delete(GuiDevice).where(
                GuiDevice.last_used_at <= now - timedelta(days=DEVICE_DAYS)
            ),
        ),
        "login_addresses": lambda: _run(
            session,
            delete(GuiLoginFailure).where(
                GuiLoginFailure.last_failed_at <= now - FAILURES_FORGOTTEN,
                or_(
                    GuiLoginFailure.blocked_until.is_(None),
                    GuiLoginFailure.blocked_until <= now,
                ),
            ),
        ),
    }
    counts: dict[str, int] = {}
    failed: list[str] = []
    for name, step in steps.items():
        try:
            with session.begin_nested():
                result = step()
        except Exception as exc:  # noqa: BLE001 - one period must not stop the rest
            failed.append(name)
            log(
                logger,
                logging.ERROR,
                "Retention step failed",
                step=name,
                error=error_text(exc),
            )
            continue
        counts.update(result if isinstance(result, dict) else {name: result})
    if failed:
        session.add_all(
            AuditLog(
                tenant_id=tenant_id,
                at=now,
                actor="retention",
                action=STEP_FAILED,
                entity="retention",
                payload={"steps": failed},
            )
            for tenant_id in session.scalars(select(Tenant.id))
        )
    session.commit()
    log(
        logger,
        logging.INFO,
        "Retention pass",
        **counts,
        **({"failed": failed} if failed else {}),
    )
    return counts


def _run(session: Session, statement: UpdateBase) -> int:
    # An UPDATE or DELETE answers a CursorResult, the one that carries rowcount.
    result = typing.cast(CursorResult[*tuple[Any, ...]], session.execute(statement))
    return result.rowcount


def _allergy_notes(session: Session, now: datetime, days: int) -> int:
    """L13: the night after the order or reservation, collected or not. The
    business day ends at 05:00 in the tenant's time zone (core/time.py).

    ponytail: no lower date bound, so each pass scans the whole order history
    (kept for the tax adviser, L18) and catches up a missed pass; add a bound
    or a partial index on notes not yet stripped if a pass gets slow."""
    changed = 0
    for tenant_id, zone in session.execute(select(Tenant.id, Tenant.timezone)).all():
        day = business_day(now, zone) - timedelta(days=days)
        cutoff = business_day_bounds_utc(day, zone)[0]
        orders = select(Order.id).where(
            Order.tenant_id == tenant_id, cutoff > ORDER_DAY
        )
        changed += _run(
            session,
            update(OrderItem)
            .where(OrderItem.order_id.in_(orders), OrderItem.note.op("~*")(ALLERGY))
            .values(note=None),
        )
        changed += _run(
            session,
            update(Order)
            .where(Order.id.in_(orders), Order.note.op("~*")(ALLERGY))
            .values(note=None),
        )
        tables = select(Reservation.id).where(
            Reservation.tenant_id == tenant_id, Reservation.reserved_for < cutoff
        )
        changed += _run(
            session,
            update(Reservation)
            .where(Reservation.id.in_(tables), Reservation.note.op("~*")(ALLERGY))
            .values(note=None),
        )
        changed += _outbox_allergy_notes(session, tenant_id, orders, tables)
    return changed


def _outbox_allergy_notes(
    session: Session,
    tenant_id: uuid.UUID,
    orders: Select[uuid.UUID],
    tables: Select[uuid.UUID],
) -> int:
    """confirm copies the notes into the outbox payload (`note`, `items[].note`;
    domain/ordering/confirm.py, domain/confirm.py), where they would stay until
    the payload is cut days later (Codex PR #371). The copies of the same
    orders and reservations lose their allergy notes in the same pass; every
    other key stays until its own period. SKIP LOCKED: an event the bridge or
    the dispatcher holds right now is caught by the next pass."""
    events = session.scalars(
        select(OutboxEvent)
        .where(
            OutboxEvent.tenant_id == tenant_id,
            or_(
                OutboxEvent.payload["order_id"].astext.in_(
                    orders.with_only_columns(cast(Order.id, Text))
                ),
                OutboxEvent.payload["reservation_id"].astext.in_(
                    tables.with_only_columns(cast(Reservation.id, Text))
                ),
            ),
            cast(OutboxEvent.payload, Text).op("~*")(ALLERGY),
        )
        .with_for_update(skip_locked=True)
    ).all()
    changed = 0
    for event in events:
        payload = _without_allergy(event.payload)
        if payload != event.payload:
            event.payload = payload
            changed += 1
    session.flush()
    return changed


def _without_allergy(payload: dict[str, Any]) -> dict[str, Any]:
    """The payload with every allergy note set to None, the rest as it was."""

    def clean(note: object) -> object:
        return None if isinstance(note, str) and _ALLERGY_RE.search(note) else note

    out = dict(payload)
    if "note" in out:
        out["note"] = clean(out["note"])
    if isinstance(out.get("items"), list):
        out["items"] = [
            {**item, "note": clean(item["note"])}
            if isinstance(item, dict) and "note" in item
            else item
            for item in out["items"]
        ]
    return out


def _recordings(session: Session, now: datetime) -> int:
    """L2: file and row go for good, 30 days after the start, or now after a
    withdrawal, whose file the line deleted already if it could. A row counts
    only with its file gone: one that cannot be deleted stays and is tried again
    by the next pass, and it must not hold up the others."""
    cutoff = now - timedelta(days=settings.retention_recording_days)
    deleted = 0
    for row in session.scalars(
        select(Recording).where(
            or_(Recording.withdrawn_at.is_not(None), Recording.started_at < cutoff)
        )
    ).all():
        try:
            delete_file(row.file_name)
        except OSError as exc:
            log(
                logger,
                logging.ERROR,
                "Recording not deleted",
                recording=str(row.id),
                error=error_text(exc),
            )
            continue
        session.delete(row)
        deleted += 1
    session.flush()
    return deleted + _files_without_a_row(session, cutoff)


def _files_without_a_row(session: Session, cutoff: datetime) -> int:
    """A file no row names, older than the period by its own time, goes too:
    a restore of last night's dump drops today's rows, never the files, and
    nothing else would ever look at them (#693, L2). A row is committed before
    a byte is recorded, so a file being written always has one."""
    if not recordings.FOLDER.is_dir():
        return 0
    named = set(session.scalars(select(Recording.file_name)))
    deleted = 0
    for path in recordings.FOLDER.iterdir():
        if not path.is_file() or path.name in named:
            continue
        if datetime.fromtimestamp(path.stat().st_mtime, UTC) >= cutoff:
            continue
        try:
            path.unlink()
        except OSError as exc:
            log(
                logger,
                logging.ERROR,
                "Recording file without a row not deleted",
                file=path.name,
                error=error_text(exc),
            )
            continue
        deleted += 1
    return deleted


def _consent_answers(session: Session, now: datetime, years: int) -> int:
    """An answer to a consent question (L13, T-11.1) goes at the end of the
    `years`-th calendar year after the year it was given (Maxi, 26.10.2026):
    on any day of year Y, every answer from before 1 January of Y - years. The
    year is the restaurant's: 00:30 on New Year's Day in Berlin is still the
    old year in UTC."""
    deleted = 0
    for tenant_id, zone in session.execute(select(Tenant.id, Tenant.timezone)).all():
        cutoff = datetime(to_local(now, zone).year - years, 1, 1, tzinfo=tz(zone))
        deleted += _run(
            session,
            delete(ConsentLog).where(
                ConsentLog.tenant_id == tenant_id, ConsentLog.answered_at < cutoff
            ),
        )
    return deleted


def _request_rows(session: Session, now: datetime) -> int:
    """`delete_after` is the last day of the row, on the restaurant's calendar."""
    deleted = 0
    for tenant_id, zone in session.execute(select(Tenant.id, Tenant.timezone)).all():
        deleted += _run(
            session,
            delete(DataSubjectRequest).where(
                DataSubjectRequest.tenant_id == tenant_id,
                DataSubjectRequest.delete_after < to_local(now, zone).date(),
            ),
        )
    return deleted


def _guest_details(session: Session, cutoff: datetime) -> dict[str, int]:
    """Name, phone, notes and the customer link, so the row cannot be traced
    through the customer record (docs/03). `address_id` joins here with T-6.1."""
    old_orders = select(Order.id).where(cutoff > ORDER_DAY)
    item_notes = _run(
        session,
        update(OrderItem)
        .where(OrderItem.order_id.in_(old_orders), OrderItem.note.is_not(None))
        .values(note=None),
    )
    orders = _run(
        session,
        update(Order)
        .where(
            cutoff > ORDER_DAY,
            or_(
                Order.customer_name != "",
                Order.phone != "",
                Order.note.is_not(None),
                Order.customer_id.is_not(None),
                Order.address_id.is_not(None),
            ),
        )
        .values(**ORDER_GONE),
    )
    reservations = _run(
        session,
        update(Reservation)
        .where(
            Reservation.reserved_for < cutoff,
            or_(
                Reservation.guest_name != "",
                Reservation.phone != "",
                Reservation.note.is_not(None),
            ),
        )
        .values(guest_name="", phone="", note=None),
    )
    return {
        "orders": orders,
        "order_item_notes": item_notes,
        "reservations": reservations,
    }


def _outbox_payloads(session: Session, now: datetime) -> int:
    """A sent payload goes RETENTION_OUTBOX_SENT_DAYS after dispatch, any other
    at most RETENTION_OUTBOX_UNSENT_DAYS after it was written. An unsent one is
    marked failed with it: the bridge or n8n must never get a guest-less slip."""
    thin = thin_payload()
    sent = _run(
        session,
        update(OutboxEvent)
        .where(
            OutboxEvent.status == "sent",
            OutboxEvent.sent_at
            < now - timedelta(days=settings.retention_outbox_sent_days),
            OutboxEvent.payload != thin,
        )
        .values(payload=thin),
    )
    days = settings.retention_outbox_unsent_days
    unsent = _run(
        session,
        update(OutboxEvent)
        .where(
            OutboxEvent.status != "sent",
            OutboxEvent.created_at < now - timedelta(days=days),
            # A pending `callback.created` may hold only what thinning keeps
            # (#1158) and still has to leave the queue.
            or_(OutboxEvent.payload != thin, OutboxEvent.status == "pending"),
        )
        .values(
            payload=thin,
            status="failed",
            # A failed event keeps the error it failed with.
            last_error=case(
                (OutboxEvent.status == "pending", UNSENT_EXPIRED.format(days=days)),
                else_=OutboxEvent.last_error,
            ),
        ),
    )
    return sent + unsent


if __name__ == "__main__":
    configure_logging(settings.log_level)
    with SessionLocal() as session:
        purge(session, utcnow())
