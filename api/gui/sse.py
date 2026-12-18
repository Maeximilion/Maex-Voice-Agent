"""Ereignisstrom der Betriebsansicht (docs/11 §gui, docs/06 §1 Regel 5: live, ohne Nachladen).

Der Strom schickt keine Daten, nur ein Signal: "an der Spalte Heute hat sich etwas
geändert" (`today`), "die Kopfzeile ist umgeschaltet" (`header`), "an den
offenen Rückrufen hat sich etwas geändert" (`callbacks`), "an den neuen
Bestellungen" (`orders`) oder "ein Gericht ist aus oder wieder da" (`dishes`,
T-4.8). Die Seite
holt das Fragment danach selbst. Das hält die Nutzlast klein und die Darstellung
an genau einer Stelle - im Jinja2-Template.

`holidays` says that the open holiday suggestions moved (#207), `prices` that
the open price differences of the register did (T-4.9).

Warum abfragen statt LISTEN/NOTIFY: Reservierungen entstehen nicht nur in diesem
Prozess. sim/ schreibt aus dem Terminal, der Dispatcher läuft eigenständig, später
kommt die Telefonie dazu. Ein prozessinterner Kanal würde diese Buchungen nie
sehen. Die Abfrage ist eine Zeile Aggregat auf einem Index (docs/03
ix_reservations_tenant_reserved_for), das trägt eine Handvoll Tablets.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from api.core.logging import get_logger
from api.core.time import business_day, to_local, utcnow
from api.db import SessionLocal
from api.domain.callbacks import open_change_token
from api.domain.menu import price_check
from api.domain.menu.sold_out import sold_out_change_token
from api.domain.ordering.board import new_orders_change_token
from api.domain.reservations import today_change_token
from api.domain.status.config import config_change_token
from api.domain.status.holidays import suggestions_change_token
from api.domain.status.staff_changes import cards_change_token
from api.models import GuiSession

logger = get_logger("api.gui.sse")

POLL_SECONDS = 2.0
# Ohne Lebenszeichen schliesst ein Reverse-Proxy den Strom nach einer stillen
# Minute; der Browser verbindet dann neu und die GUI blinkt (docs/13 §Caddy).
HEARTBEAT_SECONDS = 15.0
# Der Browser wartet nach einem Abbruch so lange, bevor er neu verbindet.
RETRY_MS = 3000


def _token(session: Session, tenant_id: uuid.UUID, tz_name: str) -> str:
    return today_change_token(session, tenant_id, tz_name)


def _header_token(session: Session, tenant_id: uuid.UUID) -> str:
    return config_change_token(session, tenant_id)


def _callbacks_token(session: Session, tenant_id: uuid.UUID, tz_name: str) -> str:
    # With the local date: at midnight a card's time gains its date
    # (`router._when`), so the column is drawn again then (#926).
    today = to_local(utcnow(), tz_name).date()
    return f"{open_change_token(session, tenant_id)}:{today}"


def _orders_token(session: Session, tenant_id: uuid.UUID, tz_name: str) -> str:
    return new_orders_change_token(session, tenant_id, tz_name)


def _dishes_token(session: Session, tenant_id: uuid.UUID) -> str:
    return sold_out_change_token(session, tenant_id)


def _holidays_token(session: Session, tenant_id: uuid.UUID, tz_name: str) -> str:
    return suggestions_change_token(session, tenant_id, business_day(tz_name=tz_name))


def _checks_token(session: Session, tenant_id: uuid.UUID, tz_name: str) -> str:
    return cards_change_token(
        session, tenant_id, business_day(tz_name=tz_name), tz_name
    )


def _prices_token(session: Session, tenant_id: uuid.UUID) -> str:
    return price_check.change_token(session, tenant_id)


def _signed_in(session: Session, session_id: uuid.UUID) -> bool:
    return session.get(GuiSession, session_id) is not None


def _tokens(
    tenant_id: uuid.UUID, tz_name: str, session_id: uuid.UUID | None = None
) -> dict[str, str] | None:
    """Ein Fingerabdruck je Bereich der Seite, in der Reihenfolge der Ereignisse.

    Alle in einer Sitzung: die Abfragen lesen denselben Mandanten und
    haengen nicht voneinander ab. Je eine eigene Sitzung waeren vier Entnahmen
    aus dem Pool je Takt und Tablet - bei vier Tablets und zwei Sekunden Takt
    sechs pro Sekunde, nur um festzustellen, dass sich nichts geaendert hat
    (Review PR #117).

    None when the device's session has ended meanwhile (signed out at
    /gui/geraete, #597): its stream must not go on.
    """
    session = SessionLocal()
    try:
        if session_id is not None and not _signed_in(session, session_id):
            return None
        return {
            "header": _header_token(session, tenant_id),
            "today": _token(session, tenant_id, tz_name),
            "callbacks": _callbacks_token(session, tenant_id, tz_name),
            "orders": _orders_token(session, tenant_id, tz_name),
            "dishes": _dishes_token(session, tenant_id),
            "holidays": _holidays_token(session, tenant_id, tz_name),
            "prices": _prices_token(session, tenant_id),
            "checks": _checks_token(session, tenant_id, tz_name),
        }
    finally:
        session.close()


async def today_event_stream(
    request: Request,
    tenant_id: uuid.UUID,
    tz_name: str,
    session_id: uuid.UUID | None = None,
    poll_seconds: float = POLL_SECONDS,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
    max_ticks: int | None = None,
) -> AsyncIterator[str]:
    """Server-Sent-Events. `max_ticks` begrenzt die Schleife in Tests."""
    yield f"retry: {RETRY_MS}\n\n"
    last: dict[str, str] = {}
    last_send = time.monotonic()
    # Nach einem Aussetzer haengt die gelbe Leiste im Browser fest, bis ein
    # Ereignis kommt. Ohne dieses Merkmal waere das erst die naechste echte
    # Aenderung - der Betrieb saehe eine Stoerung, die laengst vorbei ist.
    failed = False
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        ticks += 1
        if await request.is_disconnected():
            return
        try:
            tokens = await asyncio.to_thread(_tokens, tenant_id, tz_name, session_id)
        except SQLAlchemyError as exc:
            # Kein Abbruch: die Seite zeigt die gelbe Leiste (docs/06 §5) und der
            # naechste Durchlauf holt sie wieder weg, ohne Neuverbindung.
            logger.warning("Datenbank fuer den Ereignisstrom nicht erreichbar: %s", exc)
            failed = True
            last_send = time.monotonic()
            yield "event: problem\ndata: db\n\n"
        else:
            if tokens is None:
                return
            recovered = failed
            failed = False
            sent = False
            # Beim Verbinden einmal senden: was waehrend einer Trennung
            # gebucht oder umgeschaltet wurde, ist damit sofort auf dem Tablet.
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
