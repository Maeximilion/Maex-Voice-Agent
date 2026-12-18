"""get_service_status: Geht gerade etwas, und was? Alles aus der Datenbank, nichts geschätzt."""

import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from api.core.errors import NotFound
from api.core.time import real_time, utcnow
from api.domain.reservations.spoken import WEEKDAYS
from api.domain.status.hours import (
    Window,
    later_windows,
    load_hours,
    next_opening,
    open_window_at,
)
from api.domain.status.mode import mode_at
from api.domain.status.waits import current_wait
from api.models import ServiceConfig, Tenant
from api.models.tenants import SERVICES
from api.schemas.status import ServiceStatus

DELIVERY = "delivery"
PICKUP = "pickup"
SAY_NO_RESERVATIONS = "Reservierungen nehmen wir gerade nicht an."


def service_open_at(
    session: Session, tenant_id: uuid.UUID, at: datetime, zone: ZoneInfo, service: str
) -> bool:
    data = load_hours(session, tenant_id, at.astimezone(zone).date())
    return open_window_at(data, at, service, zone) is not None


def pickup_open(
    session: Session,
    tenant_id: uuid.UUID,
    config: ServiceConfig,
    at: datetime,
    zone: ZoneInfo,
) -> bool:
    """The team's switch and the pickup hours: what `draft_order` takes a pickup
    on, and so all a sentence may offer (#524). `config` has to be fresh."""
    return config.pickup_enabled and service_open_at(
        session, tenant_id, at, zone, PICKUP
    )


def get_service_status(
    session: Session, tenant_id: uuid.UUID, now: datetime | None = None
) -> ServiceStatus:
    tenant = session.get(Tenant, tenant_id)
    config = session.get(ServiceConfig, tenant_id)
    if tenant is None or config is None:
        raise NotFound("Mandant unbekannt oder ohne service_config")

    zone = ZoneInfo(tenant.timezone)
    now = now or utcnow()
    data = load_hours(session, tenant_id, now.astimezone(zone).date())

    # Ein pausierter Service zählt nicht als offen, auch wenn sein Fenster läuft.
    switched_on = {PICKUP: config.pickup_enabled, DELIVERY: config.delivery_enabled}
    enabled = [s for s in SERVICES if switched_on.get(s, True)]
    windows = {s: open_window_at(data, now, s, zone) for s in SERVICES}
    active = [w for w in (windows[s] for s in enabled) if w is not None]
    is_open = bool(active)
    # One close per service (#1271): eating in until 23:00 and ordering until
    # 21:30 are two answers. A closed or switched-off service names none. A close
    # the spring change skips is reported at the jump, where it holds.
    closes = {
        s: real_time(w[1]).astimezone(UTC) if w and switched_on.get(s, True) else None
        for s, w in windows.items()
    }
    # The windows later today (#1278): a lunch close is not the day's. A
    # switched-off service names none, as it names no close.
    reopens = {
        s: _in_utc(later_windows(data, now, s, zone))
        if switched_on.get(s, True)
        else []
        for s in SERVICES
    }
    pickup_open = windows[PICKUP] is not None
    delivery_open = windows[DELIVERY] is not None

    say = None
    if not is_open:
        say = _say_closed(next_opening(data, now, enabled, zone), now, zone)
    else:
        say = _say_paused(
            pickup_open and not config.pickup_enabled,
            delivery_open and not config.delivery_enabled,
            pickup_open and config.pickup_enabled,
            delivery_open and config.delivery_enabled,
        )
    if not config.reservations_enabled:
        say = f"{say} {SAY_NO_RESERVATIONS}" if say else SAY_NO_RESERVATIONS

    return ServiceStatus(
        is_open=is_open,
        closes=closes,
        reopens=reopens,
        pickup_enabled=pickup_open and config.pickup_enabled,
        delivery_enabled=delivery_open and config.delivery_enabled,
        reservations_enabled=config.reservations_enabled,
        pickup_wait_minutes=current_wait(config, PICKUP, now),
        delivery_wait_minutes=current_wait(config, DELIVERY, now),
        call_mode=mode_at(session, tenant, config, now).mode,
        say=say,
    )


def _in_utc(windows: list[Window]) -> list[tuple[datetime, datetime]]:
    """Real UTC bounds. A window the spring change skips whole (02:10 to 02:50)
    opens and closes at the jump: it never opens, so it is left out."""
    real = (
        (real_time(opens).astimezone(UTC), real_time(closes).astimezone(UTC))
        for opens, closes in windows
    )
    return [(opens, closes) for opens, closes in real if opens < closes]


def _say_paused(
    pickup_paused: bool,
    delivery_paused: bool,
    pickup_possible: bool,
    delivery_possible: bool,
) -> str | None:
    """What the team switched off while its hours run, and what is left of it."""
    if pickup_paused and delivery_paused:
        return "Abholung und Lieferung sind gerade pausiert."
    if pickup_paused:
        say = "Abholung ist gerade pausiert."
        return f"{say} Lieferung ist möglich." if delivery_possible else say
    if delivery_paused:
        say = "Lieferung ist gerade pausiert."
        return f"{say} Abholung ist möglich." if pickup_possible else say
    return None


def _say_closed(opening: datetime | None, now: datetime, zone: ZoneInfo) -> str:
    if opening is None:
        return "Wir haben gerade zu."
    local_now = now.astimezone(zone)
    local_open = opening.astimezone(zone)
    days_ahead = (local_open.date() - local_now.date()).days
    if days_ahead == 0:
        when = "heute"
    elif days_ahead == 1:
        when = "morgen"
    else:
        when = f"am {WEEKDAYS[local_open.weekday()]}"
    return f"Wir haben gerade geschlossen. Wir öffnen wieder {when} um {_clock(local_open)}."


def _clock(dt: datetime) -> str:
    return f"{dt.hour} Uhr" if dt.minute == 0 else f"{dt.hour}:{dt.minute:02d} Uhr"
