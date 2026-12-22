"""Dispatcher: empties the outbox towards n8n (docs/11 §events, docs/03 §outbox).

A process of its own, never in the hot path: `python -m api.jobs.cold_path`
(with the watchdog for the kitchen ticket) or alone
`python -m api.events.dispatcher`. If n8n fails, the record stays booked and
the event waits. Every delivery carries the event id as the idempotency key,
so a repeated delivery attempt does not lead to a second record in n8n.

The kitchen ticket (`order.confirmed`) is not delivered by the dispatcher;
the print bridge in the restaurant fetches it (domain/ordering/handover.py,
T-4.6).
"""

import logging
import signal
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from types import FrameType
from typing import Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.config import settings
from api.core.logging import configure_logging, get_logger, log
from api.db import SessionLocal
from api.events.outbox import (
    BACKOFF_SECONDS,
    MAX_ATTEMPTS,
    mark_attempt_failed,
    mark_sent,
)
from api.events.types import KITCHEN
from api.models import OutboxEvent

logger = get_logger("api.events.dispatcher")

__all__ = ["BACKOFF_SECONDS", "MAX_ATTEMPTS", "dispatch_once", "send_to_n8n"]


class Sender(Protocol):
    """Delivery path. Raises on failure; the return value carries no information."""

    def __call__(self, event: OutboxEvent) -> None: ...


@dataclass
class Result:
    sent: int = 0
    retried: int = 0
    failed: int = 0

    @property
    def handled(self) -> int:
        return self.sent + self.retried + self.failed


def send_to_n8n(event: OutboxEvent, client: httpx.Client | None = None) -> None:
    """Default delivery path: one POST to the n8n webhook, 4xx and 5xx raise."""
    auth = None
    if settings.n8n_basic_auth_user:
        auth = (settings.n8n_basic_auth_user, settings.n8n_basic_auth_password)
    poster = client.post if client is not None else httpx.post
    response = poster(
        settings.n8n_webhook_url,
        json={
            "id": str(event.id),
            "tenant_id": str(event.tenant_id),
            "event_type": event.event_type,
            "payload": event.payload,
        },
        # n8n evaluates the key so as not to process the same record twice.
        headers={"X-Idempotency-Key": str(event.id)},
        auth=auth,
        timeout=settings.n8n_timeout_seconds,
    )
    response.raise_for_status()


def _claim_due(session: Session, now: datetime) -> OutboxEvent | None:
    """Fetch a due event with a row lock.

    SKIP LOCKED instead of waiting: if two dispatchers run, each takes different
    rows instead of blocking each other or sending the same event twice.
    """
    return session.execute(
        select(OutboxEvent)
        .where(
            OutboxEvent.status == "pending",
            OutboxEvent.next_attempt_at <= now,
            OutboxEvent.event_type.not_in(KITCHEN),
        )
        .order_by(OutboxEvent.next_attempt_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).scalar_one_or_none()


def _on_failure(
    event: OutboxEvent, exc: Exception, now: datetime, result: Result
) -> None:
    if mark_attempt_failed(event, f"{type(exc).__name__}: {exc}", now):
        result.failed += 1
        # Alarm: from here on nobody retries this, a human has to step in (docs/02 §Ausfall).
        log(
            logger,
            logging.ERROR,
            "Alarm: Outbox-Ereignis endgueltig fehlgeschlagen",
            event_id=str(event.id),
            event_type=event.event_type,
            attempts=event.attempts,
            last_error=event.last_error,
        )
        return
    result.retried += 1
    log(
        logger,
        logging.WARNING,
        "Zustellung fehlgeschlagen, neuer Versuch geplant",
        event_id=str(event.id),
        event_type=event.event_type,
        attempts=event.attempts,
        next_attempt_at=event.next_attempt_at.isoformat(),
        last_error=event.last_error,
    )


def dispatch_once(
    session: Session,
    send: Sender = send_to_n8n,
    *,
    limit: int | None = None,
    now: datetime | None = None,
) -> Result:
    """Works through up to `limit` due events, each in a transaction of its own."""
    result = Result()
    limit = settings.dispatcher_batch if limit is None else limit
    for _ in range(limit):
        moment = now or datetime.now(UTC)
        event = _claim_due(session, moment)
        if event is None:
            session.commit()
            break
        try:
            send(event)
        except Exception as exc:  # noqa: BLE001 - every delivery error leads to the backoff
            _on_failure(event, exc, moment, result)
        else:
            mark_sent(event, moment)
            result.sent += 1
        # Commit releases the row lock; the next pass sees the new state.
        session.commit()
    return result


def run_forever(send: Sender = send_to_n8n) -> None:
    """Endless loop for container operation. SIGTERM stops after the current event."""
    stop = False

    def _stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log(
        logger,
        logging.INFO,
        "Dispatcher gestartet",
        interval=settings.dispatcher_interval_seconds,
    )
    while not stop:
        session = SessionLocal()
        try:
            result = dispatch_once(session, send)
            if result.handled:
                log(
                    logger,
                    logging.INFO,
                    "Outbox abgearbeitet",
                    sent=result.sent,
                    retried=result.retried,
                    failed=result.failed,
                )
        except Exception as exc:  # noqa: BLE001 - the dispatcher must never die
            session.rollback()
            log(
                logger,
                logging.ERROR,
                "Dispatcher-Durchlauf abgebrochen",
                error=str(exc),
            )
        finally:
            session.close()
        time.sleep(settings.dispatcher_interval_seconds)
    log(logger, logging.INFO, "Dispatcher beendet")


if __name__ == "__main__":
    configure_logging(settings.log_level)
    run_forever()
