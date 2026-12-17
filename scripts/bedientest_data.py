"""Invented data for the operating test (T-3.5), made inside the api container.

    python -m scripts.bedientest_data fill
    python -m scripts.bedientest_data arrive a|e|callback

Run by `scripts/bedientest_fixture.py` through `docker compose exec`; it needs the
project's dependencies, which the host script does not. Each prints one JSON object.
"""

import argparse
import json
import sys
import uuid
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from api.core.time import utcnow
from api.db import SessionLocal
from api.domain.menu.importer import (
    ALIASES_FILE,
    ALLERGENS_FILE,
    MENU_FILE,
    OPTIONS_FILE,
)
from api.models import (
    Order,
    ServiceConfig,
    Tenant,
)
from api.schemas.reservations import TabletReservationRequest
from scripts.fixture_rows import (
    add_call,
    confirmed_pickup,
    confirmed_table,
    import_menu,
    on_slot,
    open_callback,
    open_every_day,
)
from scripts.seed import seed

TENANT = "Bedientest"
WAIT_PICKUP, WAIT_DELIVERY = 25, 50  # protocol section 0, "Reset before every tester"
APPROVAL_ABOVE_CENTS = 100_000  # no invented order waits for approval
RESERVATION_AHEAD = timedelta(minutes=90)

# Dish numbers the protocol refers to. 23 is on no card (task 6), 47 is the replacement
# dish of task 3 (one required group, choice "Nudeln"), 52 is order D (task 12: the
# sauce "Erdnuss" becomes "Kokos"), 15 is order C (a required choice and a note).
MENU = {
    MENU_FILE: (
        "number;name;category;price_eur;description;active\n"
        "7;Wan Tan;Vorspeisen;6,50;;ja\n"
        "8;Bao Buns;Vorspeisen;7,50;;ja\n"
        "11;Pho Bo;Suppen;11,90;;ja\n"
        "13;Misosuppe;Suppen;5,50;;ja\n"
        "15;Gebratener Reis;Hauptgerichte;10,50;;ja\n"
        "23;Frühlingsrollen;Vorspeisen;6,90;;ja\n"
        "47;Ente knusprig;Hauptgerichte;15,50;;ja\n"
        "52;Rotes Curry;Hauptgerichte;12,90;;ja\n"
    ),
    OPTIONS_FILE: (
        "number;group_name;option_name;price_delta_eur;is_default;required\n"
        "15;Fleisch;Huhn;0,00;ja;ja\n"
        "15;Fleisch;Tofu;0,00;nein;ja\n"
        "47;Beilage;Reis;0,00;ja;ja\n"
        "47;Beilage;Nudeln;0,00;nein;ja\n"
        "52;Sauce;Erdnuss;0,00;ja;ja\n"
        "52;Sauce;Kokos;0,00;nein;ja\n"
    ),
    ALLERGENS_FILE: "number;allergen_codes;confirmed_by\n",
    ALIASES_FILE: "number;alias\n",
}


# --- inside the api container: data ---------------------------------------------------


def _tenant_id(session: Session) -> uuid.UUID:
    tenant = session.scalar(select(Tenant).where(Tenant.name == TENANT))
    if tenant is None:
        raise SystemExit(f"no tenant {TENANT!r}: run `up` first")
    return tenant.id


def _call(session: Session, tenant_id: uuid.UUID, now: datetime) -> uuid.UUID:
    call_id = add_call(session, tenant_id, now, external_session_id=uuid.uuid4().hex)
    session.commit()
    return call_id


def _order(
    session: Session,
    tenant_id: uuid.UUID,
    who: str,
    phone: str,
    lines: list[dict[str, Any]],
) -> tuple[uuid.UUID, str]:
    call_id = _call(session, tenant_id, utcnow())
    keys = (uuid.uuid4().hex, uuid.uuid4().hex)
    return confirmed_pickup(session, tenant_id, call_id, who, phone, lines, keys)


def _callback(session: Session, tenant_id: uuid.UUID, summary: str) -> uuid.UUID:
    call_id = _call(session, tenant_id, utcnow())
    return open_callback(
        session, tenant_id, call_id, "+4972155501999", "complaint", summary
    )


def fill(session: Session, now: datetime | None = None) -> dict[str, Any]:
    """The start state of section 0. Refuses a stack that already holds orders, because
    `reset` (a fresh volume) is how the protocol rebuilds, never a patch on top."""
    result = seed(session, tenant_name=TENANT, timezone="Europe/Berlin")
    tenant_id = uuid.UUID(result.tenant_id)
    if session.scalar(select(Order.id).where(Order.tenant_id == tenant_id).limit(1)):
        raise SystemExit("the stack already holds orders: run `reset`")

    # Open every day around the clock, so the run never meets a closed hour (protocol
    # "Open day"); hours and capacity still come from the database, as in operation.
    open_every_day(session, tenant_id, time(0, 0), time(23, 59), max_guests=200)
    session.execute(
        update(ServiceConfig)
        .where(ServiceConfig.tenant_id == tenant_id)
        .values(
            call_mode="primary",
            delivery_enabled=True,
            pickup_wait_standard_minutes=WAIT_PICKUP,
            delivery_wait_standard_minutes=WAIT_DELIVERY,
            pickup_wait_today_minutes=None,
            pickup_wait_today_until=None,
            delivery_wait_today_minutes=None,
            delivery_wait_today_until=None,
            order_approval_above_cents=APPROVAL_ABOVE_CENTS,
            reservation_max_party_size=1000,
        )
    )
    session.commit()

    import_menu(session, tenant_id, MENU)

    a = "+4972155501"
    _, b = _order(session, tenant_id, "Testgast B", a + "02", [{"number": "11"}])
    _, c = _order(
        session,
        tenant_id,
        "Testgast C",
        a + "03",
        [
            {
                "number": "15",
                "options": [{"group": "Fleisch", "name": "Huhn"}],
                "note": "ohne Zwiebeln",
            }
        ],
    )
    _, d = _order(
        session,
        tenant_id,
        "Testgast D",
        a + "04",
        [{"number": "52", "options": [{"group": "Sauce", "name": "Erdnuss"}]}],
    )
    red_id, red = _order(session, tenant_id, "Testgast R", a + "05", [{"number": "7"}])
    # The only red card: the slip "not printed" (the dispatcher is not running, so the
    # sweep that would turn every unclaimed slip red never fires).
    session.execute(
        update(Order).where(Order.id == red_id).values(handover_state="failed")
    )
    session.commit()

    callback_id = _callback(
        session, tenant_id, "Invented complaint: the soup arrived cold."
    )

    zone = ZoneInfo("Europe/Berlin")
    now = now or utcnow()
    at = on_slot(now + RESERVATION_AHEAD)
    if at.astimezone(zone).date() != now.astimezone(zone).date():
        raise SystemExit(
            "too late in the day: the reservation would not fall on today's board"
        )
    confirmed_table(
        session,
        TabletReservationRequest(
            tenant_id=tenant_id,
            idempotency_key=uuid.uuid4().hex,
            guest_name="Testgast Reservierung",
            party_size=4,
            reserved_for=at,
        ),
        now=now,
    )

    return {
        "pickup_codes": {"B": b, "C": c, "D": d, "red": red},
        "dishes": {
            "task 3 replacement": "47 with choice Nudeln",
            "task 12": "52, Erdnuss -> Kokos",
            "task 6 (sold out)": "23",
            "arrival E dish": "13",
        },
        "callback_id": str(callback_id),
        "reservation_at_local": at.astimezone(zone).strftime("%H:%M"),
        "restore_values": {
            "pickup_wait": WAIT_PICKUP,
            "delivery_wait": WAIT_DELIVERY,
            "order_approval_above_cents": APPROVAL_ABOVE_CENTS,
            "order_approval_overdue_minutes": session.scalars(
                select(ServiceConfig.order_approval_overdue_minutes).where(
                    ServiceConfig.tenant_id == tenant_id
                )
            ).one(),
        },
    }


def arrive(session: Session, what: str) -> dict[str, Any]:
    """The live arrivals of protocol section 2a, made while the tester works."""
    tenant_id = _tenant_id(session)
    if what == "callback":
        return {
            "callback_id": str(
                _callback(session, tenant_id, "Invented complaint: wrong dish.")
            )
        }
    number = {"a": "8", "e": "13"}[what]  # E is a dish other than 23
    _, code = _order(
        session,
        tenant_id,
        f"Testgast {what.upper()}",
        "+497215550106",
        [{"number": number}],
    )
    return {"pickup_code": code}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["fill", "arrive"])
    parser.add_argument("what", nargs="?", choices=["a", "e", "callback"])
    args = parser.parse_args(argv)
    if args.command == "arrive" and args.what is None:
        parser.error("arrive needs a, e or callback")
    with SessionLocal() as session:
        out = fill(session) if args.command == "fill" else arrive(session, args.what)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
