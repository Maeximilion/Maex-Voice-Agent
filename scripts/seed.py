"""Create the test configuration for a tenant. Usage: python -m scripts.seed [--tenant-name N]

Idempotent: running it twice gives the same state. Tenant and service_config
are only created if they are missing (the live switch belongs to the team, not
to the script); opening hours and capacity are replaced deterministically.

The values are placeholders until the current-state capture (C1) delivers the
real ones. In operation, opening hours and capacity come exclusively from the
database (CLAUDE.md §2).
"""

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from datetime import time

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.config import settings
from api.db import SessionLocal
from api.models import Capacity, OpeningHours, ServiceConfig, Tenant
from api.models.tenants import SERVICES

CLOSED_WEEKDAYS = {0}  # Montag Ruhetag
OPENING_WINDOWS = ((time(11, 30), time(14, 0)), (time(17, 0), time(22, 0)))
CAPACITY_WINDOWS = ((time(11, 30), time(14, 0), 30), (time(17, 0), time(22, 0), 40))
SLOT_MINUTES = 30


@dataclass
class SeedResult:
    tenant_id: str
    tenant_created: bool
    service_config_created: bool
    opening_hours: int
    capacity: int


def seed(session: Session, tenant_name: str, timezone: str) -> SeedResult:
    tenant = session.scalar(select(Tenant).where(Tenant.name == tenant_name))
    tenant_created = tenant is None
    if tenant is None:
        tenant = Tenant(name=tenant_name, timezone=timezone)
        session.add(tenant)
        session.flush()

    config_created = session.get(ServiceConfig, tenant.id) is None
    if config_created:
        session.add(
            ServiceConfig(
                tenant_id=tenant.id,
                call_mode="shadow",
                team_phone=settings.team_phone,
                max_call_seconds=settings.max_call_seconds,
            )
        )

    session.execute(delete(OpeningHours).where(OpeningHours.tenant_id == tenant.id))
    session.execute(delete(Capacity).where(Capacity.tenant_id == tenant.id))
    open_days = [d for d in range(7) if d not in CLOSED_WEEKDAYS]
    hours = [
        OpeningHours(tenant_id=tenant.id, weekday=d, opens_at=o, closes_at=c, service=s)
        for d in open_days
        for s in SERVICES
        for o, c in OPENING_WINDOWS
    ]
    capacity = [
        Capacity(
            tenant_id=tenant.id,
            weekday=d,
            slot_start=start,
            slot_end=end,
            max_guests=guests,
            slot_minutes=SLOT_MINUTES,
        )
        for d in open_days
        for start, end, guests in CAPACITY_WINDOWS
    ]
    session.add_all(hours + capacity)
    session.commit()

    return SeedResult(
        tenant_id=str(tenant.id),
        tenant_created=tenant_created,
        service_config_created=config_created,
        opening_hours=len(hours),
        capacity=len(capacity),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Testkonfiguration für einen Mandanten anlegen"
    )
    parser.add_argument("--tenant-name", default=settings.tenant_name)
    parser.add_argument("--timezone", default=settings.tenant_timezone)
    args = parser.parse_args(argv)

    with SessionLocal() as session:
        result = seed(session, tenant_name=args.tenant_name, timezone=args.timezone)
    print(json.dumps(asdict(result)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
