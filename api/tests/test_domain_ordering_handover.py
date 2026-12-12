"""Kuechenbon ueber die Druckbruecke: abholen, Rueckmeldung, Revision, Waechter (T-4.6)."""

import threading
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session

from api.config import settings
from api.core.errors import NotFound
from api.db import get_db
from api.domain.ordering.board import resend_order
from api.domain.ordering.correction import RowEdit
from api.domain.ordering.handover import (
    LEASE_SECONDS,
    PICKUP_TIMEOUT_SECONDS,
    ack_ticket,
    claim_tickets,
    sweep,
)
from api.events.dispatcher import MAX_ATTEMPTS, dispatch_once
from api.events.types import ORDER_CONFIRMED, ORDER_HANDOVER_FAILED
from api.main import app
from api.models import AuditLog, Order, OrderItem, OutboxEvent
from api.tests.conftest import LATENZ_RUNDEN, p95_ms
from api.tests.test_domain_confirm_order import _confirm, _draft, _mode
from api.tests.test_domain_draft_order import _call, _tenant
from api.tests.test_domain_ordering_correction import _fix
from api.tests.test_events_dispatcher import FakeN8n
from printbridge import escpos


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    tid = _tenant(session, "Testbetrieb")
    _mode(session, tid, "primary")
    return tid


@pytest.fixture
def order_id(session, tenant_id) -> uuid.UUID:
    call_id = _call(session, tenant_id)
    oid = _draft(session, tenant_id, call_id)
    _confirm(session, tenant_id, call_id, oid)
    return oid


def _now(seconds: float = 1) -> datetime:
    # next_attempt_at kommt aus der echten Uhr der Datenbank (Server-Default).
    return datetime.now(UTC) + timedelta(seconds=seconds)


def _order(session, order_id) -> Order:
    return session.scalars(
        select(Order)
        .where(Order.id == order_id)
        .execution_options(populate_existing=True)
    ).one()


def _events(session, order_id, event_type=ORDER_CONFIRMED) -> list[OutboxEvent]:
    return list(
        session.scalars(
            select(OutboxEvent)
            .where(
                OutboxEvent.event_type == event_type,
                OutboxEvent.payload["order_id"].astext == str(order_id),
            )
            .order_by(
                OutboxEvent.payload["revision"].as_integer(), OutboxEvent.created_at
            )
            .execution_options(populate_existing=True)
        )
    )


def _fix_quantity(session, tenant_id, order_id):
    row = session.scalars(
        select(OrderItem).where(OrderItem.order_id == order_id)
    ).first()
    return _fix(session, tenant_id, order_id, rows=(RowEdit(row.id, row.quantity + 1),))


# --- Normalfall -------------------------------------------------------------------


def test_bon_abholen_drucken_melden(session, tenant_id, order_id):
    assert _order(session, order_id).handover_state == "pending"
    tickets = claim_tickets(session, tenant_id, _now())
    assert len(tickets) == 1
    ticket = tickets[0]
    assert ticket["attempt"] == 1
    assert ticket["ticket"]["order_id"] == str(order_id)
    assert ticket["ticket"]["revision"] == 0
    # Ausgeliehen: kein zweites Abholen, solange die Bruecke druckt.
    assert claim_tickets(session, tenant_id, _now()) == []

    assert (
        ack_ticket(session, tenant_id, uuid.UUID(ticket["id"]), True, _now()) == "sent"
    )
    assert _order(session, order_id).handover_state == "sent"
    [event] = _events(session, order_id)
    assert (event.status, event.attempts, event.last_error) == ("sent", 1, None)
    # Wiederholte Rueckmeldung (Netz weg nach dem Druck) aendert nichts.
    again = ack_ticket(session, tenant_id, event.id, False, _now(), "zu spaet")
    assert again == "sent"
    assert _order(session, order_id).handover_state == "sent"


@pytest.mark.parametrize("kind", ["pickup", "delivery", "cancelled"])
def test_claim_answer_carries_only_what_the_slip_prints(
    session, tenant_id, order_id, kind
):
    # Security audits of 02.11.2026: a stolen kitchen token reads nothing the
    # slip does not print, so no phone number and no unit price; a cancellation
    # note also no address and no guest's note.
    [event] = _events(session, order_id)
    payload = {
        **event.payload,
        "note": "Allergie: Erdnuesse",
        "items": [
            {**item, "note": "ohne Koriander"} for item in event.payload["items"]
        ],
    }
    if kind != "pickup":
        payload |= {
            "type": "delivery",
            "address": {
                "street": "Hauptstr.",
                "house_number": "5",
                "postal_code": "76133",
                "city": "Karlsruhe",
                "floor_note": "3. OG",
            },
            "items_total_cents": 2000,
            "delivery_fee_cents": 300,
            "total_cents": 2300,
        }
    if kind == "cancelled":
        payload |= {"revision": 1, "correction_reason": "cancelled"}
    event.payload = payload
    session.commit()
    [claimed] = claim_tickets(session, tenant_id, _now())
    ticket = claimed["ticket"]

    assert payload["phone"]  # the outbox event keeps it for n8n
    assert "phone" not in ticket
    assert "call_id" not in ticket
    assert all("unit_price_cents" not in item for item in ticket["items"])
    if kind == "cancelled":
        assert "address" not in ticket
        assert "note" not in ticket
        assert all("note" not in item for item in ticket["items"])
    else:
        assert ticket["note"] == payload["note"]
        assert ticket["items"][0]["note"] == "ohne Koriander"
        assert ticket["address"] == payload["address"]
    # The slip comes out byte for byte as from the whole event.
    times = {"ready_time": claimed["ready_time"], "print_time": claimed["print_time"]}
    assert escpos.render({**claimed["ticket"], **times}) == escpos.render(
        {**payload, **times}
    )


def test_dispatcher_laesst_den_bon_der_bruecke(session, tenant_id, order_id):
    n8n = FakeN8n()
    dispatch_once(session, n8n, now=_now())
    assert n8n.received == []
    [event] = _events(session, order_id)
    assert (event.status, event.attempts) == ("pending", 0)


# --- Fehler und Wiederholung ------------------------------------------------------


def test_druckfehler_macht_die_karte_sofort_rot_und_heilt(session, tenant_id, order_id):
    [ticket] = claim_tickets(session, tenant_id, _now())
    event_id = uuid.UUID(ticket["id"])
    status = ack_ticket(session, tenant_id, event_id, False, _now(), "Drucker offline")
    assert status == "pending"
    assert _order(session, order_id).handover_state == "failed"
    [alarm] = _events(session, order_id, ORDER_HANDOVER_FAILED)
    assert alarm.payload["reason"] == "Drucker offline"
    [event] = _events(session, order_id)
    assert event.last_error == "Drucker offline"

    # Backoff: erst nach 5 s wieder faellig, dann klappt der Druck.
    assert claim_tickets(session, tenant_id, _now(1)) == []
    [retry] = claim_tickets(session, tenant_id, _now(6))
    assert (retry["id"], retry["attempt"]) == (ticket["id"], 2)
    ack_ticket(session, tenant_id, event_id, True, _now(6))
    assert _order(session, order_id).handover_state == "sent"
    # Nur ein Alarm fuer den einen Wechsel auf rot.
    assert len(_events(session, order_id, ORDER_HANDOVER_FAILED)) == 1


def test_ohne_rueckmeldung_nach_der_leihfrist_wieder_faellig(
    session, tenant_id, order_id
):
    [first] = claim_tickets(session, tenant_id, _now())
    assert claim_tickets(session, tenant_id, _now(LEASE_SECONDS - 5)) == []
    [again] = claim_tickets(session, tenant_id, _now(LEASE_SECONDS + 2))
    assert (again["id"], again["attempt"]) == (first["id"], 2)


def test_letzter_fehlversuch_ist_endgueltig(session, tenant_id, order_id):
    [ticket] = claim_tickets(session, tenant_id, _now())
    event_id = uuid.UUID(ticket["id"])
    session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == event_id)
        .values(attempts=MAX_ATTEMPTS)
    )
    session.commit()
    assert (
        ack_ticket(session, tenant_id, event_id, False, _now(), "Papier leer")
        == "failed"
    )
    assert _order(session, order_id).handover_state == "failed"


# --- KORREKTUR when the bridge may hold a slip (repo audit 27.10.2026, finding 3) --


def test_correction_after_a_lost_ack_says_korrektur(session, tenant_id, order_id):
    """The bridge prints, then the network drops before its ack; the watchdog
    turns the card red. The slip is on paper, so the corrected one replaces
    it: without "KORREKTUR" the order would be typed into the register twice."""
    claim_tickets(session, tenant_id, _now())
    assert sweep(session, _now(LEASE_SECONDS + PICKUP_TIMEOUT_SECONDS + 2)) == 1
    assert _order(session, order_id).handover_state == "failed"

    _fix_quantity(session, tenant_id, order_id)

    _old, new = _events(session, order_id)
    assert new.payload["correction_reason"] == "wrong_quantity"


def test_correction_after_a_reported_print_error_is_a_first_slip(
    session, tenant_id, order_id
):
    [ticket] = claim_tickets(session, tenant_id, _now())
    ack_ticket(
        session, tenant_id, uuid.UUID(ticket["id"]), False, _now(), "Papier leer"
    )

    _fix_quantity(session, tenant_id, order_id)

    _old, new = _events(session, order_id)
    assert new.payload["correction_reason"] is None


def test_correction_after_an_older_printed_slip_says_korrektur(
    session, tenant_id, order_id
):
    """The first slip printed, the corrected one failed with a print error:
    the card is red, but the first slip is still at the register."""
    [first] = claim_tickets(session, tenant_id, _now())
    ack_ticket(session, tenant_id, uuid.UUID(first["id"]), True, _now())
    _fix_quantity(session, tenant_id, order_id)
    [second] = claim_tickets(session, tenant_id, _now())
    ack_ticket(
        session, tenant_id, uuid.UUID(second["id"]), False, _now(), "Papier leer"
    )
    assert _order(session, order_id).handover_state == "failed"

    _fix_quantity(session, tenant_id, order_id)

    *_, newest = _events(session, order_id)
    assert newest.payload["revision"] == 2
    assert newest.payload["correction_reason"] == "wrong_quantity"


def test_resending_a_corrected_slip_keeps_korrektur(session, tenant_id, order_id):
    """ "Nochmal senden" on the red card of a corrected order: the first slip
    is at the register, so the resent one still replaces it."""
    [first] = claim_tickets(session, tenant_id, _now())
    ack_ticket(session, tenant_id, uuid.UUID(first["id"]), True, _now())
    _fix_quantity(session, tenant_id, order_id)
    [second] = claim_tickets(session, tenant_id, _now())
    ack_ticket(
        session, tenant_id, uuid.UUID(second["id"]), False, _now(), "Papier leer"
    )

    resend_order(session, tenant_id, order_id)

    # Two slips of revision 1: the failed one and the resent one.
    (resent,) = [
        e
        for e in _events(session, order_id)
        if e.payload["revision"] == 1 and e.id != uuid.UUID(second["id"])
    ]
    assert resent.payload["correction_reason"] == "wrong_quantity"


def test_a_pickup_clears_the_error_of_the_attempt_before(session, tenant_id, order_id):
    """`last_error` is the answer to the latest pickup: none yet means the
    bridge may have printed it."""
    [ticket] = claim_tickets(session, tenant_id, _now())
    ack_ticket(
        session, tenant_id, uuid.UUID(ticket["id"]), False, _now(), "Papier leer"
    )

    claim_tickets(session, tenant_id, _now(6))

    [event] = _events(session, order_id)
    assert (event.attempts, event.last_error) == (2, None)


# --- Revision: nie ein ueberholter Stand ----------------------------------------


def test_ueberholter_bon_wird_nicht_mehr_ausgeliefert(session, tenant_id, order_id):
    [first] = claim_tickets(session, tenant_id, _now())
    # Die Kueche hat Revision 0 nie bestaetigt, das Team korrigiert.
    _fix_quantity(session, tenant_id, order_id)
    old, new = _events(session, order_id)
    assert (old.payload["revision"], new.payload["revision"]) == (0, 1)

    tickets = claim_tickets(session, tenant_id, _now(LEASE_SECONDS + 2))
    assert [t["ticket"]["revision"] for t in tickets] == [1]
    old, new = _events(session, order_id)
    assert old.status == "sent"
    assert old.last_error is not None
    assert "ueberholt von Revision 1" in old.last_error
    assert first["id"] == str(old.id)


def test_fehler_des_alten_bons_faerbt_die_karte_nicht(session, tenant_id, order_id):
    [first] = claim_tickets(session, tenant_id, _now())
    _fix_quantity(session, tenant_id, order_id)
    [second] = claim_tickets(session, tenant_id, _now())
    assert second["ticket"]["revision"] == 1
    ack_ticket(session, tenant_id, uuid.UUID(second["id"]), True, _now())
    assert _order(session, order_id).handover_state == "sent"

    ack_ticket(session, tenant_id, uuid.UUID(first["id"]), False, _now(), "Timeout")
    assert _order(session, order_id).handover_state == "sent"
    assert _events(session, order_id, ORDER_HANDOVER_FAILED) == []


# --- Waechter: Bruecke aus, Netz weg ----------------------------------------------


def test_unabgeholter_bon_macht_die_karte_rot(session, tenant_id, order_id):
    assert sweep(session, _now(PICKUP_TIMEOUT_SECONDS - 5)) == 0
    assert _order(session, order_id).handover_state == "pending"

    assert sweep(session, _now(PICKUP_TIMEOUT_SECONDS + 2)) == 1
    assert _order(session, order_id).handover_state == "failed"
    [alarm] = _events(session, order_id, ORDER_HANDOVER_FAILED)
    assert alarm.payload["reason"] == "Druckbruecke hat den Bon nicht abgeholt"
    # Zweiter Durchlauf: kein zweiter Alarm.
    assert sweep(session, _now(PICKUP_TIMEOUT_SECONDS + 10)) == 0
    assert len(_events(session, order_id, ORDER_HANDOVER_FAILED)) == 1

    # Die Bruecke kommt zurueck: der Bon wartet noch und wird gedruckt.
    [ticket] = claim_tickets(session, tenant_id, _now())
    ack_ticket(session, tenant_id, uuid.UUID(ticket["id"]), True, _now())
    assert _order(session, order_id).handover_state == "sent"


def test_nochmal_senden_bei_unabgeholtem_bon_ohne_zweiten_bon(
    session, tenant_id, order_id
):
    sweep(session, _now(PICKUP_TIMEOUT_SECONDS + 2))
    resend_order(session, tenant_id, order_id)
    assert _order(session, order_id).handover_state == "pending"
    [event] = _events(session, order_id)
    assert (event.status, event.attempts) == ("pending", 0)


def test_waechter_beendet_bon_ohne_versuche(session, tenant_id, order_id):
    [ticket] = claim_tickets(session, tenant_id, _now())
    session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == uuid.UUID(ticket["id"]))
        .values(attempts=MAX_ATTEMPTS)
    )
    session.commit()
    # Nach Leihfrist plus Frist: niemand holt ihn mehr ab.
    later = _now(LEASE_SECONDS + PICKUP_TIMEOUT_SECONDS + 2)
    assert claim_tickets(session, tenant_id, later) == []
    sweep(session, later)
    [event] = _events(session, order_id)
    assert event.status == "failed"
    assert _order(session, order_id).handover_state == "failed"


# --- Mandanten und HTTP -----------------------------------------------------------


def test_fremder_mandant_sieht_keinen_bon(session, tenant_id, order_id):
    other = _tenant(session, "Anderer Betrieb")
    assert claim_tickets(session, other, _now()) == []
    [ticket] = claim_tickets(session, tenant_id, _now())
    with pytest.raises(NotFound):
        ack_ticket(session, other, uuid.UUID(ticket["id"]), True, _now())


@pytest.fixture
def http(migrated_db_url, monkeypatch, tenant_id):
    engine = create_engine(migrated_db_url)

    def override_get_db():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(settings, "kitchen_bridge_token", "bruecke-geheim")
    monkeypatch.setattr(settings, "kitchen_bridge_tenant_id", str(tenant_id))
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_http_token_und_huelle(http, session, tenant_id, order_id, monkeypatch):
    body = {"tenant_id": str(tenant_id)}
    agent = {"Authorization": f"Bearer {settings.agent_api_token}"}
    assert http.post("/v1/kitchen/claim", json=body, headers=agent).status_code == 401
    auth = {"Authorization": "Bearer bruecke-geheim"}

    # Over HTTP the server reads its own clock, no test can hand it _now():
    # where the wall clock was set back since the confirm, the ticket would
    # not be due yet (Setup.make_due in test_printbridge.py).
    session.execute(update(OutboxEvent).values(next_attempt_at=_now(-60)))
    session.commit()
    response = http.post("/v1/kitchen/claim", json=body, headers=auth)
    assert response.status_code == 200
    [ticket] = response.json()["data"]["tickets"]
    ack = http.post(
        "/v1/kitchen/ack",
        json={**body, "event_id": ticket["id"], "ok": True},
        headers=auth,
    )
    assert ack.json()["data"] == {"status": "sent"}
    unknown = http.post(
        "/v1/kitchen/ack",
        json={**body, "event_id": str(uuid.uuid4()), "ok": True},
        headers=auth,
    )
    # Huelle wie bei den Tools: Fehler als ok=false mit Code (docs/04 §1).
    assert unknown.json()["ok"] is False
    assert unknown.json()["error"]["code"] == "not_found"

    # Ohne Betrieb zum Token ist der Eingang zu, auch mit richtigem Token.
    monkeypatch.setattr(settings, "kitchen_bridge_tenant_id", "")
    assert http.post("/v1/kitchen/claim", json=body, headers=auth).status_code == 401
    # Ohne gesetztes Token ist der Eingang zu, auch fuer "Bearer ".
    monkeypatch.setattr(settings, "kitchen_bridge_tenant_id", str(tenant_id))
    monkeypatch.setattr(settings, "kitchen_bridge_token", "")
    empty = {"Authorization": "Bearer "}
    assert http.post("/v1/kitchen/claim", json=body, headers=empty).status_code == 401


@pytest.mark.latency
def test_http_abholen_unter_300_ms(http, tenant_id):
    auth = {"Authorization": "Bearer bruecke-geheim"}
    body = {"tenant_id": str(tenant_id)}
    ms = p95_ms(
        lambda: http.post("/v1/kitchen/claim", json=body, headers=auth),
        rounds=LATENZ_RUNDEN,
    )
    print(f"p95 /v1/kitchen/claim: {ms:.1f} ms")
    assert ms < 300


# --- Befunde aus dem eigenen Review ------------------------------------------------


def test_uhrzeiten_in_ortszeit_des_betriebs(session, tenant_id, order_id):
    # Die Bruecke kann auf einem Rechner mit UTC laufen: der Server rechnet um.
    now = _now()
    [ticket] = claim_tickets(session, tenant_id, now)
    berlin = ZoneInfo("Europe/Berlin")
    assert ticket["print_time"] == now.astimezone(berlin).strftime("%H:%M")
    ready = datetime.fromisoformat(ticket["ticket"]["ready_at"])
    assert ticket["ready_time"] == ready.astimezone(berlin).strftime("%H:%M")


def test_jeder_wechsel_der_karte_steht_im_audit_log(session, tenant_id, order_id):
    [ticket] = claim_tickets(session, tenant_id, _now())
    event_id = uuid.UUID(ticket["id"])
    ack_ticket(session, tenant_id, event_id, False, _now(), "Papier leer")
    [retry] = claim_tickets(session, tenant_id, _now(6))
    ack_ticket(session, tenant_id, uuid.UUID(retry["id"]), True, _now(6))
    rows = session.scalars(
        select(AuditLog)
        .where(AuditLog.entity_id == order_id, AuditLog.actor == "system")
        .order_by(AuditLog.id)
    ).all()
    assert [r.action for r in rows] == ["order.handover_failed", "order.handover_sent"]
    assert rows[0].payload["reason"] == "Papier leer"
    assert "Müller" not in str([r.payload for r in rows])


def test_ueberholter_bon_ohne_versuche_ist_kein_alarm(
    session, tenant_id, order_id, caplog
):
    [first] = claim_tickets(session, tenant_id, _now())
    session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.id == uuid.UUID(first["id"]))
        .values(attempts=MAX_ATTEMPTS)
    )
    session.commit()
    _fix_quantity(session, tenant_id, order_id)
    [second] = claim_tickets(session, tenant_id, _now())
    ack_ticket(session, tenant_id, uuid.UUID(second["id"]), True, _now())

    caplog.clear()
    sweep(session, _now(LEASE_SECONDS + PICKUP_TIMEOUT_SECONDS + 2))
    old, _new = _events(session, order_id)
    assert old.status == "sent"
    assert old.last_error is not None
    assert "ueberholt von Revision 1" in old.last_error
    assert _order(session, order_id).handover_state == "sent"
    assert "Alarm" not in caplog.text


def test_token_nur_fuer_den_eigenen_betrieb(http, tenant_id):
    auth = {"Authorization": "Bearer bruecke-geheim"}
    own = http.post(
        "/v1/kitchen/claim", json={"tenant_id": str(tenant_id)}, headers=auth
    )
    assert own.status_code == 200
    other = http.post(
        "/v1/kitchen/claim", json={"tenant_id": str(uuid.uuid4())}, headers=auth
    )
    assert other.status_code == 401
    ack = http.post(
        "/v1/kitchen/ack",
        json={
            "tenant_id": str(uuid.uuid4()),
            "event_id": str(uuid.uuid4()),
            "ok": True,
        },
        headers=auth,
    )
    assert ack.status_code == 401


# --- Befunde aus dem Codex-Review PR #143 --------------------------------------------


def test_rueckmeldung_waehrend_einer_korrektur_meldet_nicht_gesendet(
    migrated_db_url, session, tenant_id, order_id
):
    """Die Korrektur haelt die Sperre der Bestellung, als die Rueckmeldung fuer
    Revision 0 eintrifft. Danach ist Revision 1 die aktuelle: die Karte darf
    nicht auf "gesendet" springen, obwohl der korrigierte Bon noch aussteht."""
    [ticket] = claim_tickets(session, tenant_id, _now())
    engine = create_engine(migrated_db_url)
    correction = Session(engine)
    try:
        order = correction.scalars(
            select(Order).where(Order.id == order_id).with_for_update()
        ).one()
        correction.add(
            OutboxEvent(
                tenant_id=tenant_id,
                event_type=ORDER_CONFIRMED,
                payload={"order_id": str(order.id), "revision": 1},
            )
        )
        correction.flush()

        done: list[str] = []

        def acknowledge():
            with Session(engine) as other:
                done.append(
                    ack_ticket(other, tenant_id, uuid.UUID(ticket["id"]), True, _now())
                )

        worker = threading.Thread(target=acknowledge)
        worker.start()
        worker.join(timeout=0.5)
        assert worker.is_alive()  # wartet auf die Sperre der Korrektur
        correction.commit()
        worker.join(timeout=5)
        assert done == ["sent"]
    finally:
        correction.close()
        engine.dispose()
    assert _order(session, order_id).handover_state == "pending"


def test_waechter_laeuft_im_eigenen_takt(migrated_db_url, session, tenant_id, order_id):
    from api.jobs.cold_path import watch_forever

    class Once:
        def __init__(self):
            self.runs = 0

        def is_set(self):
            return self.runs > 0

        def wait(self, timeout=None):
            self.runs += 1
            return True

    engine = create_engine(migrated_db_url)
    try:
        watch_forever(
            Once(),
            0,
            session_factory=lambda: Session(engine),
            clock=lambda: _now(PICKUP_TIMEOUT_SECONDS + 2),
        )
    finally:
        engine.dispose()
    assert _order(session, order_id).handover_state == "failed"


def test_waechter_faden_ueberlebt_einen_fehler(caplog):
    from api.jobs.cold_path import watch_forever

    class Once:
        done = False

        def is_set(self):
            return self.done

        def wait(self, timeout=None):
            self.done = True
            return True

    class Broken(Session):
        def rollback(self):
            pass

        def close(self):
            pass

        def execute(self, *a, **k):
            raise RuntimeError("DB gone")

        scalars = scalar = execute

    watch_forever(Once(), 0, session_factory=Broken)
    assert "Watchdog pass aborted" in caplog.text
    # The deletion job runs in the same loop and is named as itself.
    Once.done = False
    watch_forever(Once(), 0, session_factory=Broken, label="Retention")
    assert "Retention pass aborted" in caplog.text


def test_a_second_print_error_leaves_the_red_card_red_with_one_alarm(
    session, tenant_id, order_id
):
    """A card that is already red is not reported again by the retry that fails too
    (`_to_red` returns for any state but pending): the team hears of one failure."""
    [ticket] = claim_tickets(session, tenant_id, _now())
    event_id = uuid.UUID(ticket["id"])
    ack_ticket(session, tenant_id, event_id, False, _now(), "Drucker offline")
    [retry] = claim_tickets(session, tenant_id, _now(6))
    assert retry["attempt"] == 2
    ack_ticket(session, tenant_id, event_id, False, _now(6), "Papier leer")
    assert _order(session, order_id).handover_state == "failed"
    assert len(_events(session, order_id, ORDER_HANDOVER_FAILED)) == 1
