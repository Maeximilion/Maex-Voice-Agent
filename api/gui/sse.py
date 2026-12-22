"""Event stream of the operations view (docs/11 §gui, docs/06 §1 rule 5: live, without reloading).

The stream sends no data, only a signal: "something changed in the column
Heute" (`today`), "the header was switched" (`header`), "something changed in
the open callbacks" (`callbacks`), "in the new orders" (`orders`) or "a dish
is out or back again" (`dishes`, T-4.8). The page then fetches the fragment
itself. That keeps the payload small and the presentation in exactly one
place - the Jinja2 template.

Why polling instead of LISTEN/NOTIFY: reservations are not only created in
this process. sim/ writes from the terminal, the dispatcher runs on its own,
later the telephony joins. An in-process channel would never see these
bookings. The query is one row of aggregate on an index (docs/03
ix_reservations_tenant_reserved_for), that carries a handful of tablets.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.core.logging import get_logger
from api.db import SessionLocal
from api.domain.callbacks import open_change_token
from api.domain.menu.sold_out import sold_out_change_token
from api.domain.ordering.board import new_orders_change_token
from api.domain.reservations import today_change_token
from api.domain.status.config import config_change_token

logger = get_logger("api.gui.sse")

POLL_SECONDS = 2.0
# Without a sign of life a reverse proxy closes the stream after one silent
# minute; the browser then reconnects and the GUI flickers (docs/13 §Caddy).
HEARTBEAT_SECONDS = 15.0
# After a drop the browser waits this long before it reconnects.
RETRY_MS = 3000


def _token(session: Session, tenant_id: uuid.UUID, tz_name: str) -> str:
    return today_change_token(session, tenant_id, tz_name)


def _header_token(session: Session, tenant_id: uuid.UUID) -> str:
    return config_change_token(session, tenant_id)


def _callbacks_token(session: Session, tenant_id: uuid.UUID) -> str:
    return open_change_token(session, tenant_id)


def _orders_token(session: Session, tenant_id: uuid.UUID, tz_name: str) -> str:
    return new_orders_change_token(session, tenant_id, tz_name)


def _dishes_token(session: Session, tenant_id: uuid.UUID) -> str:
    return sold_out_change_token(session, tenant_id)


def _tokens(tenant_id: uuid.UUID, tz_name: str) -> dict[str, str]:
    """One fingerprint per area of the page, in the order of the events.

    All in one session: the queries read the same tenant and do not depend on
    each other. A session each would be four checkouts from the pool per tick
    and tablet - with four tablets and a two-second tick six per second, just to
    find out that nothing has changed (review PR #117).
    """
    session = SessionLocal()
    try:
        return {
            "header": _header_token(session, tenant_id),
            "today": _token(session, tenant_id, tz_name),
            "callbacks": _callbacks_token(session, tenant_id),
            "orders": _orders_token(session, tenant_id, tz_name),
            "dishes": _dishes_token(session, tenant_id),
        }
    finally:
        session.close()


async def today_event_stream(
    request: Request,
    tenant_id: uuid.UUID,
    tz_name: str,
    poll_seconds: float = POLL_SECONDS,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
    max_ticks: int | None = None,
) -> AsyncIterator[str]:
    """Server-Sent-Events. `max_ticks` begrenzt die Schleife in Tests."""
    yield f"retry: {RETRY_MS}\n\n"
    last: dict[str, str] = {}
    last_send = time.monotonic()
    # After a dropout the yellow bar is stuck in the browser until an
    # event comes. Without this flag that would only be the next real
    # change - the team would see a disruption that is long over.
    failed = False
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        ticks += 1
        if await request.is_disconnected():
            return
        try:
            tokens = await asyncio.to_thread(_tokens, tenant_id, tz_name)
        except SQLAlchemyError as exc:
            # No abort: the page shows the yellow bar (docs/06 §5) and the
            # next pass takes it away again, without reconnecting.
            logger.warning("Datenbank fuer den Ereignisstrom nicht erreichbar: %s", exc)
            failed = True
            last_send = time.monotonic()
            yield "event: problem\ndata: db\n\n"
        else:
            recovered = failed
            failed = False
            sent = False
            # Send once on connect: whatever was booked or switched during a
            # disconnect is on the tablet at once that way.
            for name, token in tokens.items():
                if token != last.get(name) or recovered:
                    last[name] = token
                    sent = True
                    yield f"event: {name}\ndata: {token}\n\n"
            if sent:
                last_send = time.monotonic()
            elif time.monotonic() - last_send >= heartbeat_seconds:
                last_send = time.monotonic()
                yield ": keepalive\n\n"
        await asyncio.sleep(poll_seconds)
