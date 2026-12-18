"""domain/status: offen, geschlossen, Mitternacht, Sondertag schlägt Wochentag, Sommerzeit."""

import uuid
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from api.core.errors import NotFound
from api.domain.status import get_service_status
from api.models import OpeningHours, ServiceConfig, SpecialDay
from scripts.seed import seed

BERLIN = ZoneInfo("Europe/Berlin")

# Seed: Montag Ruhetag, sonst 11:30-14:00 und 17:00-22:00 (siehe scripts/seed.py).
DIENSTAG = date(2026, 9, 15)
MONTAG = date(2026, 9, 14)


def berlin(day: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=BERLIN)


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    return uuid.UUID(
        seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin").tenant_id
    )


def test_dienstag_abend_ist_offen(session, tenant_id):
    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 18, 30))
    assert status.is_open is True
    ten = berlin(DIENSTAG, 22).astimezone(UTC)
    assert (
        status.closes["dinein"],
        status.closes["pickup"],
        status.closes["delivery"],
    ) == (ten, ten, ten)
    assert status.pickup_enabled is True and status.delivery_enabled is True
    assert (status.pickup_wait_minutes, status.delivery_wait_minutes) == (30, 60)
    assert status.call_mode == "shadow"
    assert status.sold_out == [] and status.say is None


def test_montag_ist_ruhetag_und_say_nennt_die_naechste_oeffnung(session, tenant_id):
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 12))
    assert status.is_open is False and _closes(status) == (None, None, None)
    assert status.pickup_enabled is False and status.delivery_enabled is False
    assert (
        status.say
        == "Wir haben gerade geschlossen. Wir öffnen wieder morgen um 11:30 Uhr."
    )


def test_zwischen_den_fenstern_sagt_heute(session, tenant_id):
    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 15))
    assert status.is_open is False
    assert (
        status.say == "Wir haben gerade geschlossen. Wir öffnen wieder heute um 17 Uhr."
    )


def test_kurz_nach_mitternacht_ist_geschlossen_und_say_nennt_heute(session, tenant_id):
    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 0, 30))
    assert status.is_open is False
    assert (
        status.say
        == "Wir haben gerade geschlossen. Wir öffnen wieder heute um 11:30 Uhr."
    )


def test_fenster_ueber_mitternacht_gilt_am_folgetag(session, tenant_id):
    session.add(
        OpeningHours(
            tenant_id=tenant_id,
            weekday=0,
            opens_at=time(18),
            closes_at=time(1),
            service="pickup",
        )
    )
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 0, 30))
    assert status.is_open is True
    assert status.pickup_enabled is True and status.delivery_enabled is False
    assert status.closes["pickup"] == berlin(DIENSTAG, 1).astimezone(UTC)
    assert status.closes["dinein"] is None and status.closes["delivery"] is None


def test_sondertag_geschlossen_schlaegt_wochentag(session, tenant_id):
    session.add(
        SpecialDay(
            tenant_id=tenant_id, date=DIENSTAG, closed=True, note="Betriebsausflug"
        )
    )
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 18, 30))
    assert status.is_open is False
    assert (
        status.say
        == "Wir haben gerade geschlossen. Wir öffnen wieder morgen um 11:30 Uhr."
    )


def test_sondertag_mit_sonderzeiten_oeffnet_den_ruhetag(session, tenant_id):
    session.add(
        SpecialDay(
            tenant_id=tenant_id,
            date=MONTAG,
            closed=False,
            opens_at=time(12),
            closes_at=time(15),
        )
    )
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 13))
    assert status.is_open is True
    assert status.closes["dinein"] == berlin(MONTAG, 15).astimezone(UTC)
    assert (
        get_service_status(session, tenant_id, now=berlin(MONTAG, 16)).is_open is False
    )


@pytest.mark.parametrize(
    ("day", "utc_offset_hours"),
    [
        (date(2026, 3, 29), 2),
        (date(2026, 10, 25), 1),
    ],  # Sommerzeit beginnt / endet, beide Sonntage
)
def test_sommerzeit_umstellung_rechnet_schliesszeit_in_utc_richtig(
    session, tenant_id, day, utc_offset_hours
):
    status = get_service_status(session, tenant_id, now=berlin(day, 12))
    assert status.is_open is True
    assert status.closes["pickup"] == datetime(
        day.year, day.month, day.day, 14 - utc_offset_hours, tzinfo=UTC
    )


def test_lieferung_pausiert_bleibt_offen_mit_hinweis(session, tenant_id):
    session.get(ServiceConfig, tenant_id).delivery_enabled = False
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 18, 30))
    assert status.is_open is True and status.pickup_enabled is True
    assert status.delivery_enabled is False
    assert status.say == "Lieferung ist gerade pausiert. Abholung ist möglich."


def test_a_paused_pickup_stays_open_and_names_the_delivery(session, tenant_id):
    session.get(ServiceConfig, tenant_id).pickup_enabled = False
    session.commit()

    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 18, 30))

    assert status.is_open is True and status.delivery_enabled is True
    assert status.pickup_enabled is False
    assert status.say == "Abholung ist gerade pausiert. Lieferung ist möglich."


def test_both_services_paused_are_named_together(session, tenant_id):
    config = session.get(ServiceConfig, tenant_id)
    config.pickup_enabled = config.delivery_enabled = False
    session.commit()

    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 18, 30))

    assert status.say == "Abholung und Lieferung sind gerade pausiert."


def test_reservations_off_are_said_and_flagged(session, tenant_id):
    session.get(ServiceConfig, tenant_id).reservations_enabled = False
    session.commit()

    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 18, 30))

    assert status.reservations_enabled is False
    assert status.is_open is True
    assert status.say == "Reservierungen nehmen wir gerade nicht an."


def test_reservations_off_are_said_while_the_restaurant_is_closed(session, tenant_id):
    """A guest can reserve for tomorrow while it is closed: not with the switch off."""
    session.get(ServiceConfig, tenant_id).reservations_enabled = False
    session.commit()

    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 18, 30))

    assert status.say is not None
    assert status.say.startswith("Wir haben gerade geschlossen.")
    assert status.say.endswith("Reservierungen nehmen wir gerade nicht an.")


def test_with_every_switch_on_nothing_is_said(session, tenant_id):
    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 18, 30))

    assert status.reservations_enabled is True and status.say is None


def test_pausierte_lieferung_als_einziger_service_zaehlt_nicht_als_offen(
    session, tenant_id
):
    # Montag ist Ruhetag; nur Lieferung bekommt ein Fenster, und die ist pausiert.
    session.add(
        OpeningHours(
            tenant_id=tenant_id,
            weekday=0,
            opens_at=time(17),
            closes_at=time(22),
            service="delivery",
        )
    )
    session.get(ServiceConfig, tenant_id).delivery_enabled = False
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 18, 30))
    assert status.is_open is False and _closes(status) == (None, None, None)
    assert status.pickup_enabled is False and status.delivery_enabled is False
    assert (
        status.say
        == "Wir haben gerade geschlossen. Wir öffnen wieder morgen um 11:30 Uhr."
    )

    session.get(ServiceConfig, tenant_id).delivery_enabled = True
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 18, 30))
    assert status.is_open is True and status.delivery_enabled is True


def test_pausierte_lieferung_ohne_abholfenster_verspricht_keine_abholung(
    session, tenant_id
):
    session.add_all(
        [
            OpeningHours(
                tenant_id=tenant_id,
                weekday=0,
                opens_at=time(17),
                closes_at=time(22),
                service="delivery",
            ),
            OpeningHours(
                tenant_id=tenant_id,
                weekday=0,
                opens_at=time(17),
                closes_at=time(22),
                service="dinein",
            ),
        ]
    )
    session.get(ServiceConfig, tenant_id).delivery_enabled = False
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 18, 30))
    assert status.is_open is True and status.pickup_enabled is False
    assert status.say == "Lieferung ist gerade pausiert."


def test_unbekannter_mandant_ist_not_found(session, tenant_id):
    with pytest.raises(NotFound):
        get_service_status(session, uuid.uuid4(), now=berlin(DIENSTAG, 18))


def _closes(status):
    return (status.closes["dinein"], status.closes["pickup"], status.closes["delivery"])


def test_each_service_names_its_own_close(session, tenant_id):
    """#1271: dine-in until 23:00, pickup until 21:30, delivery until 22:15.
    One close for all made a guest who asks at 20:00 about eating in hear
    21:30 (the end of ordering), or a pickup guest hear 23:00 before #1255."""
    session.add_all(
        OpeningHours(
            tenant_id=tenant_id,
            weekday=0,
            opens_at=time(17),
            closes_at=closes,
            service=service,
        )
        for service, closes in (
            ("dinein", time(23)),
            ("pickup", time(21, 30)),
            ("delivery", time(22, 15)),
        )
    )
    session.commit()

    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 20))
    assert _closes(status) == (
        berlin(MONTAG, 23).astimezone(UTC),
        berlin(MONTAG, 21, 30).astimezone(UTC),
        berlin(MONTAG, 22, 15).astimezone(UTC),
    )

    # Pickup over, delivery still on: a closed service names no close.
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 22))
    assert status.is_open is True and status.pickup_enabled is False
    assert _closes(status) == (
        berlin(MONTAG, 23).astimezone(UTC),
        None,
        berlin(MONTAG, 22, 15).astimezone(UTC),
    )

    # Only the tables left: open, and no order service names a close.
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 22, 20))
    assert status.is_open is True and status.delivery_enabled is False
    assert _closes(status) == (berlin(MONTAG, 23).astimezone(UTC), None, None)


def test_open_for_orders_while_the_tables_are_closed(session, tenant_id):
    """Review of #1271: dine-in ends at 21:00, pickup runs to 22:00. Open,
    with no dine-in close; tools_v3 sends "bis wann offen" to pickup and
    delivery then, or a guest would hear closed while orders are taken."""
    session.add_all(
        OpeningHours(
            tenant_id=tenant_id,
            weekday=0,
            opens_at=time(17),
            closes_at=closes,
            service=service,
        )
        for service, closes in (("dinein", time(21)), ("pickup", time(22)))
    )
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 21, 30))
    assert status.is_open is True and status.pickup_enabled is True
    assert _closes(status) == (None, berlin(MONTAG, 22).astimezone(UTC), None)


def test_a_switched_off_service_names_no_close(session, tenant_id):
    """Pickup paused by the team while its hours run: no close to promise,
    as `pickup_enabled` is false. Dine-in has no switch."""
    session.get(ServiceConfig, tenant_id).pickup_enabled = False
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(DIENSTAG, 18, 30))
    ten = berlin(DIENSTAG, 22).astimezone(UTC)
    assert _closes(status) == (ten, None, ten)


def _lunch_and_evening(session, tenant_id, services=("dinein", "pickup")):
    session.add_all(
        OpeningHours(
            tenant_id=tenant_id,
            weekday=0,
            opens_at=opens,
            closes_at=closes,
            service=service,
        )
        for service in services
        for opens, closes in ((time(11, 30), time(14)), (time(17), time(22)))
    )
    session.commit()


LUNCH = (berlin(MONTAG, 11, 30).astimezone(UTC), berlin(MONTAG, 14).astimezone(UTC))
EVENING = (berlin(MONTAG, 17).astimezone(UTC), berlin(MONTAG, 22).astimezone(UTC))


def test_a_lunch_close_names_the_evening_window(session, tenant_id):
    """#1278: at 12:00 "Bis wann haben Sie heute offen?" heard only "bis 14
    Uhr". `reopens` names each service's windows later that day."""
    _lunch_and_evening(session, tenant_id)
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 12))
    assert status.closes["dinein"] == berlin(MONTAG, 14).astimezone(UTC)
    assert status.reopens == {"dinein": [EVENING], "pickup": [EVENING], "delivery": []}

    # Between the windows: closed, nothing closes, the evening still comes.
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 15))
    assert status.is_open is False and status.reopens["dinein"] == [EVENING]


def test_before_the_first_window_every_window_of_the_day_is_named(session, tenant_id):
    """Review of #1278: with only the next window, a guest at 10:00 heard
    "von 11:30 bis 14 Uhr" and nothing of the evening."""
    _lunch_and_evening(session, tenant_id)
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 10))
    assert status.reopens["dinein"] == [LUNCH, EVENING]


def test_the_last_window_of_the_day_names_no_later_one(session, tenant_id):
    """In the evening window nothing later today is left: tomorrow's lunch is
    no answer to "heute"."""
    _lunch_and_evening(session, tenant_id)
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 18))
    assert status.reopens == {"dinein": [], "pickup": [], "delivery": []}


def test_a_switched_off_service_names_no_later_window(session, tenant_id):
    """Pickup paused by the team: no evening to promise either."""
    _lunch_and_evening(session, tenant_id)
    session.get(ServiceConfig, tenant_id).pickup_enabled = False
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(MONTAG, 12))
    assert status.reopens["pickup"] == []
    assert status.reopens["dinein"] == [EVENING]


def test_a_window_the_spring_change_skips_whole_is_not_named(session, tenant_id):
    """02:10 to 02:50 on 29.03.2026 never happens: both ends fall on the jump
    to 03:00, and "von 3 bis 3 Uhr" is no window."""
    spring = date(2026, 3, 29)
    session.add(
        SpecialDay(
            tenant_id=tenant_id,
            date=spring,
            closed=False,
            opens_at=time(2, 10),
            closes_at=time(2, 50),
        )
    )
    session.commit()
    status = get_service_status(session, tenant_id, now=berlin(spring, 1))
    assert status.reopens["dinein"] == []
