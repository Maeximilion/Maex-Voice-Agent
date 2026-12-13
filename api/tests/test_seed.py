"""Seed: Mandant, Live-Schalter, Öffnungszeiten, Kapazität. Idempotent und mandantenfähig."""

import json
from datetime import time

import pytest
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from api.config import settings
from api.models import Capacity, OpeningHours, ServiceConfig, Tenant
from scripts import seed as seed_module
from scripts.seed import seed

ERWARTETE_OEFFNUNGSZEITEN = 6 * 3 * 2  # sechs Tage, drei Services, zwei Fenster
ERWARTETE_KAPAZITAET = 6 * 2


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


def _counts(session: Session, tenant_id) -> dict[str, int | None]:
    return {
        "tenants": session.scalar(select(func.count()).select_from(Tenant)),
        "opening_hours": session.scalar(
            select(func.count())
            .select_from(OpeningHours)
            .where(OpeningHours.tenant_id == tenant_id)
        ),
        "capacity": session.scalar(
            select(func.count())
            .select_from(Capacity)
            .where(Capacity.tenant_id == tenant_id)
        ),
    }


def test_seed_legt_mandant_konfiguration_zeiten_und_kapazitaet_an(session):
    result = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    assert result.tenant_created is True
    tenant = session.get(Tenant, result.tenant_id)
    assert tenant.name == "Testbetrieb" and tenant.timezone == "Europe/Berlin"
    config = session.get(ServiceConfig, result.tenant_id)
    assert config.call_mode == "shadow"
    assert _counts(session, result.tenant_id) == {
        "tenants": 1,
        "opening_hours": ERWARTETE_OEFFNUNGSZEITEN,
        "capacity": ERWARTETE_KAPAZITAET,
    }
    montag = session.scalars(
        select(OpeningHours).where(
            OpeningHours.tenant_id == result.tenant_id, OpeningHours.weekday == 0
        )
    ).all()
    assert montag == []


def test_seed_zweimal_ergibt_denselben_zustand(session):
    erster = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    zweiter = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    assert zweiter.tenant_id == erster.tenant_id
    assert zweiter.tenant_created is False
    assert _counts(session, erster.tenant_id) == {
        "tenants": 1,
        "opening_hours": ERWARTETE_OEFFNUNGSZEITEN,
        "capacity": ERWARTETE_KAPAZITAET,
    }


def test_seed_ueberschreibt_live_schalter_nicht(session):
    result = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    config = session.get(ServiceConfig, result.tenant_id)
    config.call_mode = "primary"
    config.delivery_enabled = False
    config.pickup_wait_standard_minutes = 55
    session.commit()

    seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    session.expire_all()
    config = session.get(ServiceConfig, result.tenant_id)
    assert (
        config.call_mode,
        config.delivery_enabled,
        config.pickup_wait_standard_minutes,
    ) == (
        "primary",
        False,
        55,
    )


def test_seed_keeps_hours_and_capacity_the_owner_edited(session):
    """A re-run on a live tenant must not put the placeholders back over the
    owner's weekly hours and capacity, like the live switch above."""
    result = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    hours = session.scalars(
        select(OpeningHours).where(OpeningHours.tenant_id == result.tenant_id)
    ).first()
    hours.closes_at = time(23, 15)
    hours_id = hours.id
    capacity = session.scalars(
        select(Capacity).where(Capacity.tenant_id == result.tenant_id)
    ).first()
    capacity.max_guests = 7
    capacity_id = capacity.id
    session.commit()

    again = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    session.expire_all()

    assert session.get(OpeningHours, hours_id).closes_at == time(23, 15)
    assert session.get(Capacity, capacity_id).max_guests == 7
    assert (again.opening_hours, again.capacity) == (0, 0)
    assert _counts(session, result.tenant_id) == {
        "tenants": 1,
        "opening_hours": ERWARTETE_OEFFNUNGSZEITEN,
        "capacity": ERWARTETE_KAPAZITAET,
    }


def test_seed_never_puts_placeholders_on_an_existing_tenant_without_rows(session):
    """An existing tenant whose team closed every weekly span has no hours rows; a
    re-run must not open it again on placeholder hours, nor refill its capacity."""
    result = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    for model in (OpeningHours, Capacity):
        session.execute(delete(model).where(model.tenant_id == result.tenant_id))
    session.commit()

    again = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")

    assert (again.opening_hours, again.capacity) == (0, 0)
    counts = _counts(session, result.tenant_id)
    assert (counts["opening_hours"], counts["capacity"]) == (0, 0)


def test_seed_zweiter_mandant_laesst_den_ersten_unberuehrt(session):
    erster = seed(session, tenant_name="Betrieb A", timezone="Europe/Berlin")
    zweiter = seed(session, tenant_name="Betrieb B", timezone="Europe/Vienna")
    assert erster.tenant_id != zweiter.tenant_id
    assert (
        _counts(session, erster.tenant_id)["opening_hours"] == ERWARTETE_OEFFNUNGSZEITEN
    )
    assert _counts(session, zweiter.tenant_id)["tenants"] == 2
    assert session.get(Tenant, zweiter.tenant_id).timezone == "Europe/Vienna"


def test_cli_seedet_und_gibt_json_aus(migrated_db_url, monkeypatch, capsys):
    engine = create_engine(migrated_db_url)
    monkeypatch.setattr(seed_module, "SessionLocal", sessionmaker(bind=engine))
    try:
        assert seed_module.main(["--tenant-name", "CLI-Betrieb"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["tenant_created"] is True
        assert out["opening_hours"] == ERWARTETE_OEFFNUNGSZEITEN
        assert out["capacity"] == ERWARTETE_KAPAZITAET
        with Session(engine) as s:
            assert s.scalar(select(Tenant.name)) == "CLI-Betrieb"
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("setting", "stored"),
    [
        ("example.com/datenschutz", "example.com/datenschutz"),
        ("", None),
        ("   ", None),
    ],
)
def test_seed_writes_the_privacy_notice_address_into_a_new_tenant(
    session, monkeypatch, setting, stored
):
    """From `PRIVACY_NOTICE_ADDRESS`; a blank setting is no address, the column
    refuses a blank text (migration 009)."""
    monkeypatch.setattr(settings, "privacy_notice_address", setting)

    result = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")

    assert session.get(ServiceConfig, result.tenant_id).privacy_notice_address == (
        stored
    )


def test_seed_keeps_an_address_the_restaurant_set(session, monkeypatch):
    result = seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    session.get(ServiceConfig, result.tenant_id).privacy_notice_address = "eigene.de"
    session.commit()
    monkeypatch.setattr(settings, "privacy_notice_address", "andere.de")

    seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    session.expire_all()

    assert session.get(ServiceConfig, result.tenant_id).privacy_notice_address == (
        "eigene.de"
    )
