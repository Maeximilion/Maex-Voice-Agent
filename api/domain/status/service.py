"""get_service_status: Geht gerade etwas, und was? Alles aus der Datenbank, nichts geschätzt."""

import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from api.core.errors import NotFound
from api.core.time import real_time, utcnow
from api.domain.reservations.spoken import WEEKDAYS
from api.domain.status.hours import load_hours, next_opening, open_window_at
from api.domain.status.mode import mode_at
from api.domain.status.waits import current_wait
from api.models import ServiceConfig, Tenant
from api.models.tenants import SERVICES
from api.schemas.status import ServiceStatus

DELIVERY = "delivery"
DINEIN = "dinein"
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
    # The tool serves orders (a table asks check_slot): its close is the end of
    # ordering, dine-in only once no order service takes one (repo audit 13.12.2026).
    ordering = [w for s, w in windows.items() if switched_on.get(s) and w is not None]
    # A close the spring change skips is reported at the jump, where it holds.
    closes_at = (
        real_time(max(closes for _, closes in ordering or active)).astimezone(UTC)
        if is_open
        else None
    )
    # One close per service, for "until when are you open" about that service
    # (#1271); a service that is shut or switched off has none.
    closes = {
        s: real_time(w[1]).astimezone(UTC)
        if (w := windows[s]) is not None and switched_on.get(s, True)
        else None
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
        closes_at=closes_at,
        pickup_closes_at=closes[PICKUP],
        delivery_closes_at=closes[DELIVERY],
        dinein_closes_at=closes[DINEIN],
        pickup_enabled=pickup_open and config.pickup_enabled,
        delivery_enabled=delivery_open and config.delivery_enabled,
        reservations_enabled=config.reservations_enabled,
        pickup_wait_minutes=current_wait(config, PICKUP, now),
        delivery_wait_minutes=current_wait(config, DELIVERY, now),
        call_mode=mode_at(session, tenant, config, now).mode,
        say=say,
    )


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
