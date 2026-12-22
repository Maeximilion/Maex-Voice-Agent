"""Live switches of the restaurant: read and write service_config (docs/11 §domain/status).

The header of the operations view (docs/06 §3) switches here: pause the AI
and switch it back on, delivery on and off, change the wait time per service.
Every change writes audit_log with the value before and after, so it can be
looked up later who turned off delivery at 18:05.

Every function locks the row (`FOR UPDATE`). Two tablets tapping
"Wartezeit +15" at the same time give +30 and not twice the same value +15.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.core.errors import InvalidInput, NotFound
from api.models import AuditLog, ServiceConfig

ACTOR_TABLET = "gui:tablet"
ACTION_MODE = "service_config.mode_changed"
ACTION_DELIVERY = "service_config.delivery_changed"
ACTION_WAIT = "service_config.wait_changed"

PAUSED = "paused"
# Where "KI einschalten" returns to when what applied before the pause cannot
# be looked up: the mode in which the AI never picks up itself (docs/03 default).
RESUME_FALLBACK = "shadow"
# Upper limit against endless tapping: the AI never announces more than three hours.
MAX_WAIT_MINUTES = 180
# Lower limit when lowering: the AI promises nothing faster than ten minutes,
# even if someone taps "-15" several times (assumption 26.09.2026, T-3.6).
MIN_WAIT_MINUTES = 10
# Service in the header -> field in service_config.
WAIT_FIELDS = {
    "pickup": "pickup_wait_minutes",
    "delivery": "delivery_wait_minutes",
}


def _locked(session: Session, tenant_id: uuid.UUID) -> ServiceConfig:
    config = session.scalars(
        select(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .with_for_update()
    ).first()
    if config is None:
        raise NotFound(f"service_config fehlt fuer Mandant {tenant_id}")
    return config


def _audit(
    session: Session, config: ServiceConfig, action: str, actor: str, payload: dict
) -> None:
    session.add(
        AuditLog(
            tenant_id=config.tenant_id,
            actor=actor,
            action=action,
            entity="service_config",
            entity_id=config.tenant_id,
            payload=payload,
        )
    )


def _mode_before_pause(session: Session, tenant_id: uuid.UUID) -> str:
    """Last mode before the most recent pause, from audit_log.

    Deliberately without a column of its own: the pause writes `from` into the log
    anyway, a second copy of the same fact in service_config could deviate from it.
    """
    payload = session.scalars(
        select(AuditLog.payload)
        .where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.action == ACTION_MODE,
            AuditLog.payload["to"].astext == PAUSED,
        )
        .order_by(AuditLog.id.desc())
        .limit(1)
    ).first()
    previous = (payload or {}).get("from")
    if not previous or previous == PAUSED:
        return RESUME_FALLBACK
    return previous


def pause_ai(
    session: Session, tenant_id: uuid.UUID, actor: str = ACTOR_TABLET
) -> ServiceConfig:
    """Emergency stop: from the next call on the AI no longer picks up. No prompt."""
    config = _locked(session, tenant_id)
    if config.call_mode != PAUSED:
        _audit(
            session,
            config,
            ACTION_MODE,
            actor,
            {"from": config.call_mode, "to": PAUSED},
        )
        config.call_mode = PAUSED
    # Even without a change: commit releases the lock.
    session.commit()
    return config


def resume_ai(
    session: Session, tenant_id: uuid.UUID, actor: str = ACTOR_TABLET
) -> ServiceConfig:
    """Lifts the pause and restores the mode from before."""
    config = _locked(session, tenant_id)
    if config.call_mode == PAUSED:
        target = _mode_before_pause(session, tenant_id)
        _audit(session, config, ACTION_MODE, actor, {"from": PAUSED, "to": target})
        config.call_mode = target
    session.commit()
    return config


def set_delivery(
    session: Session, tenant_id: uuid.UUID, enabled: bool, actor: str = ACTOR_TABLET
) -> ServiceConfig:
    """Delivery on or off. State instead of toggle: tapped twice it stays off."""
    config = _locked(session, tenant_id)
    if config.delivery_enabled != enabled:
        _audit(
            session,
            config,
            ACTION_DELIVERY,
            actor,
            {"from": config.delivery_enabled, "to": enabled},
        )
        config.delivery_enabled = enabled
    session.commit()
    return config


def change_wait(
    session: Session,
    tenant_id: uuid.UUID,
    service: str,
    minutes: int,
    actor: str = ACTOR_TABLET,
) -> ServiceConfig:
    """Changes the wait time of a service by `minutes`, between lower and upper limit.

    Pickup and delivery separately (T-3.6, docs/06 §3): if only the driver is on
    the road, the pickup time stays as it is. Once at a limit, a further tap
    changes nothing and writes nothing.
    """
    field = WAIT_FIELDS.get(service)
    if field is None:
        raise InvalidInput(f"Unbekannter Service {service!r} fuer die Wartezeit")
    if minutes == 0:
        raise InvalidInput("Wartezeit ändert sich um 0 Minuten nicht")
    config = _locked(session, tenant_id)
    before = getattr(config, field)
    # The limit applies only in the tap direction: if the DB already holds less than
    # the lower limit, "-15" does not make it more (and "+15" above 180 not less).
    if minutes < 0:
        after = max(before + minutes, min(MIN_WAIT_MINUTES, before))
    else:
        after = min(before + minutes, max(MAX_WAIT_MINUTES, before))
    if after != before:
        _audit(
            session,
            config,
            ACTION_WAIT,
            actor,
            {"service": service, "step": minutes, "from": before, "to": after},
        )
        setattr(config, field, after)
    session.commit()
    return config


def config_change_token(session: Session, tenant_id: uuid.UUID) -> str:
    """Fingerprint of the header for the event stream (gui/sse.py).

    The displayed values themselves, not only updated_at: only the ORM sets that
    (onupdate), a raw UPDATE in the database leaves it untouched and the tablets
    would stay on the old state. updated_at stays in, so that a change there and
    back again within one tick also gives a signal.
    """
    row = session.execute(
        select(
            ServiceConfig.call_mode,
            ServiceConfig.delivery_enabled,
            ServiceConfig.pickup_wait_minutes,
            ServiceConfig.delivery_wait_minutes,
            ServiceConfig.updated_at,
        ).where(ServiceConfig.tenant_id == tenant_id)
    ).first()
    if row is None:
        return "-"
    mode, delivery, pickup, delivery_wait, updated = row
    return f"{mode}:{int(delivery)}:{pickup}:{delivery_wait}:{updated.isoformat()}"
