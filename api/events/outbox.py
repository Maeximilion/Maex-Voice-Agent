"""Write the outbox: the only way out of the domain logic (docs/11 §events).

The entry is created in the same transaction as the business record and is
therefore not committed here: if the record rolls back, the event rolls back
with it.

The rules for success and failed attempt of an event live here too. Two
deliverers use them: the dispatcher towards n8n and the print bridge for the
kitchen ticket (domain/ordering/handover.py). Both should count the same way.
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from api.events.types import ALL as EVENT_TYPES
from api.models import OutboxEvent

# docs/03 §outbox: 5 s, 30 s, 2 min, 10 min, then failed plus alarm.
BACKOFF_SECONDS = (5, 30, 120, 600)
MAX_ATTEMPTS = len(BACKOFF_SECONDS) + 1
LAST_ERROR_MAX = 500


def enqueue(
    session: Session,
    *,
    tenant_id: uuid.UUID,
    event_type: str,
    payload: dict,
) -> OutboxEvent:
    """Stores an event as 'pending'. It is due immediately (default next_attempt_at)."""
    if event_type not in EVENT_TYPES:
        # Programming error, not a domain error: the agent never gets to see this.
        raise ValueError(f"unbekannter Ereignistyp: {event_type}")
    event = OutboxEvent(tenant_id=tenant_id, event_type=event_type, payload=payload)
    session.add(event)
    return event


def mark_sent(event: OutboxEvent, now: datetime, *, count_attempt: bool = True) -> None:
    """Delivered. `count_attempt=False` if the attempt already counted when it was claimed."""
    event.status = "sent"
    event.sent_at = now
    if count_attempt:
        event.attempts += 1
    event.last_error = None


def mark_attempt_failed(
    event: OutboxEvent, error: str, now: datetime, *, count_attempt: bool = True
) -> bool:
    """Book a failed attempt. True means final: `failed`, from here on nobody retries it."""
    if count_attempt:
        event.attempts += 1
    event.last_error = error[:LAST_ERROR_MAX]
    if event.attempts >= MAX_ATTEMPTS:
        event.status = "failed"
        return True
    event.next_attempt_at = now + timedelta(seconds=BACKOFF_SECONDS[event.attempts - 1])
    return False
