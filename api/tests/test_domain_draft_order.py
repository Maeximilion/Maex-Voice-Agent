"""domain/ordering: draft_order rechnet, prüft und liest vor (T-4.5, docs/04 §draft_order)."""

import re
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, delete, func, select, update
from sqlalchemy.orm import Session

from api.core.errors import (
    Closed,
    Conflict,
    DishGone,
    DishOffMenu,
    InvalidInput,
    NotFound,
    ServiceUnavailable,
)
from api.domain.menu.importer import (
    ALIASES_FILE,
    ALLERGENS_FILE,
    MENU_FILE,
    OPTIONS_FILE,
    apply,
    parse,
)
from api.domain.ordering import draft_order
from api.domain.ordering.draft import WARNING_READY_AFTER_CLOSE
from api.domain.ordering.readback import spoken_euro, spoken_times
from api.domain.status import config as switches
from api.models import (
    AuditLog,
    Call,
    ItemOption,
    MenuItem,
    OpeningHours,
    Order,
    OrderItem,
)
from api.schemas.orders import DraftOrderRequest
from scripts.seed import seed

BERLIN = ZoneInfo("Europe/Berlin")
# Seed: Montag Ruhetag, sonst 11:30-14:00 und 17:00-22:00 für alle Services.
DIENSTAG = date(2026, 9, 15)
NOW = datetime(2026, 9, 15, 18, 0, tzinfo=BERLIN)

KARTE = {
    MENU_FILE: (
        "number;name;category;price_eur;description;active\n"
        "23;Frühlingsrollen;Vorspeisen;6,90;;ja\n"
        "13;Pho Bo;Suppen;11,90;;ja\n"
        "47;Ente knusprig;Hauptgerichte;15,50;;ja\n"
        "50;Altes Gericht;Hauptgerichte;9,00;;nein\n"
    ),
    OPTIONS_FILE: (
        "number;group_name;option_name;price_delta_eur;is_default;required\n"
        "47;Fleisch;Ente;0,00;ja;ja\n"
        "47;Fleisch;Huhn;-1,00;nein;ja\n"
        "47;Sauce;Erdnuss;0,50;nein;nein\n"
    ),
    ALLERGENS_FILE: "number;allergen_codes;confirmed_by\n",
    ALIASES_FILE: "number;alias\n",
}


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


def _tenant(session, name: str) -> uuid.UUID:
    tid = uuid.UUID(seed(session, tenant_name=name, timezone="Europe/Berlin").tenant_id)
    plan = parse(KARTE)
    assert plan.ok, plan.errors
    apply(session, tid, plan, now=NOW)
    return tid


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    return _tenant(session, "Testbetrieb")


def _call(session, tenant_id, **fields) -> uuid.UUID:
    call = Call(
        tenant_id=tenant_id,
        external_session_id=uuid.uuid4().hex,
        started_at=NOW,
        delete_after=DIENSTAG,
        **fields,
    )
    session.add(call)
    session.commit()
    return call.id


@pytest.fixture
def call_id(session, tenant_id) -> uuid.UUID:
    return _call(session, tenant_id)


def item(session, tenant_id, number: str) -> uuid.UUID:
    return session.scalar(
        select(MenuItem.id).where(
            MenuItem.tenant_id == tenant_id, MenuItem.number == number
        )
    )


def request(session, tenant_id, call_id, items=None, **overrides) -> DraftOrderRequest:
    body = {
        "call_id": call_id,
        "tenant_id": tenant_id,
        "idempotency_key": uuid.uuid4().hex,
        "type": "pickup",
        "customer": {"name": "Müller", "phone": "0721 555 1234"},
        "items": items
        if items is not None
        else [{"menu_item_id": item(session, tenant_id, "23"), "quantity": 2}],
        **overrides,
    }
    return DraftOrderRequest(**body)


def ente(session, tenant_id, *options, quantity=1) -> dict:
    return {
        "menu_item_id": item(session, tenant_id, "47"),
        "quantity": quantity,
        "options": [{"group": g, "name": n} for g, n in options],
    }


# --- Normalfall --------------------------------------------------------------------


def test_entwurf_mit_summe_readback_und_audit(session, tenant_id, call_id):
    items = [
        {
            "menu_item_id": item(session, tenant_id, "23"),
            "quantity": 2,
            "note": "ohne Zwiebeln",
        },
        ente(session, tenant_id, ("Fleisch", "Huhn"), ("Sauce", "Erdnuss")),
    ]
    draft = draft_order(session, request(session, tenant_id, call_id, items), now=NOW)

    # 2 x 6,90 + (15,50 - 1,00 + 0,50) = 13,80 + 15,00
    assert draft.items_total_cents == 2880
    assert draft.delivery_fee_cents == 0
    assert draft.total_cents == 2880
    assert draft.status == "draft"
    assert draft.warnings == []
    assert draft.ready_at == NOW + timedelta(minutes=30)
    assert draft.readback == (
        "Zweimal Nummer 23 Frühlingsrollen, Ihr Hinweis: ohne Zwiebeln. "
        "Einmal Nummer 47 Ente knusprig mit Huhn und Erdnuss. "
        "Macht 28 Euro 80, zur Abholung, auf den Namen Müller. "
        "Es dauert so ungefähr 30 Minuten. Passt das so?"
    )

    order = session.get(Order, draft.order_id)
    assert order.phone == "+497215551234"
    assert order.call_id == call_id
    rows = session.scalars(
        select(OrderItem)
        .where(OrderItem.order_id == order.id)
        .order_by(OrderItem.created_at)
    ).all()
    # Eingefroren ist der Kartenpreis, die Optionen tragen ihre Differenz selbst.
    assert [(r.quantity, r.unit_price_cents) for r in rows] == [(2, 690), (1, 1550)]
    assert rows[1].options == [
        {"group": "Fleisch", "option": "Huhn", "price_delta_cents": -100},
        {"group": "Sauce", "option": "Erdnuss", "price_delta_cents": 50},
    ]
    audit = session.scalar(select(AuditLog).where(AuditLog.entity_id == order.id))
    assert (
        audit.action == "order.draft_created" and audit.payload["total_cents"] == 2880
    )


def test_note_of_the_whole_order_is_stored_and_read_back(session, tenant_id, call_id):
    """D24: an allergy said without a dish goes on the whole order, repeated
    after the dishes."""
    note = "WICHTIG: Keine Erdnuss. Grund: Allergie"
    req = request(session, tenant_id, call_id, note=f"  {note} ")
    draft = draft_order(session, req, now=NOW)

    assert session.get(Order, draft.order_id).note == note
    assert draft.readback.startswith(
        f"Zweimal Nummer 23 Frühlingsrollen. Ihr Hinweis für die ganze Bestellung: {note}. Macht "
    )
    # The replay says the same.
    assert draft_order(session, req, now=NOW) == draft


@pytest.mark.parametrize("note", [None, "", "   "])
def test_no_note_of_the_whole_order_says_nothing_of_it(
    session, tenant_id, call_id, note
):
    draft = draft_order(
        session, request(session, tenant_id, call_id, note=note), now=NOW
    )
    assert session.get(Order, draft.order_id).note is None
    assert "ganze Bestellung" not in draft.readback


def test_optionsnamen_ohne_gross_klein(session, tenant_id, call_id):
    items = [ente(session, tenant_id, ("fleisch", "  ENTE "))]
    draft = draft_order(session, request(session, tenant_id, call_id, items), now=NOW)
    assert draft.total_cents == 1550


# --- Idempotenz --------------------------------------------------------------------


def test_gleicher_schluessel_gleiche_antwort(session, tenant_id, call_id):
    items = [
        ente(session, tenant_id, ("Fleisch", "Ente")),
        {"menu_item_id": item(session, tenant_id, "13"), "quantity": 1},
        {"menu_item_id": item(session, tenant_id, "23"), "quantity": 3},
    ]
    req = request(session, tenant_id, call_id, items)
    first = draft_order(session, req, now=NOW)
    # Später, nach Schluss: der Replay rechnet nichts neu und sagt dasselbe.
    again = draft_order(session, req, now=NOW + timedelta(hours=5))

    assert again == first
    assert session.scalar(select(func.count()).select_from(Order)) == 1
    assert session.scalar(select(func.count()).select_from(OrderItem)) == 3


def _back_to_the_first_draft(session, tenant_id, call_id):
    """Draft two pieces, then three: the request that goes back to two."""
    two = request(session, tenant_id, call_id, idempotency_key="k-two")
    first = draft_order(session, two, now=NOW)
    three = [{"menu_item_id": item(session, tenant_id, "23"), "quantity": 3}]
    draft_order(
        session,
        request(session, tenant_id, call_id, three, idempotency_key="k-three"),
        now=NOW + timedelta(minutes=1),
    )
    return first, two


def test_going_back_to_an_earlier_draft_checks_it_again(session, tenant_id, call_id):
    """#862: the earlier draft's key replayed it as it was, past a dish sold
    out since (or hours closed since) and with its old pickup time."""
    _first, two = _back_to_the_first_draft(session, tenant_id, call_id)
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == "23")
        .values(sold_out_until=NOW + timedelta(hours=3))
    )
    session.commit()

    with pytest.raises(DishGone) as err:
        draft_order(session, two, now=NOW + timedelta(minutes=2))

    # The refusal names the dish, so the conversation core drops it (#1184).
    assert err.value.menu_item_id == item(session, tenant_id, "23")


def test_going_back_is_a_new_draft_and_its_retry_replays_it(
    session, tenant_id, call_id
):
    first, two = _back_to_the_first_draft(session, tenant_id, call_id)

    back = draft_order(session, two, now=NOW + timedelta(minutes=30))
    again = draft_order(session, two, now=NOW + timedelta(minutes=31))

    assert back.order_id != first.order_id and back.ready_at > first.ready_at
    assert again == back
    assert session.scalar(select(func.count()).select_from(Order)) == 3


def test_a_draft_the_guest_dropped_is_drafted_anew(session, tenant_id, call_id):
    """#952: the agent holds no draft any more (the guest cancelled it), so
    the same dishes again are a new draft with a new time and the checks of
    now, never the dropped one replayed."""
    req = request(session, tenant_id, call_id)
    dropped = draft_order(session, req, now=NOW)

    again = draft_order(session, req, now=NOW + timedelta(minutes=10), pending=None)
    retry = draft_order(
        session, req, now=NOW + timedelta(minutes=11), pending=again.order_id
    )

    assert again.order_id != dropped.order_id
    assert dropped.ready_at is not None
    assert again.ready_at == dropped.ready_at + timedelta(minutes=10)
    assert retry == again
    assert session.scalar(select(func.count()).select_from(Order)) == 2


def test_a_dropped_draft_is_checked_again(session, tenant_id, call_id):
    req = request(session, tenant_id, call_id)
    draft_order(session, req, now=NOW)
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == "23")
        .values(sold_out_until=NOW + timedelta(hours=3))
    )
    session.commit()

    with pytest.raises(Conflict):
        draft_order(session, req, now=NOW + timedelta(minutes=10), pending=None)


def test_the_pending_draft_and_a_caller_without_state_replay(
    session, tenant_id, call_id
):
    """The draft the agent holds is replayed, as is every draft for a caller
    that keeps no conversation (the HTTP tool), as before #952."""
    req = request(session, tenant_id, call_id)
    first = draft_order(session, req, now=NOW)

    held = draft_order(
        session, req, now=NOW + timedelta(minutes=5), pending=first.order_id
    )
    stateless = draft_order(session, req, now=NOW + timedelta(minutes=5))

    assert held == first == stateless
    assert session.scalar(select(func.count()).select_from(Order)) == 1


def test_a_confirmed_draft_is_replayed_as_it_stands(session, tenant_id, call_id):
    """Its yes was given: the same request after it books nothing again."""
    req = request(session, tenant_id, call_id)
    first = draft_order(session, req, now=NOW)
    session.execute(
        update(Order).where(Order.id == first.order_id).values(status="confirmed")
    )
    session.commit()
    draft_order(
        session,
        request(session, tenant_id, call_id, idempotency_key="k-other"),
        now=NOW + timedelta(minutes=1),
    )

    again = draft_order(session, req, now=NOW + timedelta(minutes=2))

    assert again.order_id == first.order_id and again.status == "confirmed"


def test_replay_nach_umbenennung_sagt_dasselbe(session, tenant_id, call_id):
    """Codex PR #124: der Replay las Name und Nummer aus der aktuellen Karte."""
    req = request(session, tenant_id, call_id)
    first = draft_order(session, req, now=NOW)
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == "23")
        .values(number="99", name="Sommerrollen")
    )
    session.commit()
    assert draft_order(session, req, now=NOW) == first


def test_replay_nach_neuen_oeffnungszeiten_warnt_gleich(session, tenant_id, call_id):
    """Codex PR #124: die Warnung wurde beim Replay aus dem aktuellen Plan neu berechnet."""
    req = request(session, tenant_id, call_id)
    first = draft_order(session, req, now=NOW)
    assert first.warnings == []
    session.execute(
        update(OpeningHours)
        .where(
            OpeningHours.tenant_id == tenant_id, OpeningHours.opens_at == time(17, 0)
        )
        .values(closes_at=time(18, 10))
    )
    session.commit()
    assert draft_order(session, req, now=NOW).warnings == []


@pytest.mark.parametrize("sekunde", [0, 1, 31, 59])
def test_wartezeit_wird_nie_kuerzer_angesagt(session, tenant_id, call_id, sekunde):
    """Codex PR #124: um 18:00:45 wurden aus 20 Minuten Wartezeit 19 angesagt."""
    now = NOW.replace(second=sekunde, microsecond=500)
    draft = draft_order(session, request(session, tenant_id, call_id), now=now)
    assert draft.ready_at is not None
    assert draft.ready_at >= now + timedelta(minutes=30)
    assert draft.ready_at.second == 0 and draft.ready_at.microsecond == 0
    assert "Es dauert so ungefähr 30 Minuten." in draft.readback


def test_the_read_back_names_todays_wait(session, tenant_id, call_id):
    """T-3.14: the rush value is what the guest hears tonight."""
    switches.set_wait(session, tenant_id, "pickup", 75, now=NOW)

    draft = draft_order(session, request(session, tenant_id, call_id), now=NOW)

    assert "Es dauert so ungefähr 75 Minuten." in draft.readback
    assert draft.ready_at == NOW + timedelta(minutes=75)


def test_the_read_back_names_the_standard_the_next_morning(session, tenant_id, call_id):
    """T-3.14: nobody hears last night's rush value."""
    switches.set_wait(session, tenant_id, "pickup", 75, now=NOW)
    next_noon = NOW + timedelta(hours=18)

    draft = draft_order(session, request(session, tenant_id, call_id), now=next_noon)

    assert "Es dauert so ungefähr 30 Minuten." in draft.readback


def test_audit_haelt_keine_personendaten(session, tenant_id):
    """audit_log bleibt länger als die Bestellung: Name, Telefon und Hinweise
    (etwa "Allergie gegen Nüsse") gehören nicht in den Schnappschuss für den Replay."""
    # The payload carries the call id. This one shares three digits with the
    # phone number, as a random UUID does in about one run in 200: a check on
    # a fragment of the number fails here, a check on the number does not.
    call_id = _call(
        session, tenant_id, id=uuid.UUID("00000000-0000-4000-8000-000000555000")
    )
    items = [
        {
            "menu_item_id": item(session, tenant_id, "23"),
            "quantity": 1,
            "note": "Allergie gegen Nüsse",
        }
    ]
    req = request(session, tenant_id, call_id, items)
    first = draft_order(session, req, now=NOW)
    payload = session.scalar(
        select(AuditLog.payload).where(AuditLog.entity_id == first.order_id)
    )
    text = str(payload)
    assert "Müller" not in text and "Nüsse" not in text
    # The number itself, raw and normalised: a short fragment such as "555" also
    # turns up by chance in the random order and call ids of the payload (main
    # CI run 872, "...5286b0a55558").
    assert "555 1234" not in text and "5551234" not in text
    # And in any other spacing: the digits of the number as sent, without the
    # trunk zero, against the digits of the payload.
    number = "".join(filter(str.isdigit, req.customer.phone)).lstrip("0")
    assert number not in "".join(filter(str.isdigit, text))
    assert draft_order(session, req, now=NOW) == first


def test_replay_ohne_audit_zeile_uebergibt_mit_say(session, tenant_id, call_id):
    """Codex PR #124: der kaputte Zustand kam ohne Satz fuer den Agenten zurueck."""
    req = request(session, tenant_id, call_id)
    first = draft_order(session, req, now=NOW)
    session.execute(delete(AuditLog).where(AuditLog.entity_id == first.order_id))
    session.commit()
    with pytest.raises(ServiceUnavailable) as err:
        draft_order(session, req, now=NOW)
    assert err.value.say == (
        "Bei mir gibt es gerade eine technische Störung. "
        "Ich verbinde Sie mit dem Restaurant."
    )


def test_schluessel_eines_anderen_mandanten(session, tenant_id, call_id):
    req = request(session, tenant_id, call_id)
    draft_order(session, req, now=NOW)
    other = _tenant(session, "Anderer Betrieb")
    foreign = request(
        session, other, _call(session, other), idempotency_key=req.idempotency_key
    )
    with pytest.raises(Conflict):
        draft_order(session, foreign, now=NOW)


def test_schluessel_eines_anderen_anrufs_ist_conflict(session, tenant_id, call_id):
    """Codex PR #127, P1: derselbe Betrieb, aber ein anderer Anruf. Ein
    wiederverwendeter Schluessel darf nie dessen readback mit Name, Gerichten
    und Summe liefern."""
    req = request(session, tenant_id, call_id)
    draft_order(session, req, now=NOW)
    foreign = request(
        session,
        tenant_id,
        _call(session, tenant_id),
        idempotency_key=req.idempotency_key,
    )
    with pytest.raises(Conflict):
        draft_order(session, foreign, now=NOW)


# --- Prüfungen ---------------------------------------------------------------------


def test_abholung_geschlossen(session, tenant_id, call_id):
    montag = datetime.combine(DIENSTAG - timedelta(days=1), time(18, 0), tzinfo=BERLIN)
    with pytest.raises(Closed) as err:
        draft_order(session, request(session, tenant_id, call_id), now=montag)
    assert err.value.say == "Abholung ist gerade leider nicht möglich."
    assert session.scalar(select(func.count()).select_from(Order)) == 0


def test_zwischen_den_fenstern_geschlossen(session, tenant_id, call_id):
    nachmittag = datetime.combine(DIENSTAG, time(15, 0), tzinfo=BERLIN)
    with pytest.raises(Closed):
        draft_order(session, request(session, tenant_id, call_id), now=nachmittag)


def test_fertig_nach_schluss_warnt(session, tenant_id, call_id):
    spaet = datetime.combine(DIENSTAG, time(21, 50), tzinfo=BERLIN)
    draft = draft_order(session, request(session, tenant_id, call_id), now=spaet)
    assert draft.warnings == [WARNING_READY_AFTER_CLOSE]


def test_ausverkauft(session, tenant_id, call_id):
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == "23")
        .values(sold_out_until=NOW + timedelta(hours=3))
    )
    session.commit()
    with pytest.raises(Conflict) as err:
        draft_order(session, request(session, tenant_id, call_id), now=NOW)
    assert err.value.say == "Frühlingsrollen ist heute leider aus."


def test_inaktives_gericht(session, tenant_id, call_id):
    items = [{"menu_item_id": item(session, tenant_id, "50"), "quantity": 1}]
    with pytest.raises(NotFound) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)

    # Still `not_found` for every client; it names the dish, so the
    # conversation core drops it from its order (#1184 deep review).
    assert isinstance(err.value, DishOffMenu)
    assert err.value.menu_item_id == item(session, tenant_id, "50")


def test_an_unknown_id_names_no_dish(session, tenant_id, call_id):
    """An id that is no dish of the restaurant is no dish taken off the menu."""
    items = [{"menu_item_id": str(uuid.uuid4()), "quantity": 1}]
    with pytest.raises(NotFound) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)

    assert not isinstance(err.value, DishOffMenu)


def test_gericht_eines_anderen_mandanten(session, tenant_id, call_id):
    other = _tenant(session, "Anderer Betrieb")
    items = [{"menu_item_id": item(session, other, "23"), "quantity": 1}]
    with pytest.raises(NotFound) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)

    # Another restaurant's dish is none of this menu, active or not.
    assert not isinstance(err.value, DishOffMenu)


def test_pflichtgruppe_fehlt_wird_erfragt_nicht_geraten(session, tenant_id, call_id):
    # "Ente" ist Voreinstellung - trotzdem wird gefragt, nicht still gewählt.
    items = [ente(session, tenant_id, ("Sauce", "Erdnuss"))]
    with pytest.raises(InvalidInput) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)
    assert err.value.say == "Welche Auswahl bei Fleisch möchten Sie zu Ente knusprig?"


def test_pflichtgruppe_zweimal(session, tenant_id, call_id):
    items = [ente(session, tenant_id, ("Fleisch", "Ente"), ("Fleisch", "Huhn"))]
    with pytest.raises(InvalidInput) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)
    assert err.value.say is not None
    assert "nur eine Auswahl" in err.value.say


def test_gleiche_option_zweimal_hat_say(session, tenant_id, call_id):
    """Codex PR #124: ohne say konnte der Agent die Korrektur nicht vorlesen."""
    items = [
        ente(
            session,
            tenant_id,
            ("Fleisch", "Ente"),
            ("Sauce", "Erdnuss"),
            ("Sauce", "Erdnuss"),
        )
    ]
    with pytest.raises(InvalidInput) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)
    assert (
        err.value.say
        == "Erdnuss zu Ente knusprig habe ich schon. Einmal Erdnuss, richtig?"
    )


def test_optionen_nur_in_schreibweise_verschieden_raten_nicht(
    session, tenant_id, call_id
):
    """Codex PR #124: "Sauce/Erdnuss" und "sauce/erdnuss" fielen auf einen Schlüssel,
    eine Zeile überschrieb still die andere und damit den Preis."""
    session.add(
        ItemOption(
            menu_item_id=item(session, tenant_id, "47"),
            group_name="sauce",
            option_name="erdnuss",
            price_delta_cents=200,
        )
    )
    session.commit()
    items = [ente(session, tenant_id, ("Fleisch", "Ente"), ("Sauce", "Erdnuss"))]
    with pytest.raises(ServiceUnavailable) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)
    assert err.value.say is not None
    assert session.scalar(select(func.count()).select_from(Order)) == 0


def test_gruppe_in_zwei_schreibweisen_raet_nicht(session, tenant_id, call_id):
    """Codex PR #124: "Sauce" (frei) und "sauce" (Pflicht) aus Altdaten fielen
    zusammen, und die zufällig erste Zeile entschied, ob gewählt werden muss."""
    session.add(
        ItemOption(
            menu_item_id=item(session, tenant_id, "47"),
            group_name="sauce",
            option_name="Scharf",
            price_delta_cents=0,
            is_default=True,
            required=True,
        )
    )
    session.commit()
    items = [ente(session, tenant_id, ("Fleisch", "Ente"))]
    with pytest.raises(ServiceUnavailable) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)
    assert err.value.say is not None


def test_pflicht_uneinheitlich_in_altdaten_raet_nicht(session, tenant_id, call_id):
    """Codex PR #124: gleiche Schreibweise, aber required uneinheitlich - die
    zufällig erste Zeile entschied, ob die Gruppe Pflicht ist."""
    session.add(
        ItemOption(
            menu_item_id=item(session, tenant_id, "47"),
            group_name="Sauce",
            option_name="Scharf",
            price_delta_cents=0,
            required=True,
        )
    )
    session.commit()
    items = [ente(session, tenant_id, ("Fleisch", "Ente"))]
    with pytest.raises(ServiceUnavailable) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)
    assert err.value.say is not None


def test_negativer_preis_mit_optionen_geht_ans_team(session, tenant_id, call_id):
    """Codex PR #124: ein Kartenfehler kam als invalid_input ohne say zurück."""
    session.add(
        ItemOption(
            menu_item_id=item(session, tenant_id, "23"),
            group_name="Rabatt",
            option_name="Aktion",
            price_delta_cents=-1000,
        )
    )
    session.commit()
    items = [
        {
            "menu_item_id": item(session, tenant_id, "23"),
            "quantity": 1,
            "options": [{"group": "Rabatt", "name": "Aktion"}],
        }
    ]
    with pytest.raises(ServiceUnavailable) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)
    assert err.value.say == (
        "Das kann ich gerade nicht sicher aufnehmen. Ich verbinde Sie mit dem Restaurant."
    )


def test_unbekannte_option(session, tenant_id, call_id):
    items = [ente(session, tenant_id, ("Fleisch", "Tofu"))]
    with pytest.raises(InvalidInput) as err:
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)
    assert err.value.say == "Tofu gibt es zu Ente knusprig nicht."


def test_option_eines_anderen_gerichts(session, tenant_id, call_id):
    items = [
        {
            "menu_item_id": item(session, tenant_id, "23"),
            "quantity": 1,
            "options": [{"group": "Sauce", "name": "Erdnuss"}],
        }
    ]
    with pytest.raises(InvalidInput):
        draft_order(session, request(session, tenant_id, call_id, items), now=NOW)


def test_unbekannter_anruf(session, tenant_id):
    with pytest.raises(NotFound):
        draft_order(session, request(session, tenant_id, uuid.uuid4()), now=NOW)


def test_leerer_name(session, tenant_id, call_id):
    req = request(session, tenant_id, call_id)
    req.customer.name = "   "
    with pytest.raises(InvalidInput):
        draft_order(session, req, now=NOW)


@pytest.mark.parametrize(
    ("caller_id", "own"),
    [("+497215551234", True), ("0721 555 9999", False), (None, False)],
    ids=["own line", "named number", "withheld"],
)
def test_the_draft_notes_whether_it_was_booked_on_its_own_line(
    session, tenant_id, caller_id, own
):
    """Read once, here: the caller ID of the call goes before the order's name
    and number do (#523)."""
    call_id = _call(session, tenant_id, caller_id=caller_id)
    draft = draft_order(session, request(session, tenant_id, call_id), now=NOW)
    assert session.get(Order, draft.order_id).booked_on_own_line is own


def test_each_draft_of_a_call_notes_its_own_number(session, tenant_id):
    call_id = _call(session, tenant_id, caller_id="0721 555 1234")
    named = {"name": "Schmidt", "phone": "0721 555 9999"}
    drafts = [
        draft_order(session, request(session, tenant_id, call_id), now=NOW),
        draft_order(
            session, request(session, tenant_id, call_id, customer=named), now=NOW
        ),
    ]
    rows = [session.get(Order, draft.order_id) for draft in drafts]
    assert [row.booked_on_own_line for row in rows] == [True, False]


# --- Vorlesen ohne Datenbank -------------------------------------------------------


@pytest.mark.parametrize(
    ("n", "wort"), [(1, "einmal"), (2, "zweimal"), (12, "zwölfmal"), (15, "15 mal")]
)
def test_spoken_times(n, wort):
    assert spoken_times(n) == wort


@pytest.mark.parametrize(
    ("cents", "text"),
    [
        (2570, "25 Euro 70"),
        (1730, "17 Euro 30"),
        (1010, "10 Euro 10"),
        (700, "7 Euro"),
        (50, "50 Cent"),
        (5, "5 Cent"),
        (2505, "25 Euro 5 Cent"),
        (0, "0 Euro"),
        # A lone 1 is a word: the test-phase voice reads "1 Euro" as "eins Euro".
        (100, "ein Euro"),
        (150, "ein Euro 50"),
        (1, "ein Cent"),
        (2501, "25 Euro ein Cent"),
        (2100, "21 Euro"),
        (1011, "10 Euro 11"),
    ],
)
def test_spoken_euro(cents, text):
    """Eval abholung_0076: a voice reads "25,70 Euro" as "fünfundzwanzig Komma
    sieben null Euro". Euros and cents are two plain numbers instead."""
    assert spoken_euro(cents) == text


def test_spoken_euro_has_no_decimal_comma_and_names_the_same_amount():
    """Every amount up to 300 Euro has one of the four spoken forms, and the
    numbers in it add up to the cents that went in."""
    form = re.compile(r"(?:(\d+|ein) Euro)?(?: ?(\d+|ein)( Cent)?)?")

    def number(word: str | None) -> int:
        return 1 if word == "ein" else int(word or 0)

    for cents in range(30_000):
        text = spoken_euro(cents)
        match = form.fullmatch(text)
        assert match, text
        euros, rest, unit = match.groups()
        assert number(euros) * 100 + number(rest) == cents, text
        # "05" would be read "null fünf", a lone "1" is read "eins".
        assert not (rest or "").startswith("0"), text
        assert "1" not in (euros, rest), text
        # Cents alone and single cents carry their unit: "5" is not "50".
        named = rest is not None and (euros is None or number(rest) < 10)
        assert bool(unit) == named, text
