"""Abholung im Text-Telefon: Transkript -> Skript-Modell -> Agent -> DB (sim/scripted_order.py).

Geprueft wird der Datenbankzustand, nicht der Text des Agenten (docs/08 §3) - bis
auf die Saetze, die der Gast wirklich hoeren muss (Rueckfrage, Abholcode).
"""

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session

from api.agent.dispatch import SAY_ALLERGY_SCOPE
from api.agent.guards import SAY_ALLERGENS_OFFER, SAY_ALLERGY_NOTED, SAY_ASK_ALLERGY
from api.agent.loop import SAY_ESCALATION
from api.domain.menu.importer import MENU_FILE, OPTIONS_FILE, apply, parse
from api.models import Call, Callback, MenuItem, Order, OrderItem, ServiceConfig
from api.tests.test_domain_menu_search import KARTE
from scripts.seed import seed
from sim.replay import replay
from sim.scripted_order import (
    _WHY_MORE,
    SAY_NO_REASON,
    MenuNumbers,
    PickupScript,
    _orders_something,
    _quantity,
)
from sim.session import resolve_tenant

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 9, 15, 18, 0, tzinfo=BERLIN)  # Dienstag, Abholung offen
CASE = (
    Path(__file__).resolve().parents[2]
    / "evals"
    / "cases"
    / "abholung_0001_zwei_positionen_mit_option.json"
)


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant(session):
    seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin")
    tenant = resolve_tenant(session, "Testbetrieb")
    plan = parse(KARTE)
    assert plan.ok, plan.errors
    apply(session, tenant.id, plan, now=NOW)
    return tenant


def case(*lines: str) -> dict:
    return {
        "id": "test",
        "transcript": [{"role": "customer", "text": line} for line in lines],
    }


def said(turns) -> str:
    return " ".join(" ".join(t.say) for t in turns)


def orders(session) -> list[Order]:
    session.expire_all()
    return list(session.scalars(select(Order)))


def positions(session, order: Order) -> list[tuple[str, int, list]]:
    rows = session.execute(
        select(MenuItem.number, OrderItem.quantity, OrderItem.options)
        .join(MenuItem, MenuItem.id == OrderItem.menu_item_id)
        .where(OrderItem.order_id == order.id)
        .order_by(OrderItem.created_at)
    ).all()
    return [(n, q, [o["option"] for o in opts]) for n, q, opts in rows]


def test_fall_aus_evals_landet_bestaetigt_mit_abholcode(session, tenant):
    fall = json.loads(CASE.read_text(encoding="utf-8"))
    call, turns = replay(session, fall, tenant, now=NOW)

    [order] = orders(session)
    assert order.status == "confirmed"
    assert order.pickup_code == "A1"
    assert order.customer_name == "Mueller"
    assert positions(session, order) == [("23", 2, []), ("47", 1, ["Huhn"])]
    text = said(turns)
    assert "KI-Assistent" in text
    assert "Welche Auswahl bei Fleisch möchten Sie zu Ente knusprig" in text
    assert "Ihre Bestellung auf den Namen Mueller ist" in text
    assert "Abholcode" not in text
    # Seed laeuft im Modus shadow: nichts geht ohne Freigabe an die Kueche.
    # The core says it after the confirm (agent/loop.py), not the stand-in.
    assert "das Team bestätigt sie gleich noch" in text
    assert call.finish().outcome == "completed"


def test_mehrdeutiges_gericht_wird_angeboten_nicht_gewaehlt(session, tenant):
    """ "Suppe" haengt an 12 und 13: das Skript bietet beide an und nimmt erst
    die Nummer, die der Gast nennt (CLAUDE.md §2 Regel 2)."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Eine Suppe.",
            "Die 13 bitte.",
            "Das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )

    assert "Meinen Sie Nummer 12 Wan-Tan-Suppe oder Nummer 13 Pho Bo?" in said(turns)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("13", 1, [])]


def test_nein_beim_vorlesen_bestaetigt_nichts_und_faengt_neu_an(session, tenant):
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 23.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Nein, das stimmt nicht.",
            "Zweimal die 24.",
            "Das wars.",
            "Ja, passt.",
        ),
        tenant,
        now=NOW,
    )

    assert "Dann noch einmal von vorn" in said(turns)
    drafts = {o.status: o for o in orders(session)}
    assert set(drafts) == {"draft", "confirmed"}
    # Bestaetigt ist nur die Korrektur, der erste Entwurf bleibt liegen.
    assert positions(session, drafts["confirmed"]) == [("24", 2, [])]
    assert positions(session, drafts["draft"]) == [("23", 1, [])]


def test_unbekanntes_gericht_faellt_nicht_still_weg(session, tenant):
    """Ein Teil ohne Treffer wird ausgesprochen, der gefundene bleibt im Warenkorb."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 23 und die 99.",
        ),
        tenant,
        now=NOW,
    )

    text = said(turns)
    assert "Die Nummer 99 habe ich nicht auf der Karte" in text
    assert "Darf es noch etwas sein?" in text
    assert orders(session) == []


def test_ausverkauftes_gericht_kommt_nicht_in_den_warenkorb(session, tenant):
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant.id, MenuItem.number == "23")
        .values(sold_out_until=datetime(2026, 9, 15, 23, 0, tzinfo=BERLIN))
    )
    session.commit()
    _, turns = replay(
        session,
        case("Ich moechte etwas zum Abholen bestellen.", "Die 23."),
        tenant,
        now=NOW,
    )

    text = said(turns)
    assert "ist heute leider aus" in text
    assert "Was möchten Sie bestellen?" in text


def test_lieferung_ist_kein_rueckruf_mehr(session, tenant):
    """T-6.5: the stand-in takes a delivery, as the prompt says."""
    replay(
        session,
        case("Koennen Sie mir das liefern?", "0721 5551234"),
        tenant,
        now=NOW,
    )
    session.expire_all()
    assert [c.reason for c in session.scalars(select(Callback))] == []
    assert orders(session) == []


# --- Rufnummernerkennung (Maxi, PR #127) --------------------------------------------


def test_rufnummer_kommt_aus_der_erkennung(session, tenant):
    """Der Gast ruft an, seine Nummer ist bekannt: der Agent fragt nicht danach."""
    fall = {
        **case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 23.",
            "Das wars.",
            "Auf den Namen Mueller.",
            "Ja.",
        ),
        "caller_id": "+497215551234",
    }
    _, turns = replay(session, fall, tenant, now=NOW)

    assert "Telefonnummer" not in said(turns)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert order.phone == "+497215551234"


def test_andere_nummer_vom_gast_gilt(session, tenant):
    """Nennt der Gast von sich aus eine andere Nummer, gilt diese."""
    fall = {
        **case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 23.",
            "Das wars.",
            "Auf den Namen Mueller, erreichbar unter 0721 9998877.",
            "Ja.",
        ),
        "caller_id": "+497215551234",
    }
    replay(session, fall, tenant, now=NOW)

    [order] = orders(session)
    assert order.phone == "+497219998877"


def test_new_number_at_the_read_back_is_no_handover(session, tenant):
    """A new number drops the draft and leaves its cart (`state._number_set`):
    the stand-in's question to start again meets the late read-back guard and
    must not end in a handover on an unknown refusal (deep review)."""
    fall = {
        **case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 23.",
            "Das wars.",
            "Auf den Namen Mueller.",
            "Ach, erreichbar bin ich unter 0721 9998877.",
            "Die 23.",
            "Das wars.",
            "Ja.",
        ),
        "caller_id": "+497215551234",
    }
    call, turns = replay(session, fall, tenant, now=NOW)

    assert "Dann noch einmal von vorn" in said(turns)
    confirmed = [o for o in orders(session) if o.status == "confirmed"]
    assert [o.phone for o in confirmed] == ["+497219998877"]
    assert call.finish().outcome == "completed"


def test_a_confirm_conflict_drops_the_read_back(session, tenant):
    """#1185: the core refuses the yes (pickup switched off since the draft)
    and drops its read-back. The stand-in must drop it too: its next yes would
    otherwise confirm the dropped order, and the call went to the team."""
    answers = iter([False, True])

    def hear(line: str) -> str:
        if line == "Ja.":
            session.execute(
                update(ServiceConfig).values(pickup_enabled=next(answers, True))
            )
            session.commit()
        return line

    call, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 23.",
            "Das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
            "Ja.",
            "Ja.",
        ),
        tenant,
        now=NOW,
        hear=hear,
    )

    assert SAY_ESCALATION not in said(turns)
    assert [o.status for o in orders(session)].count("confirmed") == 1
    assert call.finish().outcome == "completed"


def test_unterdrueckte_nummer_wird_erfragt(session, tenant):
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 23.",
            "Das wars.",
            "Auf den Namen Mueller.",
        ),
        tenant,
        now=NOW,
    )
    assert "Telefonnummer" in said(turns)


def test_fall_mit_rufnummer_aus_der_erkennung(session, tenant):
    fall = json.loads(
        (CASE.parent / "abholung_0002_rufnummer_aus_erkennung.json").read_text(
            encoding="utf-8"
        )
    )
    _, turns = replay(session, fall, tenant, now=NOW)

    assert "Telefonnummer" not in said(turns)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert (order.customer_name, order.phone) == ("Schmidt", "+497215551234")


# --- Mehreres hintereinander (Maxi, PR #127) -----------------------------------------


@pytest.mark.parametrize(
    "gesagt",
    ["Die 23, die 24 und die 13.", "Frühlingsrollen, Sommerrollen und Pho Bo."],
)
def test_mehreres_hintereinander_wird_wiederholt_und_aufgenommen(
    session, tenant, gesagt
):
    """Nummern oder Namen hintereinander: der Agent wiederholt sofort alles
    Verstandene und nimmt alles auf, ohne dass der Gast etwas wiederholen muss."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            gesagt,
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )

    text = said(turns)
    # The name as the menu has it, not as the guest said it, and a number
    # with its dish (#1131).
    assert (
        "die 23, Frühlingsrollen (4 Stück), die 24, Sommerrollen mit "
        "Garnelen und die 13, Pho Bo"
    ) in text
    [order] = orders(session)
    assert order.status == "confirmed"
    assert [p[0] for p in positions(session, order)] == ["23", "24", "13"]


def test_zwei_rueckfragen_nacheinander_keine_faellt_weg(session, tenant):
    """Zwei unklare Teile in einem Satz: erst die eine Rueckfrage, dann die
    andere. Keiner der beiden faellt still weg."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Eine Suppe und eine Ente.",
            "Die 13.",
            "Die 48.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )

    text = said(turns)
    # The first question is the core's, in the split's own sentence (#1115).
    assert "Nummer 12, Wan-Tan-Suppe oder Nummer 13, Pho Bo" in text
    assert "Nummer 47 Ente knusprig oder Nummer 48 Ente süß-sauer" in text
    [order] = orders(session)
    assert order.status == "confirmed"
    assert [p[0] for p in positions(session, order)] == ["13", "48"]


def test_eindeutiges_nach_einer_rueckfrage_faellt_nicht_weg(session, tenant):
    """Codex PR #130, P1: "eine Suppe und die 23" - die Suppe braucht eine
    Rueckfrage, die 23 ist eindeutig. Sie kommt trotzdem in den Warenkorb."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Eine Suppe und die 23.",
            "Die 13.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )

    # The core's question, in the split's own sentence (#1115).
    assert "Nummer 12, Wan-Tan-Suppe oder Nummer 13, Pho Bo" in said(turns)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert sorted(p[0] for p in positions(session, order)) == ["13", "23"]


def test_gericht_im_ersten_satz_geht_nicht_verloren(session, tenant):
    """Codex PR #130, P2: "Ich moechte die 23 zum Abholen" nennt schon das
    Gericht. Nach der Statusabfrage wird es gesucht, statt erneut zu fragen,
    was der Gast bestellen moechte. Der KI-Hinweis kommt trotzdem zuerst."""
    _, turns = replay(
        session,
        case(
            "Ich moechte die 23 zum Abholen.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )

    first = " ".join(turns[0].say)
    assert first.startswith("Guten Tag, hier ist der KI-Assistent")
    assert "die 23, Frühlingsrollen" in first
    assert "Was möchten Sie bestellen?" not in first
    [order] = orders(session)
    assert order.status == "confirmed"
    assert [p[0] for p in positions(session, order)] == ["23"]


def test_unbekannte_nummer_im_ersten_satz_wird_gesagt(session, tenant):
    _, turns = replay(
        session,
        case("Ich moechte die 99 zum Abholen."),
        tenant,
        now=NOW,
    )
    first = " ".join(turns[0].say)
    assert first.startswith("Guten Tag, hier ist der KI-Assistent")
    assert "Die Nummer 99 habe ich nicht auf der Karte" in first


def test_jeder_unklare_teil_wird_nachgefragt(session, tenant):
    """Codex PR #130, P1: zwei Teile ohne Treffer in einem Satz. Nach dem ersten
    kommt der zweite dran, statt still zu verschwinden."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 98 und die 99.",
            "Die 23.",
            "Die 24.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )

    text = said(turns)
    assert "Die Nummer 98 habe ich nicht auf der Karte" in text
    assert "Die Nummer 99 habe ich nicht auf der Karte" in text
    [order] = orders(session)
    assert order.status == "confirmed"
    assert [p[0] for p in positions(session, order)] == ["23", "24"]


def test_antwort_auf_rueckfrage_als_neue_suche_beendet_die_rueckfrage(session, tenant):
    """Codex PR #130, P1: "die dreizehn" erkennt die Auswahl nicht direkt; die
    neue Suche findet die 13. Danach ist die Rueckfrage erledigt, "das wars"
    ist kein Gericht mehr."""
    replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Eine Suppe.",
            "Die dreizehn.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )

    [order] = orders(session)
    assert order.status == "confirmed"
    assert [p[0] for p in positions(session, order)] == ["13"]


# --- Befunde Codex PR #130 nach der abgearbeiteten Runde ---------------------------


@pytest.mark.parametrize(
    ("gesagt", "menge"),
    [
        # Der Satz ist die Kartennummer selbst: keine Menge (Codex PR #130, P1).
        ("die 7", 1),
        ("die sieben", 1),
        ("Nummer 07", 1),
        ("die 23 a", 1),
        ("die dreiundzwanzig a", 1),
        # Menge mit Marker oder vor der Nummer.
        ("zweimal die 7", 2),
        ("zwei Nummer 23", 2),
        # Zahl neben einem Namen ist eine Menge (Regel wie sole_item_number),
        # auch wenn sie zufaellig einer Kartennummer gleicht (Review PR #133).
        ("zwei Frühlingsrollen", 2),
        ("sieben Frühlingsrollen", 7),
        ("Frühlingsrollen", 1),
    ],
)
def test_menge_nach_der_regel_der_domain(gesagt, menge):
    assert _quantity(gesagt) == menge


def test_menge_bleibt_wenn_die_rueckfrage_neu_gesucht_wird(session, tenant):
    """Codex PR #130, P1: "zwei Suppen", dann "die dreizehn" - die neue Suche
    findet die 13, die Menge aus der ersten Nennung bleibt."""
    replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Zwei Suppen.",
            "Die dreizehn.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    [order] = orders(session)
    assert positions(session, order) == [("13", 2, [])]


def test_abholung_erst_im_zweiten_satz(session, tenant):
    """Codex PR #130, P2: erst ein Gruss, dann "Ich moechte die 23 zum Abholen".
    "zum Abholen" darf die 23 nicht verdecken."""
    _, turns = replay(
        session,
        case(
            "Guten Tag.",
            "Ich moechte die 23 zum Abholen.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    assert "die 23, Frühlingsrollen" in " ".join(turns[1].say)
    [order] = orders(session)
    assert [p[0] for p in positions(session, order)] == ["23"]


def test_jedes_ausverkaufte_gericht_wird_gesagt(session, tenant):
    """Codex PR #130, P2: zwei ausverkaufte Gerichte in einem Satz - beide werden
    genannt, keins faellt still weg."""
    for nummer in ("23", "24"):
        session.execute(
            update(MenuItem)
            .where(MenuItem.tenant_id == tenant.id, MenuItem.number == nummer)
            .values(sold_out_until=datetime(2026, 9, 15, 23, 0, tzinfo=BERLIN))
        )
    session.commit()
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 23 und die 24.",
            "Die 13.",
        ),
        tenant,
        now=NOW,
    )
    text = said(turns)
    assert "Frühlingsrollen (4 Stück) ist heute leider aus" in text
    assert "Sommerrollen mit Garnelen ist heute leider aus" in text


# --- Review PR #133 ----------------------------------------------------------------


def _suppe_und(session, tenant, *antworten):
    return replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Zwei Suppen.",
            *antworten,
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )


def test_gesprochene_nummer_waehlt_den_vorschlag_ohne_neue_suche(session, tenant):
    """ "die dreizehn" ist einer der Vorschlaege - gewaehlt wird direkt, ohne
    zweite Suche, mit der Menge aus "Zwei Suppen"."""
    _, turns = _suppe_und(session, tenant, "Die dreizehn.")
    assert "search_menu" not in str(turns[2].tools)
    [order] = orders(session)
    assert positions(session, order) == [("13", 2, [])]


def test_menge_in_der_antwort_gilt(session, tenant):
    """ "Einmal die dreizehn" korrigiert die Menge: eins, nicht zwei."""
    _suppe_und(session, tenant, "Einmal die dreizehn.")
    [order] = orders(session)
    assert positions(session, order) == [("13", 1, [])]


def test_anderes_gericht_als_antwort_erbt_keine_menge(session, tenant):
    """ "Dann die 23" ist keiner der Vorschlaege: neues Gericht, eigene Menge.
    Die zwei aus "Zwei Suppen" darauf zu legen waere geraten."""
    _suppe_und(session, tenant, "Dann die 23.")
    [order] = orders(session)
    assert positions(session, order) == [("23", 1, [])]


def test_menge_bleibt_nicht_haengen_nach_fehlgeschlagener_suche(session, tenant):
    _suppe_und(session, tenant, "Die neunundneunzig.", "Dann die 23.")
    [order] = orders(session)
    assert positions(session, order) == [("23", 1, [])]


def test_ausverkauft_wird_ohne_zweite_suche_gesagt(session, tenant):
    for nummer in ("23", "24"):
        session.execute(
            update(MenuItem)
            .where(MenuItem.tenant_id == tenant.id, MenuItem.number == nummer)
            .values(sold_out_until=datetime(2026, 9, 15, 23, 0, tzinfo=BERLIN))
        )
    session.commit()
    _, turns = replay(
        session,
        case("Ich moechte etwas zum Abholen bestellen.", "Die 23 und die 24."),
        tenant,
        now=NOW,
    )
    assert str(turns[1].tools).count("search_menu") == 1
    text = " ".join(turns[1].say)
    assert "Frühlingsrollen (4 Stück) ist heute leider aus" in text
    assert "Sommerrollen mit Garnelen ist heute leider aus" in text


def test_abholung_spaeter_ohne_gericht_behaelt_den_namen(session, tenant):
    """Abholung erst nach dem Gruss genannt, ohne Gericht, aber mit Namen: der
    Name geht nicht verloren, und es gibt kein "nicht gefunden"."""
    _, turns = replay(
        session,
        case(
            "Guten Tag.",
            "Ich moechte etwas zum Abholen bestellen, auf den Namen Mueller.",
            "Die 23.",
            "Nein, das wars.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    text = said(turns)
    assert "nicht gefunden" not in text
    assert "Auf welchen Namen" not in text
    [order] = orders(session)
    assert order.customer_name == "Mueller"


def test_abholung_spaeter_mit_fuellwort_sagt_nicht_nicht_gefunden(session, tenant):
    _, turns = replay(
        session,
        case("Guten Tag.", "Ich moechte gern was zum Abholen."),
        tenant,
        now=NOW,
    )
    second = " ".join(turns[1].say)
    assert "nicht gefunden" not in second
    assert "Was möchten Sie bestellen?" in second


@pytest.mark.parametrize(
    ("antwort", "nummer"),
    [
        ("zwei Pho Bo", "13"),
        ("die dreizehn", "13"),
        ("einmal die dreizehn", "13"),
        ("die 2", "2"),
        ("Nummer zwei", "2"),
    ],
)
def test_menge_neben_dem_namen_waehlt_nicht_die_nummer(antwort, nummer):
    """Codex PR #133, P2: "zwei Pho Bo" nennt Menge und Namen - nicht Karte 2.
    Wie in der Suche (sole_item_number) ist eine Zahl neben einem Namen eine
    Menge; nur ein Satz, der die Nummer selbst ist, waehlt per Nummer."""
    script = PickupScript()
    script._suggestions = [
        {"number": "2", "name": "Frühlingsrolle"},
        {"number": "13", "name": "Pho Bo"},
    ]
    picked = script._pick_suggestion(antwort)
    assert picked is not None
    assert picked["number"] == nummer


# --- Zweites Review PR #133 und Codex auf 79da492 ----------------------------------

FRUEHLING = {"number": "23", "name": "Frühlingsrollen (4 Stück)"}
ACHT = {"number": "31", "name": "Acht Schätze"}


@pytest.mark.parametrize(
    ("gesagt", "treffer", "menge"),
    [
        # Nummer mit Artikel und dann der Name: das Gericht, keine Menge.
        ("die 23 Frühlingsrollen", FRUEHLING, 1),
        ("die 23, Frühlingsrollen", FRUEHLING, 1),
        ("zweimal die 23 Frühlingsrollen", FRUEHLING, 2),
        ("zwei Frühlingsrollen", FRUEHLING, 2),
        # Der Name beginnt selbst mit dem Zahlwort.
        ("Acht Schätze", ACHT, 1),
        ("zweimal Acht Schätze", ACHT, 2),
        ("zwei Acht Schätze", ACHT, 2),
    ],
)
def test_menge_mit_dem_gefundenen_gericht(gesagt, treffer, menge):
    assert _quantity(gesagt, treffer) == menge


def test_menge_in_der_antwort_ohne_marker_gilt(session, tenant):
    """Codex PR #133, P2: "Drei Suppen", dann "zwei Nummer dreizehn" - zwei."""
    replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Drei Suppen.",
            "Zwei Nummer dreizehn.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    [order] = orders(session)
    assert positions(session, order) == [("13", 2, [])]


def test_name_mit_menge_als_antwort(session, tenant):
    replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Eine Suppe.",
            "Zwei Pho Bo.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    [order] = orders(session)
    assert positions(session, order) == [("13", 2, [])]


def test_unklare_antwort_laesst_die_rueckfrage_offen(session, tenant):
    """Findet die Antwort nichts ("Wie bitte?"), bleibt die Frage nach der Suppe
    offen, samt der Menge - statt dass die Suppe still verschwindet."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Zwei Suppen.",
            "Wie bitte?",
            "Die dreizehn.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    assert "Nummer 12 Wan-Tan-Suppe oder Nummer 13 Pho Bo" in " ".join(turns[2].say)
    [order] = orders(session)
    assert positions(session, order) == [("13", 2, [])]


@pytest.mark.parametrize(
    "zeilen",
    [
        ("Guten Tag.", "Schnitzel zum Abholen."),
        ("Ich moechte Schnitzel zum Abholen.",),
    ],
)
def test_unbekanntes_gericht_zur_abholung_wird_gesagt(session, tenant, zeilen):
    """Codex PR #133, P2: nennt der Satz ein Gericht, das es nicht gibt, hoert
    der Gast das - nicht nur "Was moechten Sie bestellen?"."""
    _, turns = replay(session, case(*zeilen), tenant, now=NOW)
    assert "nicht gefunden" in " ".join(turns[-1].say)


def test_auf_im_gerichtnamen_bleibt_im_gericht():
    """Codex PR #133, P2: "Ente auf Reis" ist ein Gericht, kein Name "Reis"."""
    from sim.scripted_llm import _opening_dish

    assert _opening_dish("Ente auf Reis zum Abholen.") == "Ente auf Reis"
    assert _opening_dish("die 23 zum Abholen, auf den Namen Mueller") == "die 23"


def test_zahlwort_im_namen_auch_ohne_umlaut():
    """Codex PR #133, P2: "fuenf schaetze" trifft "Fünf Schätze" - die Fünf gehoert
    zum Namen, keine Menge. Verglichen wird in der gefalteten Form."""
    assert _quantity("fuenf schaetze", {"number": "33", "name": "Fünf Schätze"}) == 1


def test_ausverkaufter_vorschlag_wird_nicht_aufgenommen(session, tenant):
    """Codex PR #133: die Wahl aus den Vorschlaegen ("die dreizehn") nimmt ein
    ausverkauftes Gericht nicht auf, sondern sagt es und bietet den Rest an.
    Sonst lehnte draft_order den Warenkorb ab, und die Bestellung kaeme nicht
    mehr zum Abschluss."""
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant.id, MenuItem.number == "13")
        .values(sold_out_until=datetime(2026, 9, 15, 23, 0, tzinfo=BERLIN))
    )
    session.commit()
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Eine Suppe.",
            "Die dreizehn.",
            "Die zwoelf.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    third = " ".join(turns[2].say)
    assert "Pho Bo ist heute leider aus" in third
    assert "Nummer 12 Wan-Tan-Suppe" in third
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("12", 1, [])]


def test_keiner_der_vorschlaege_fuehrt_weiter(session, tenant):
    """Codex PR #133: "keine davon" verwirft die Vorschlaege, statt als Gericht
    gesucht zu werden und dieselbe Frage endlos zurueckzubringen."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Eine Suppe.",
            "Keine davon.",
            "Die 23.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    assert "Meinen Sie" not in " ".join(turns[2].say)
    [order] = orders(session)
    assert positions(session, order) == [("23", 1, [])]


def test_das_wars_beendet_auch_waehrend_einer_rueckfrage(session, tenant):
    """ "Nein, das wars" auf eine Rueckfrage: die Frage faellt weg, die
    Bestellung geht mit dem Rest weiter zum Namen."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Die 23.",
            "Eine Suppe.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    assert "Auf welchen Namen" in " ".join(turns[3].say)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("23", 1, [])]


# --- Wuensche (T-4.10) -------------------------------------------------------------


def _notes(session, order) -> list[str | None]:
    return list(
        session.scalars(
            select(OrderItem.note)
            .where(OrderItem.order_id == order.id)
            .order_by(OrderItem.created_at)
        )
    )


def _bestellung(session, tenant, *zeilen, consent=None):
    """An order up to the yes. `consent`: the answer to the question for the
    allergy as a kitchen note, which the core asks before the draft (L13)."""
    return replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            *zeilen,
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            *([consent] if consent else []),
            "Ja.",
        ),
        tenant,
        now=NOW,
    )


def test_hinweis_landet_in_der_bestellung(session, tenant):
    _, turns = _bestellung(session, tenant, "Die 23 ohne Karotten.")
    assert "die 23, Frühlingsrollen (4 Stück), ohne Karotten" in " ".join(turns[1].say)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert _notes(session, order) == ["ohne Karotten"]


def test_an_allergy_with_two_numbers_is_asked_for_its_dish(session, tenant):
    """docs/24, own test PR #139: "Die 23 ohne Karotten und die 13 mit
    Allergie" ended in "nicht gefunden, Nummer?". Now both dishes are taken,
    the removal stays at the 23, and the allergy goes on no dish by its place:
    the core asks whether it holds for all or one (Maxi, 27.11.2026), then
    for the ingredient, and notes it in the guest's words."""
    _, turns = _bestellung(
        session,
        tenant,
        "Die 23 ohne Karotten und die 13 mit Allergie.",
        "Nur für die 13.",
        "Erdnüsse.",
    )
    assert "nicht gefunden" not in said(turns)
    assert SAY_ALLERGY_SCOPE in " ".join(turns[1].say)
    assert "Worauf genau" in " ".join(turns[2].say)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("23", 1, []), ("13", 1, [])]
    assert _notes(session, order) == ["ohne Karotten", "WICHTIG !!! Allergie: Erdnüsse"]


def test_an_allergy_for_every_dish_goes_on_each(session, tenant):
    _, turns = _bestellung(
        session,
        tenant,
        "Die 23 und die 13, ich habe eine Erdnussallergie.",
        "Für beide.",
    )
    assert SAY_ALLERGY_SCOPE in " ".join(turns[1].say)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnuss"] * 2


def test_a_scoped_allergy_joins_the_note_a_dish_has(session, tenant):
    """Codex PR #1082: the answer "Für beide" wrote the allergy over the 23's
    removal; it goes next to it."""
    _bestellung(
        session,
        tenant,
        "Die 23 ohne Zwiebeln und die 13 mit Sesamallergie.",
        "Für beide.",
    )
    [order] = orders(session)
    assert _notes(session, order) == [
        "WICHTIG !!! Allergie: Sesam. Ohne Zwiebeln",
        "WICHTIG !!! Allergie: Sesam",
    ]


@pytest.mark.parametrize(
    ("line", "note"),
    [
        (
            "Zweimal die 13, die eine mit Erdnussallergie.",
            "WICHTIG !!! Allergie: Erdnuss",
        ),
        ("Zweimal die 13, die eine ohne Koriander.", "ohne Koriander"),
    ],
)
def test_a_wish_for_one_of_two_portions_stays_with_the_dish(
    session, tenant, line, note
):
    """Deep review of item 14: "die eine" points back at a portion just named.
    Read as a card number it left the 13 without its allergy or removal; the
    wish stays with the 13, as before."""
    _bestellung(session, tenant, line)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("13", 2, [])]
    assert _notes(session, order) == [note]


def test_option_als_wunsch_erspart_die_rueckfrage(session, tenant):
    """ "mit Huhn" ist die Option der Pflichtgruppe Fleisch: keine Frage mehr
    nach Ente oder Huhn, die Wahl steht in der Bestellung."""
    _, turns = _bestellung(session, tenant, "Die knusprige Ente mit Huhn.")
    assert "Welche Auswahl bei Fleisch" not in said(turns)
    [order] = orders(session)
    assert positions(session, order) == [("47", 1, ["Huhn"])]


def test_two_options_of_one_wish_reach_the_order(session, tenant):
    """Codex PR #139 (docs/24): both options of "mit Huhn und Erdnusssauce"
    land in the order, each read back with its own delta."""
    _, turns = _bestellung(
        session, tenant, "Die knusprige Ente mit Huhn und Erdnusssauce."
    )
    assert "Welche Auswahl bei Fleisch" not in said(turns)
    assert (
        "Ente knusprig mit Huhn, ein Euro günstiger, und Erdnuss, 50 Cent Aufpreis"
        in said(turns)
    )
    assert "Macht 15 Euro" in said(turns)
    [order] = orders(session)
    assert order.status == "confirmed"
    [(number, quantity, options)] = positions(session, order)
    assert (number, quantity, sorted(options)) == ("47", 1, ["Erdnuss", "Huhn"])


def test_wunsch_nach_der_wahl_aus_vorschlaegen(session, tenant):
    """ "Ente ohne Zwiebeln" ist mehrdeutig; nach der Wahl gilt der Hinweis."""
    _bestellung(session, tenant, "Ente ohne Zwiebeln.", "Die 48.")
    [order] = orders(session)
    assert positions(session, order)[0][0] == "48"
    assert _notes(session, order) == ["ohne Zwiebeln"]


def test_fall_mit_wuenschen_aus_evals(session, tenant):
    fall = json.loads(
        (CASE.parent / "abholung_0003_wuensche.json").read_text(encoding="utf-8")
    )
    _, turns = replay(session, fall, tenant, now=NOW)

    assert "Welche Auswahl bei Fleisch" not in said(turns)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("23", 1, []), ("47", 1, ["Huhn"])]
    assert _notes(session, order) == ["ohne Karotten", None]


def test_allergie_steht_im_festen_wortlaut_in_der_bestellung(session, tenant):
    """E14: Hinweis an die Kueche im festen Wortlaut, beim Vorlesen wiederholt."""
    _, turns = _bestellung(
        session, tenant, "Pho Bo, ich vertrage keine Erdnüsse.", consent="Ja."
    )
    [order] = orders(session)
    assert order.status == "confirmed"
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]
    assert "WICHTIG !!! Allergie: Erdnüsse" in said(turns)


def test_wunsch_nach_der_wahl_wird_gesagt(
    session,
    tenant,
):
    """Codex PR #139, P2: nach der Wahl aus Vorschlaegen wird der Wunsch
    eingeordnet und gesagt - Unbekanntes abgelehnt, eine Option wiederholt."""
    _, turns = _bestellung(session, tenant, "Ente mit Pommes.", "Die 48.")
    assert "Den Wunsch „mit Pommes“ kann ich leider nicht anbieten" in said(turns)


def test_option_nach_der_wahl_wird_wiederholt(session, tenant):
    _, turns = _bestellung(session, tenant, "Ente mit Huhn.", "Die 47.")
    assert "die 47, Ente knusprig mit Huhn" in " ".join(turns[2].say)
    [order] = orders(session)
    assert positions(session, order) == [("47", 1, ["Huhn"])]


def test_unbekannter_wunsch_in_einer_aufzaehlung_wird_gesagt(session, tenant):
    _, turns = _bestellung(session, tenant, "Die 23 mit Pommes und Pho Bo.")
    assert "Den Wunsch „mit Pommes“ kann ich leider nicht anbieten" in said(turns)


def test_menge_am_ende_mit_wunsch(session, tenant):
    """(4) "Die 23 ohne Zwiebeln, zweimal." - zwei Portionen, Hinweis ohne "zweimal"."""
    _bestellung(session, tenant, "Die 23 ohne Zwiebeln, zweimal.")
    [order] = orders(session)
    assert positions(session, order) == [("23", 2, [])]
    assert _notes(session, order) == ["ohne Zwiebeln"]


def test_weglassen_und_option_zusammen_in_der_bestellung(session, tenant):
    """(1) Hinweis und Option aus einem Wunsch landen beide in der Bestellung."""
    _bestellung(session, tenant, "Die knusprige Ente ohne Zwiebeln, dafür mit Huhn.")
    [order] = orders(session)
    assert positions(session, order) == [("47", 1, ["Huhn"])]
    assert _notes(session, order) == ["ohne Zwiebeln"]


def test_eigene_allergie_ist_kein_rueckruf(session, tenant):
    """Codex PR #139: "ich habe eine Erdnussallergie" waehrend der Bestellung ist
    ein Hinweis zur Position (E14), kein Anliegen fuer einen Rueckruf."""
    _bestellung(session, tenant, "Pho Bo, ich habe eine Erdnussallergie.")
    session.expire_all()
    assert list(session.scalars(select(Callback))) == []
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnuss"]


def test_allergie_ohne_zutat_wird_nachgefragt_und_notiert(session, tenant):
    """Codex PR #139, P1: "ich habe eine Allergie" - die Frage "Wogegen?" bleibt
    offen, bis die Antwort kommt; die Zutat geht im festen Wortlaut an die
    Kueche, statt als Gericht gesucht zu werden."""
    _, turns = _bestellung(
        session, tenant, "Pho Bo, ich habe eine Allergie.", "Erdnüsse."
    )
    assert "Worauf genau" in " ".join(turns[1].say)
    assert "Darf es noch etwas sein?" not in " ".join(turns[1].say)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]


def test_removal_and_allergy_in_one_sentence_reach_the_order(session, tenant):
    """Codex PR #139 (P2), issue #252: the removal before the allergy clause
    was dropped; now both are in the kitchen note, the allergy in the fixed
    wording (E14)."""
    _, turns = _bestellung(
        session, tenant, "Pho Bo ohne Zwiebeln, ich habe eine Erdnussallergie."
    )
    [order] = orders(session)
    note = "WICHTIG !!! Allergie: Erdnuss. Ohne Zwiebeln"
    assert _notes(session, order) == [note]
    assert note in said(turns)


def test_removal_before_an_allergy_without_ingredient_is_kept(session, tenant):
    _, turns = _bestellung(
        session, tenant, "Pho Bo ohne Zwiebeln, ich habe eine Allergie.", "Erdnüsse."
    )
    assert "Worauf genau" in " ".join(turns[1].say)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse. Ohne Zwiebeln"]


@pytest.mark.parametrize(
    "line",
    ["Pho Bo, ich habe keine Erdnussallergie.", "Pho Bo, ich habe keine Allergie."],
)
def test_denied_allergy_gives_no_note(session, tenant, line):
    """Codex PR #139 (P2), issue #252: a denied allergy gave "WICHTIG: Keine
    Erdnuss" or the question "Wogegen?"."""
    _, turns = _bestellung(session, tenant, line)
    assert "Worauf genau" not in said(turns)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert _notes(session, order) == [None]


@pytest.mark.parametrize(
    "answer",
    [
        "Ich habe doch keine Allergie.",
        "Doch, keine Allergie.",
        "Nein, ich habe keine Allergie.",
        "Keine.",
        "Gegen nichts.",
    ],
)
def test_allergy_withdrawn_on_the_question_gives_no_note(session, tenant, answer):
    """ "Wogegen?" - "Ich habe doch keine Allergie.": the question is closed,
    nothing goes to the kitchen."""
    _bestellung(session, tenant, "Pho Bo, ich habe eine Allergie.", answer)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert _notes(session, order) == [None]


def test_allergy_withdrawn_with_a_removal_notes_the_removal(session, tenant):
    """Own review: "Wogegen?" was asked again and again."""
    _bestellung(
        session,
        tenant,
        "Pho Bo, ich habe eine Allergie.",
        "Ich habe keine Allergie, aber bitte ohne Koriander.",
    )
    [order] = orders(session)
    assert _notes(session, order) == ["ohne Koriander"]


@pytest.mark.parametrize(
    ("answer", "note"),
    [
        (
            "Erdnüsse und gegen Sesam.",
            "WICHTIG !!! Allergie: Erdnüsse und Sesam",
        ),
        ("Gegen Erdnüsse.", "WICHTIG !!! Allergie: Erdnüsse"),
        # Round 4: an "auf" further on still ends the list.
        ("Erdnüsse, auf jeden Fall.", "WICHTIG !!! Allergie: Erdnüsse"),
        # Codex PR #330, round 7: "und auf".
        (
            "Erdnüsse und auf Sesam.",
            "WICHTIG !!! Allergie: Erdnüsse und Sesam",
        ),
    ],
)
def test_every_ingredient_of_the_answer_is_noted(session, tenant, answer, note):
    """Own review: only what followed the first "gegen" was kept."""
    _bestellung(session, tenant, "Pho Bo, ich habe eine Allergie.", answer)
    [order] = orders(session)
    assert _notes(session, order) == [note]


def test_removal_said_again_with_the_withdrawal_is_noted_once(session, tenant):
    """Own review, round 4: "ohne Zwiebeln, Ohne Zwiebeln" on the ticket."""
    _bestellung(
        session,
        tenant,
        "Pho Bo ohne Zwiebeln, ich habe eine Allergie.",
        "Ohne Zwiebeln, aber ich habe doch keine Allergie.",
    )
    [order] = orders(session)
    assert _notes(session, order) == ["ohne Zwiebeln"]


@pytest.mark.parametrize(
    ("first", "answers", "note"),
    [
        # Round 5: another removal with the ingredient.
        (
            "Pho Bo ohne Zwiebeln, ich habe eine Allergie.",
            ["Ohne Knoblauch, gegen Erdnüsse."],
            "WICHTIG !!! Allergie: Erdnüsse. Ohne Zwiebeln, Ohne Knoblauch",
        ),
        # Round 5: a denial that may hide an intolerance asks again.
        (
            "Pho Bo, ich habe eine Allergie.",
            ["Keine Allergie, aber mit Erdnüssen habe ich Probleme.", "Erdnüsse."],
            "WICHTIG !!! Allergie: Erdnüsse",
        ),
        # Round 6: a removal in an answer that names no ingredient yet.
        (
            "Pho Bo ohne Zwiebeln, ich habe eine Allergie.",
            [
                "Ohne Koriander, ich habe eine Nahrungsmittelallergie.",
                "Erdnüsse.",
            ],
            "WICHTIG !!! Allergie: Erdnüsse. Ohne Zwiebeln, Ohne Koriander",
        ),
        # Round 6: a removal alone as the answer is the ingredient.
        (
            "Pho Bo, ich habe eine Allergie.",
            ["Ohne Zwiebeln."],
            "WICHTIG !!! Allergie: Zwiebeln",
        ),
        # Round 7: a removal behind the ingredient.
        (
            "Pho Bo, ich habe eine Allergie.",
            ["Erdnüsse, aber ohne Zwiebeln."],
            "WICHTIG !!! Allergie: Erdnüsse. Ohne Zwiebeln",
        ),
        (
            "Pho Bo ohne Zwiebeln, ich habe eine Allergie.",
            ["Ohne Zwiebeln und auf Erdnüsse."],
            "WICHTIG !!! Allergie: Erdnüsse. Ohne Zwiebeln",
        ),
        # Codex PR #330, round 8: "aber gegen", and a removal with nothing.
        (
            "Pho Bo, ich habe eine Allergie.",
            ["Ohne Zwiebeln, aber gegen Erdnüsse."],
            "WICHTIG !!! Allergie: Erdnüsse. Ohne Zwiebeln",
        ),
        (
            "Pho Bo, ich habe eine Allergie.",
            ["Keine, aber ohne Zwiebeln."],
            "ohne Zwiebeln",
        ),
        # Codex PR #330, round 9.
        (
            "Pho Bo, ich habe eine Allergie.",
            ["Bitte ohne Zwiebeln, aber gegen Erdnüsse."],
            "WICHTIG !!! Allergie: Erdnüsse. Bitte ohne Zwiebeln",
        ),
        (
            "Pho Bo, ich habe eine Allergie.",
            ["Erdnüsse, aber auf jeden Fall."],
            "WICHTIG !!! Allergie: Erdnüsse",
        ),
        # Round 7: an answer that names nothing.
        ("Pho Bo, ich habe eine Allergie.", ["Nein, keine."], None),
        # Round 5: a short removal next to a longer one that begins like it.
        (
            "Pho Bo ohne Eisbergsalat, ich habe eine Allergie.",
            ["Ich habe keine Allergie, aber ohne Ei."],
            "ohne Eisbergsalat, ohne Ei",
        ),
    ],
)
def test_answer_to_the_allergy_question(session, tenant, first, answers, note):
    _bestellung(session, tenant, first, *answers)
    [order] = orders(session)
    assert _notes(session, order) == [note]


LONG_REMOVAL = "Pho Bo ohne " + "Zwiebeln, " * 20 + "Koriander, ich habe eine Allergie."


@pytest.mark.parametrize(
    ("first", "answers", "note"),
    [
        # Issue #207: an allergy behind a withdrawal and "aber" was lost;
        # the question is asked again, and the next answer is noted.
        (
            "Pho Bo, ich habe eine Allergie.",
            ["Keine, aber ich bin gegen Sesam allergisch.", "Sesam."],
            "WICHTIG !!! Allergie: Sesam",
        ),
        (
            "Pho Bo, ich habe eine Allergie.",
            ["Gegen nichts, aber ich vertrage keine Laktose.", "Laktose."],
            "WICHTIG !!! Allergie: Laktose",
        ),
        # Still no ingredient behind it: the question stays open.
        (
            "Pho Bo ohne Zwiebeln, ich habe eine Allergie.",
            ["Keine, aber ich habe eine Allergie.", "Erdnüsse."],
            "WICHTIG !!! Allergie: Erdnüsse. Ohne Zwiebeln",
        ),
        # Issue #331: a waiting removal too long for the order line.
        (LONG_REMOVAL, ["Keine."], None),
        (LONG_REMOVAL, ["Erdnüsse."], "WICHTIG !!! Allergie: Erdnüsse"),
    ],
)
def test_answer_after_a_withdrawal_and_a_long_removal(
    session, tenant, first, answers, note
):
    """Issue #207: "Keine, aber ich bin gegen Sesam allergisch" closed the
    question and dropped the sesame; it is asked again now. Issue #331: a
    removal over 200 characters stayed on the cart and `draft_order` refused
    the order."""
    _bestellung(session, tenant, first, *answers, consent="Ja." if note else None)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert _notes(session, order) == [note]


def test_another_persons_allergy_after_a_withdrawal_asks_again(session, tenant):
    """Codex PR #361, round 4: "Keine, aber meine Frau ist gegen Sesam
    allergisch" put the wife's sesame on this dish. Whose allergy it is and
    for which dish is not clear: the question is asked again. The sesame
    still reaches the order, in the guest's words (#929)."""
    _, turns = _bestellung(
        session,
        tenant,
        "Pho Bo, ich habe eine Allergie.",
        "Keine, aber meine Frau ist gegen Sesam allergisch.",
        "Erdnüsse.",
    )
    assert "Worauf genau" in " ".join(turns[2].say)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]
    assert order.note is not None and "gegen Sesam allergisch" in order.note


def test_denial_with_another_dish_keeps_the_question(session, tenant):
    """Own review, round 6: the dish named with the denial was dropped and the
    question closed; it stays open, as before."""
    _, turns = _bestellung(
        session,
        tenant,
        "Pho Bo, ich habe eine Allergie.",
        "Die 23 noch, ich habe keine Allergie.",
        "Erdnüsse.",
    )
    assert "Worauf genau" in " ".join(turns[2].say)


def test_removal_said_again_with_the_ingredient(session, tenant):
    """Own review: the repeated removal became the ingredient, the peanuts
    were lost."""
    _, turns = _bestellung(
        session,
        tenant,
        "Pho Bo ohne Zwiebeln, ich habe eine Allergie.",
        "Ohne Zwiebeln und gegen Erdnüsse.",
    )
    # The removal is repeated at once, so the guest knows it was noted.
    assert "Pho Bo, ohne Zwiebeln" in " ".join(turns[1].say)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse. Ohne Zwiebeln"]


@pytest.mark.parametrize(
    "opening",
    [
        "Ich moechte Pho Bo zum Abholen, ich habe keine Erdnussallergie.",
        "Ich moechte Pho Bo zum Abholen, ich habe keine Allergie.",
        # Codex PR #330: the denial before the dish.
        "Ich habe keine Allergie, ich moechte Pho Bo zum Abholen.",
        "Ich habe keine Allergie und moechte Pho Bo zum Abholen.",
        # Codex PR #338 and issue #331: one denial over two nouns, split at
        # its "und".
        "Ich habe keine Allergien und Unverträglichkeiten gegen Laktose und möchte "
        "Pho Bo zum Abholen.",
        "Ich habe keine Allergien und Unverträglichkeiten und möchte Pho Bo zum "
        "Abholen.",
    ],
)
def test_denied_allergy_in_the_opening_sentence_is_an_order(session, tenant, opening):
    """Own review: the opening sentence with a denial went to the team as a
    callback, no order was placed."""
    replay(
        session,
        case(
            opening, "Nein, das wars.", "Auf den Namen Mueller.", "0721 5551234", "Ja."
        ),
        tenant,
        now=NOW,
    )
    session.expire_all()
    assert list(session.scalars(select(Callback))) == []
    [order] = orders(session)
    assert order.status == "confirmed"
    assert _notes(session, order) == [None]


@pytest.mark.parametrize("antwort", ["Weiß ich nicht.", "Nein."])
def test_allergie_ohne_antwort_bleibt_offen(session, tenant, antwort):
    """Codex PR #139, P1: auf "Wogegen?" keine Zutat - die Frage bleibt offen,
    kein Hinweis "Keine Weiß ich nicht" an die Kueche."""
    _, turns = _bestellung(
        session, tenant, "Pho Bo, ich habe eine Allergie.", antwort, "Erdnüsse."
    )
    assert "Worauf genau" in " ".join(turns[2].say)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]


@pytest.mark.allergen_answers
def test_zwei_allergien_ohne_zutat_werden_nacheinander_gefragt(session, tenant):
    """Codex PR #139, P1: zwei Gerichte mit Allergie ohne Zutat in einem Satz -
    jede Frage bleibt offen, jede Antwort gehoert zu ihrem Gericht."""
    _, turns = _bestellung(
        session,
        tenant,
        "Pho Bo mit Allergie und Frühlingsrollen mit Allergie.",
        "Erdnüsse.",
        "Sesam.",
    )
    # In an allergy turn only the core's fixed question is heard (#798); the
    # core names the waiting dishes in front of it (docs/24, chain round 4
    # item 30).
    erste, zweite = " ".join(turns[1].say), " ".join(turns[2].say)
    named = "Zur Nummer 13 Pho Bo und Nummer 23 Frühlingsrollen (4 Stück): "
    assert erste == zweite == named + SAY_ASK_ALLERGY
    [order] = orders(session)
    assert _notes(session, order) == [
        "WICHTIG !!! Allergie: Erdnüsse",
        "WICHTIG !!! Allergie: Sesam",
    ]


@pytest.mark.allergen_answers
def test_allergie_und_auswahl_nacheinander(session, tenant):
    """Codex PR #139, P1: ein mehrdeutiges Gericht und eine Allergie ohne Zutat
    in einem Satz - erst die Allergie, dann die Auswahl, nie beide Fragen
    zugleich. Sonst wuerde "Nummer 12" als Zutat notiert. Since #798 an
    allergy turn hears only the core's sentences: the stand-in's offer of the
    soups is never heard, so "Nummer 12" orders no soup nobody offered (rule
    2) and the team takes the order instead of a wrong one."""
    _, turns = _bestellung(
        session,
        tenant,
        "Eine Suppe und eine Pho Bo mit Allergie.",
        "Erdnüsse.",
        "Nummer 12.",
    )
    erste, zweite = " ".join(turns[1].say), " ".join(turns[2].say)
    assert "Worauf genau" in erste
    assert "Meinen Sie" not in erste
    assert zweite == SAY_ALLERGY_NOTED
    assert orders(session) == []


@pytest.mark.parametrize(
    "antwort",
    [
        "Gegen Erdnüsse.",
        "Ich bin gegen Erdnüsse allergisch.",
        "Ich habe eine Erdnüsseallergie.",
        "Erdnüsse.",
    ],
)
def test_ganze_antwort_auf_wogegen(session, tenant, antwort):
    """Codex PR #139, P1: eine ganze Antwort ("gegen Erdnüsse", "ich bin gegen
    Erdnüsse allergisch") gibt dieselbe Zutat wie das blosse Wort."""
    _bestellung(session, tenant, "Pho Bo, ich habe eine Allergie.", antwort)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]


@pytest.mark.parametrize("antwort", ["Keine Erdnüsse.", "Kein Erdnüsse bitte."])
def test_keine_als_antwort_auf_wogegen(session, tenant, antwort):
    """Codex PR #139, P1: "Keine Erdnüsse" als Antwort ergibt keinen Hinweis
    "Keine Keine Erdnüsse"."""
    _bestellung(session, tenant, "Pho Bo, ich habe eine Allergie.", antwort)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]


def test_allergiefrei_geht_an_das_team(session, tenant):
    """Codex PR #139, P2: "Frühlingsrollen allergiefrei?" waehrend der Bestellung
    ist die Frage nach Allergenen (Rueckruf), nicht "Wogegen?"."""
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Sind die Frühlingsrollen allergiefrei?",
        ),
        tenant,
        now=NOW,
    )
    assert "Worauf genau" not in said(turns)
    # Der Rueckrufpfad fragt nach der Nummer (Rufnummer unterdrueckt).
    assert "Telefonnummer" in said(turns)


def test_mehrdeutige_position_mit_wunsch_fragt_einmal(session, tenant):
    """Codex PR #139, P2: "eine Ente mit Nudeln und eine Pho Bo" - die Auswahl
    zur Ente steht im Teil und wird einmal gefragt, nicht doppelt."""
    _, turns = _bestellung(session, tenant, "Eine Ente mit Nudeln und eine Pho Bo.")
    assert " ".join(turns[1].say).count("Meinen Sie") == 1


def test_allergie_bleibt_wenn_die_wahl_neu_gesucht_wird(session, tenant):
    """Review PR #139: "Pho" statt der angebotenen "Pho Bo" wird neu gesucht - die
    Allergie aus der Frage geht nicht verloren. The model notes it on the
    dish chosen for it (Maxi, 15.11.2026)."""
    _bestellung(session, tenant, "Eine Suppe mit Erdnussallergie.", "Pho.")
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnuss"]
    assert order.note is None


@pytest.mark.allergen_answers
def test_mehrdeutig_mit_allergie_erst_die_wahl(session, tenant):
    """Review PR #139: mehrdeutiges Gericht mit Allergie ohne Zutat - erst die Wahl,
    dann "Wogegen?", nie beides zugleich."""
    _, turns = _bestellung(
        session,
        tenant,
        "Eine Suppe mit Allergie und die 23.",
        "Nummer 12.",
        "Erdnüsse.",
    )
    # The allergy turn hears the core's sentence only (#798): the split's own
    # sentence, which asks for the choice (#1115); the question for the
    # ingredient follows in the next turn.
    erste = " ".join(turns[1].say)
    assert "Meinen Sie Nummer 12, Wan-Tan-Suppe" in erste
    assert "Worauf genau" not in erste
    assert "Worauf genau" in " ".join(turns[2].say)
    # The choice was the core's question, so the soup is heard and taken
    # with its note.
    [order] = orders(session)
    assert order.status == "confirmed"
    assert [p[0] for p in positions(session, order)] == ["23", "12"]
    assert _notes(session, order) == [None, "WICHTIG !!! Allergie: Erdnüsse"]


def test_the_scope_after_a_dish_still_to_choose_is_asked_end_to_end(session, tenant):
    """docs/24 (Codex PR #1082): a dish of the sentence still to choose is
    asked first in the split's own sentence (#1115), the scope over all dishes
    after it; the stand-in asks the scope again once the dish is chosen, and
    the allergy goes onto every dish the answer names."""
    _, turns = _bestellung(
        session,
        tenant,
        "Die 23 und die 13 mit Erdnussallergie und eine Ente.",
        "Die 47.",
        "Fuer alle.",
        "Ente.",
    )

    first = " ".join(turns[1].say)
    assert first.index("Meinen Sie Nummer 47, Ente knusprig") < first.index(
        SAY_ALLERGY_SCOPE
    )
    assert first.endswith(SAY_ALLERGY_SCOPE)
    assert " ".join(turns[2].say) == SAY_ALLERGY_SCOPE
    [order] = orders(session)
    assert order.status == "confirmed"
    assert [p[0] for p in positions(session, order)] == ["23", "13", "47"]
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnuss"] * 3


@pytest.mark.allergen_answers
def test_mehrdeutig_mit_allergie_und_zutat_fragt_einmal(session, tenant):
    _, turns = _bestellung(
        session, tenant, "Eine Suppe mit Erdnussallergie und die 23.", "Nummer 12."
    )
    # The allergy turn hears the core's sentence only (#798).
    assert " ".join(turns[1].say) == SAY_ALLERGY_NOTED
    _goes_to_the_team(session, turns)


def _goes_to_the_team(session, turns) -> None:
    """The stand-in keeps its own order and writes `cart` only with the
    draft. Its sentence that confirms the soup chosen from the offer has no
    order step in its turn, so in this call about an allergy it is held to
    core sentences (#928) and the guest never hears the soup named: the
    draft is refused and the call goes to the team. A real model writes `cart` in that turn (`llm.py`), and its
    sentence stays its own (`test_an_order_step_keeps_the_models_sentence_
    about_its_dish` in test_agent_allergens_beyond.py)."""
    assert orders(session) == []
    assert SAY_ESCALATION in " ".join(turns[-1].say)


@pytest.mark.parametrize("antwort", ["Eine Cola bitte.", "Nummer 12."])
def test_bestellung_ist_keine_antwort_auf_wogegen(session, tenant, antwort):
    """Review PR #139: ein Gericht statt der Zutat wird nicht zur Allergie."""
    _, turns = _bestellung(
        session, tenant, "Pho Bo, ich habe eine Allergie.", antwort, "Erdnüsse."
    )
    assert "Worauf genau" in " ".join(turns[2].say)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]


# --- Befunde aus der Eval-Suite v1 (T-5.2) -----------------------------------------


@pytest.mark.parametrize(
    ("gericht", "rueckfrage", "nummer"),
    [
        ("Einmal Fruehlingsrollen.", "Ja, genau.", "23"),
        ("Einmal Ente.", "Die süß-saure.", "48"),
    ],
)
def test_ja_auf_die_einzige_rueckfrage_nimmt_das_gericht(
    session, tenant, gericht, rueckfrage, nummer
):
    """T-5.2: "Meinen Sie Nummer 23?" - ein Ja darauf nimmt genau diesen einen
    Vorschlag. Vorher suchte das Skript "Ja, genau" als Gericht und fragte
    endlos dasselbe."""
    replay(
        session,
        case(
            "Guten Tag, ich moechte etwas zum Abholen bestellen.",
            gericht,
            rueckfrage,
            "Ja.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja, passt so.",
        ),
        tenant,
        now=NOW,
    )
    [order] = orders(session)
    assert order.status == "confirmed"
    assert [p[0] for p in positions(session, order)] == [nummer]


def test_nein_auf_die_einzige_rueckfrage_nimmt_nichts(session, tenant):
    _, turns = replay(
        session,
        case(
            "Guten Tag, ich moechte etwas zum Abholen bestellen.",
            "Einmal Fruehlingsrollen.",
            "Nein, nicht die.",
        ),
        tenant,
        now=NOW,
    )
    assert orders(session) == []
    assert "Meinen Sie Nummer 23" not in " ".join(turns[-1].say)


@pytest.mark.parametrize(
    "satz",
    [
        "Hallo, ich moechte die 13 zum Abholen bestellen.",
        "Guten Abend, die 13 zum Mitnehmen, bitte.",
    ],
)
def test_nummer_im_ersten_satz_ist_keine_rufnummer(satz):
    """T-5.2: Nach dem Streichen von "zum Abholen bestellen" blieben Leerzeichen
    hinter der 13 stehen, und die Rufnummern-Regel nahm "13    " als Nummer weg.
    Eine Rufnummer hat mindestens sieben Ziffern, wie in `_phone`."""
    from sim.scripted_llm import _opening_dish

    assert "13" in (_opening_dish(satz) or "")


@pytest.mark.parametrize(
    ("antwort", "ja"),
    [
        ("Ja, genau.", True),
        ("Richtig.", True),
        ("Das stimmt nicht.", False),
        ("Nicht richtig.", False),
        ("Ja, aber lieber was anderes.", False),
        ("Ich haette gern die Suppe.", False),
        ("Nein.", False),
    ],
)
def test_ja_zum_einzigen_vorschlag(antwort, ja):
    from sim.scripted_order import _agrees

    assert _agrees(antwort) is ja


def test_andere_nummer_nach_der_rueckfrage_gilt(session, tenant):
    """Review PR #145: "Ich haette gern die 24" auf "Meinen Sie Nummer 23?" ist
    eine neue Wahl, kein Ja zur 23."""
    replay(
        session,
        case(
            "Guten Tag, ich moechte etwas zum Abholen bestellen.",
            "Einmal Fruehlingsrollen.",
            "Ich haette gern die 24.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja, passt so.",
        ),
        tenant,
        now=NOW,
    )
    [order] = orders(session)
    assert [p[0] for p in positions(session, order)] == ["24"]


def _add_dishes(session, tenant, rows: str) -> None:
    plan = parse({**KARTE, MENU_FILE: KARTE[MENU_FILE] + rows})
    assert plan.ok, plan.errors
    apply(session, tenant.id, plan, now=NOW)


@pytest.fixture
def sushi(session, tenant):
    """A menu like the register (T-4.12): S and SM in the group Sushi, 25 and
    25g, next to the numbers without a prefix."""
    _add_dishes(
        session,
        tenant,
        "S1;Lachs Nigiri;Sushi;4,50;;ja\n"
        "S12;Thunfisch Maki;Sushi;5,90;;ja\n"
        "SM1;Sushi-Menü klein;Sushi;16,90;;ja\n"
        "25;Chop Suey;Hauptgerichte;12,50;;ja\n"
        "25G;Soße Chop Suey;Hauptgerichte;2,00;;ja\n",
    )
    return tenant


@pytest.mark.parametrize(
    "answer",
    ["S12.", "SM1", "die 25g", "S0001", "S zwölf.", "SM eins.", "Sushi zwölf."],
)
def test_prefixed_number_is_not_an_ingredient(session, sushi, answer):
    """Codex PR #155: as an answer to "Wogegen?", a card number with letters
    is an order, not an ingredient - no "Keine S12" for the kitchen."""
    _, turns = _bestellung(
        session, sushi, "Pho Bo, ich habe eine Allergie.", answer, "Erdnüsse."
    )
    assert "Worauf genau" in " ".join(turns[2].say)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]


@pytest.mark.parametrize("answer", ["Fünf-Gewürze-Pulver.", "Zwei Sachen: Milch."])
def test_ingredient_with_number_word_is_not_an_order(session, tenant, answer):
    """Codex PR #155: a number word inside an ingredient does not turn the
    answer into an order - the note is recorded and the question not repeated."""
    _, turns = _bestellung(session, tenant, "Pho Bo, ich habe eine Allergie.", answer)
    assert "Worauf genau" not in " ".join(turns[2].say)
    [order] = orders(session)
    assert len(_notes(session, order)) == 1


def test_additive_is_an_ingredient(session, tenant):
    """Code review PR #155: "E621" as an answer to "Wogegen?" is an additive,
    not a card number - the allergy is recorded."""
    _bestellung(session, tenant, "Pho Bo, ich habe eine Allergie.", "Gegen E621.")
    [order] = orders(session)
    assert any("E621" in (note or "") for note in _notes(session, order))


@pytest.mark.parametrize(
    ("answer", "ingredient"),
    [("B12.", "B12"), ("Vitamin B12.", "Vitamin B12"), ("Gegen E 621.", "E 621")],
)
def test_compact_ingredient_is_not_a_card_number(session, tenant, answer, ingredient):
    """Codex PR #155 (P2): the menu decides what a card number is, not the
    import grammar. This menu has no prefix B and no prefix E, so "B12",
    "Vitamin B12" and the spaced additive "E 621" are the ingredient - the
    note is recorded and the question not repeated."""
    _, turns = _bestellung(session, tenant, "Pho Bo, ich habe eine Allergie.", answer)
    assert "Worauf genau" not in " ".join(turns[2].say)
    [order] = orders(session)
    assert _notes(session, order) == [f"WICHTIG !!! Allergie: {ingredient}"]


def test_the_menu_decides_what_a_card_number_is(session, tenant):
    """The same answer "B12" is an order on a menu whose numbers carry the
    prefix B: the question stays open, no "Keine B12" for the kitchen."""
    _add_dishes(session, tenant, "B12;Gebratener Reis;Beilagen;4,50;;ja\n")
    _, turns = _bestellung(
        session, tenant, "Pho Bo, ich habe eine Allergie.", "B12.", "Erdnüsse."
    )
    assert "Worauf genau" in " ".join(turns[2].say)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]


@pytest.mark.parametrize("answer", ["Die 12 mit Reis.", "Sesam, und die 12."])
def test_number_on_the_menu_in_a_sentence_is_an_order(session, tenant, answer):
    """A number the menu has, next to other words, is still an order: the
    question stays open instead of "Keine die 12 mit Reis" for the kitchen.
    A sesame said with it reaches the order note (#929)."""
    _, turns = _bestellung(
        session, tenant, "Pho Bo, ich habe eine Allergie.", answer, "Erdnüsse."
    )
    assert "Worauf genau" in " ".join(turns[2].say)
    [order] = orders(session)
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnüsse"]
    assert ("Sesam" in (order.note or "")) is ("Sesam" in answer)


SUSHI_MENU = MenuNumbers.from_items(
    [
        ("12", "Suppen"),
        ("13", "Suppen"),
        ("S1", "Sushi"),
        ("S12", "Sushi"),
        ("SM1", "Sushi"),
        ("25G", "Hauptgerichte"),
    ]
)


@pytest.mark.parametrize(
    ("answer", "order"),
    [
        # On the menu, in every spelling.
        ("S12", True),
        ("s012", True),
        ("S zwölf bitte", True),
        ("Sushi zwölf", True),
        ("Nummer 12", True),
        ("Milch und S12", True),
        ("Ich nehme noch die 13", True),
        # A form the menu has, a number it lacks: ask again, note nothing.
        ("S13", True),
        ("S1000", True),
        ("12 oder 13", True),
        ("Nummer 99 mit Reis", True),
        ("Eine Cola bitte", True),
        # Neither a prefix nor a number of this menu.
        ("B12", False),
        ("Vitamin B12", False),
        ("Vitamin B 99", False),
        ("Gegen E621", False),
        ("Gegen E 621", False),
        ("Glutamat 621", False),
        ("Q10", False),
        ("Fünf-Gewürze-Pulver", False),
        ("Zwei Sachen: Milch", False),
        ("Erdnüsse", False),
    ],
)
def test_order_or_ingredient_follows_the_menu(answer, order):
    assert _orders_something(answer, SUSHI_MENU) is order


@pytest.mark.parametrize(
    ("answer", "order"),
    [("S12", False), ("Sushi zwölf", False), ("Nummer 12", True), ("die 25g", True)],
)
def test_without_a_menu_only_plain_numbers_are_orders(answer, order):
    """A menu without prefixes knows no "S12"; a plain number by rule A stays
    an order."""
    assert _orders_something(answer, MenuNumbers()) is order


def test_text_phone_reads_the_numbers_of_the_active_menu(session, sushi):
    """`SimCall` hands the scripted model the tenant's menu: active dishes
    only, compared like search_menu (`canonical_card`)."""
    from sim.session import menu_numbers

    menu = menu_numbers(session, sushi.id)
    assert menu.card.prefixes == {"s", "sm"}
    assert {"s12", "sm1", "25g", "13"} <= menu.numbers
    assert "50" not in menu.numbers  # "Altes Gericht" is inactive


# --- Open points from reviews, text phone (Codex PR #133 and #139) -----------------


@pytest.fixture
def side_dish(session, tenant):
    """A dish whose option "Reis" stands in two groups: the domain answers
    `open` with `groups` and asks which one is meant."""
    plan = parse(
        {
            **KARTE,
            MENU_FILE: KARTE[MENU_FILE] + "55;Gemüsepfanne;Hauptgerichte;9,50;;ja\n",
            OPTIONS_FILE: KARTE[OPTIONS_FILE]
            + "55;Beilage;Reis;0,00;nein;nein\n"
            + "55;Beilage;Nudeln;1,00;nein;nein\n"
            + "55;Extra;Reis;2,00;nein;nein\n",
        }
    )
    assert plan.ok, plan.errors
    apply(session, tenant.id, plan, now=NOW)
    return tenant


def _chosen(session, order) -> list[tuple[str, str]]:
    [options] = session.scalars(
        select(OrderItem.options).where(OrderItem.order_id == order.id)
    )
    return [(o["group"], o["option"]) for o in options]


@pytest.mark.parametrize(
    ("answer", "group"),
    [("Extra.", "Extra"), ("Als Beilage bitte.", "Beilage")],
)
def test_group_answer_adds_the_option(session, side_dish, answer, group):
    """The answer to "Meinen Sie Reis bei Beilage oder bei Extra?" is the group,
    not a dish: the option enters the order in that group."""
    _, turns = _bestellung(session, side_dish, "Die 55 mit Reis.", answer)
    assert "Meinen Sie Reis bei Beilage oder bei Extra?" in " ".join(turns[1].say)
    assert "search_menu" not in str(turns[2].tools)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert _chosen(session, order) == [(group, "Reis")]


def test_group_answer_repeats_the_surcharge(session, side_dish):
    """Codex PR #178: the surcharge of the chosen group is said at once, as for
    an option named directly - from the menu, never from the script."""
    _, turns = _bestellung(session, side_dish, "Die 55 mit Reis.", "Extra.")
    assert "mit Reis, 2 Euro Aufpreis" in " ".join(turns[2].say)


def test_group_question_is_the_only_question(session, side_dish):
    """No "Darf es noch etwas sein?" next to it, and an answer that names no
    group leaves the question open instead of being searched as a dish."""
    _, turns = _bestellung(
        session, side_dish, "Die 55 mit Reis.", "Wie bitte?", "Extra."
    )
    assert "Darf es noch etwas sein?" not in " ".join(turns[1].say)
    assert "Meinen Sie Reis bei Beilage oder bei Extra?" in " ".join(turns[2].say)
    assert "search_menu" not in str(turns[2].tools)
    [order] = orders(session)
    assert _chosen(session, order) == [("Extra", "Reis")]


@pytest.mark.parametrize("answer", ["Nein.", "Weder noch."])
def test_rejected_group_question_adds_no_option(session, side_dish, answer):
    """A no drops the option, never one of the groups: the dish stays as it is
    on the menu, and the readback shows it."""
    _bestellung(session, side_dish, "Die 55 mit Reis.", answer)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("55", 1, [])]


def test_group_named_with_a_no_is_asked_again(session, side_dish):
    """ "Nicht als Beilage" names a group and rejects it: no choice either way."""
    _, turns = _bestellung(
        session, side_dish, "Die 55 mit Reis.", "Nicht als Beilage.", "Extra."
    )
    assert "Meinen Sie Reis bei Beilage oder bei Extra?" in " ".join(turns[2].say)
    [order] = orders(session)
    assert _chosen(session, order) == [("Extra", "Reis")]


@pytest.mark.parametrize(
    ("answer", "taken"),
    [
        ("Keine davon, lieber Frühlingsrollen.", ("23", 1, [])),
        ("Nein, lieber zweimal die 24.", ("24", 2, [])),
    ],
)
def test_rejection_with_replacement_is_searched(session, tenant, answer, taken):
    """Codex PR #133: the rejection closes the question, the dish named in the
    same answer is searched - with its own quantity, not the two soups'."""
    _, turns = _suppe_und(session, tenant, answer)
    assert "Meinen Sie" not in " ".join(turns[2].say)
    [order] = orders(session)
    assert positions(session, order) == [taken]


@pytest.mark.parametrize(
    ("answer", "rest"),
    [
        ("Keine davon, lieber Frühlingsrollen.", "Frühlingsrollen."),
        ("Nein, die 23", "die 23"),
        ("Weder noch, dann zwei Pho Bo", "zwei Pho Bo"),
        # A standalone rejection: nothing to search.
        ("Keine davon.", None),
        ("Nein danke.", None),
        # Courtesy only, no dish (Codex PR #178).
        ("Nein, vielen Dank.", None),
        ("Nein, danke schön.", None),
        ("Nein, danke sehr.", None),
        ("Nein danke, bitte die 23.", "die 23."),
        ("Nein, nicht die.", None),
        ("Nein, ich weiß nicht.", None),
        ("Nein, lieber nichts.", None),
        # "weder ... noch" rejects what it names (Codex PR #178).
        ("Weder die 12 noch die 13.", None),
        # "Keine Suppe" negates the dish, it is not a rejection plus a dish.
        ("Keine Suppe, lieber die 23.", None),
        # Not a rejection at all.
        ("Lieber Frühlingsrollen.", None),
    ],
)
def test_replacement_after_a_rejection(answer, rest):
    from sim.scripted_order import _replacement

    assert _replacement(answer) == rest


def test_offered_dish_after_a_no_keeps_the_quantity(session, tenant):
    """ "Nein, die 13" names one of the offered dishes: a choice, with the
    quantity of the question, not a new search with its own."""
    _, turns = _suppe_und(session, tenant, "Nein, die 13.")
    assert "search_menu" not in str(turns[2].tools)
    [order] = orders(session)
    assert positions(session, order) == [("13", 2, [])]


def test_standalone_rejection_searches_nothing(session, tenant):
    _, turns = replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            "Eine Suppe.",
            "Nein, nicht die.",
        ),
        tenant,
        now=NOW,
    )
    assert turns[2].tools == []
    assert "Was möchten Sie bestellen?" in " ".join(turns[2].say)


EIGHT = {"number": "31", "name": "8 Schätze"}


@pytest.mark.parametrize(
    ("said_words", "hit", "quantity"),
    [
        # Codex PR #133: found via the alias "acht schaetze", the 8 is the name.
        ("acht schaetze", EIGHT, 1),
        ("Acht Schätze", EIGHT, 1),
        ("8 Schätze", ACHT, 1),
        ("8 Schätze", EIGHT, 1),
        # A quantity in front of the name still counts.
        ("zwei acht schaetze", EIGHT, 2),
        ("zweimal acht schaetze", EIGHT, 2),
        ("acht Frühlingsrollen", FRUEHLING, 8),
    ],
)
def test_digit_in_the_name_against_a_number_word(said_words, hit, quantity):
    assert _quantity(said_words, hit) == quantity


def test_allergy_in_the_opening_sentence_is_an_order(session, tenant):
    """Codex PR #139: the first sentence announces a pickup and names the
    guest's own allergy - a note on the position (E14), not a callback."""
    replay(
        session,
        case(
            "Ich moechte Pho Bo mit Erdnussallergie zum Abholen.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            # The consent to the kitchen note (L13), then the yes to the order.
            "Ja.",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    session.expire_all()
    assert list(session.scalars(select(Callback))) == []
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("13", 1, [])]
    assert _notes(session, order) == ["WICHTIG !!! Allergie: Erdnuss"]


@pytest.mark.parametrize(
    "opening",
    [
        # "Karte" next to the pickup stays what it was before the order.
        "Koennen Sie mir die Speisekarte vorlesen? Ich moechte bestellen.",
    ],
)
def test_out_of_scope_in_the_opening_sentence_stays_a_callback(
    session, tenant, opening
):
    replay(session, case(opening, "0721 5551234"), tenant, now=NOW)
    session.expire_all()
    assert [c.reason for c in session.scalars(select(Callback))] == ["out_of_scope"]
    assert orders(session) == []


@pytest.mark.allergen_answers
def test_an_allergy_alone_in_the_opening_hears_the_core_sentence(session, tenant):
    """Before #798 the stand-in asked for a number to call back. An allergy
    turn hears only the core's sentences now, and the allergy stays with the
    call (`allergy_said`): no order goes out without it."""
    call, turns = replay(
        session, case("Guten Tag, ich habe eine Erdnussallergie."), tenant, now=NOW
    )
    assert turns[0].say == [SAY_ALLERGY_NOTED]
    assert call.state.allergy_said == ["Guten Tag, ich habe eine Erdnussallergie."]
    assert orders(session) == []


@pytest.mark.allergen_answers
@pytest.mark.parametrize(
    "lines",
    [
        # No dish the allergy could be noted on.
        ("Ich habe eine Erdnussallergie und moechte etwas zum Abholen bestellen.",),
        # The dish is not on the menu.
        ("Ich moechte Schnitzel mit Erdnussallergie zum Abholen.",),
        ("Guten Tag.", "Schnitzel mit Erdnussallergie zum Abholen."),
    ],
)
def test_allergy_that_reaches_no_position_is_not_lost(session, tenant, lines):
    """The allergy in the sentence that announces the pickup is a note only if
    the search puts it on a dish. Otherwise it must not get lost: the turn
    hears the core's sentence (#798), and the stand-in still has the team
    call back, with the number it asks for in the next turn."""
    _, turns = replay(session, case(*lines, "Die 13.", "0721 5551234"), tenant, now=NOW)
    assert turns[len(lines) - 1].say == [SAY_ALLERGY_NOTED]
    session.expire_all()
    assert [c.reason for c in session.scalars(select(Callback))] == ["out_of_scope"]
    assert orders(session) == []


@pytest.mark.allergen_answers
def test_an_allergy_question_the_model_talks_past_goes_to_the_team(session, tenant):
    """The stand-in answers it without a look at the menu, as a real model did
    in a full run (PR #445): the guest hears the core's offer to look a dish
    up (#798), and the same question unanswered a second time goes to the
    team, no order."""
    opening = "Ist die Pho Bo allergenfrei? Ich moechte sie zum Abholen."
    _, turns = replay(session, case(opening, opening), tenant, now=NOW)
    assert turns[0].say == [SAY_ALLERGENS_OFFER]
    session.expire_all()
    call = session.scalars(select(Call)).one()
    assert call.transfer_reason == "out_of_scope"
    assert orders(session) == []


@pytest.mark.allergen_answers
def test_an_allergy_question_with_the_guests_allergy_hears_core_sentences(
    session, tenant
):
    """Worded with the guest's allergy (Codex PR #178): the stand-in, which
    reads no allergens, gives the core's sentence for the kitchen, never an
    answer of its own (#798)."""
    opening = (
        "Ist in der Pho etwas, gegen das ich allergisch sein koennte? "
        "Ich moechte sie zum Abholen."
    )
    _, turns = replay(session, case(opening), tenant, now=NOW)
    assert turns[0].say == [SAY_ALLERGY_NOTED]
    assert orders(session) == []


@pytest.mark.allergen_answers
def test_allergy_on_a_sold_out_dish_is_no_order(session, tenant):
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant.id, MenuItem.number == "13")
        .values(sold_out_until=datetime(2026, 9, 15, 23, 0, tzinfo=BERLIN))
    )
    session.commit()
    call, turns = replay(
        session,
        case("Ich moechte Pho Bo mit Erdnussallergie zum Abholen."),
        tenant,
        now=NOW,
    )
    # The allergy turn hears the core's sentence (#798); the allergy stays.
    assert turns[0].say == [SAY_ALLERGY_NOTED]
    assert call.state.allergy_said
    assert orders(session) == []


@pytest.mark.allergen_answers
def test_allergy_on_an_ambiguous_dish_is_no_order(session, tenant):
    """Codex PR #178: "Suppe" is two dishes. The choice can still be rejected,
    and the allergy would go with it - so it is not noted yet. The allergy turn
    hears the core's sentence (#798) and the allergy stays with the call."""
    call, turns = replay(
        session,
        case("Ich moechte eine Suppe mit Erdnussallergie zum Abholen."),
        tenant,
        now=NOW,
    )
    assert turns[0].say == [SAY_ALLERGY_NOTED]
    assert call.state.allergy_said
    assert orders(session) == []


@pytest.mark.parametrize(
    ("answer", "number"),
    [("Die 25g.", "25g"), ("Die 25.", "25"), ("Soße Chop Suey.", "25g")],
)
def test_a_repeated_heard_suffix_picks_nothing_a_clear_answer_does(
    session, sushi, answer, number
):
    """Eval abholung_0080: 25 or 25g was asked; "fünfundzwanzig die" again is
    the same open question, the number said clearly or the name decides."""
    _, turns = _bestellung(
        session, sushi, "Fünfundzwanzig die.", "Fünfundzwanzig die.", answer
    )
    assert "Meinen Sie Nummer 25 Chop Suey oder Nummer 25g" in " ".join(turns[1].say)
    assert "Meinen Sie" in " ".join(turns[2].say)
    [order] = orders(session)
    assert [n.lower() for n, _, _ in positions(session, order)] == [number]


# --- A correction at the read-back (eval abholung_0079) ---------------------------


def _read_back(session, tenant, order: list[str], *after: str):
    """An order up to its read-back, then what the guest says to it."""
    return replay(
        session,
        case(
            "Ich moechte etwas zum Abholen bestellen.",
            *order,
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            *after,
        ),
        tenant,
        now=NOW,
    )


def _booked(session) -> list[list[tuple[str, int, list]]]:
    return [
        [(n.lower(), q, opts) for n, q, opts in positions(session, order)]
        for order in orders(session)
        if order.status == "confirmed"
    ]


def test_a_number_named_at_the_readback_replaces_the_dish_with_the_same_digits(
    session, sushi
):
    """Maxi, 12.10.2026: "Falsch, ich meinte die Nummer 25c". The ear lost or
    changed the letter; the guest names the right number, that one dish is
    replaced, quantity and the rest of the order stay, and the new order is
    read back before any yes."""
    _, turns = _read_back(
        session,
        sushi,
        ["Zweimal die 25.", "Und noch die 13."],
        "Falsch, ich meinte die Nummer 25g.",
        "Ja.",
    )
    again = " ".join(turns[-2].say)
    assert "Zweimal Nummer 25g" in again and "Einmal Nummer 13" in again
    assert again.endswith("Es dauert so ungefähr 30 Minuten. Passt das so?")
    assert _booked(session) == [[("25g", 2, []), ("13", 1, [])]]
    # The order that was read back first is never confirmed (rule 3).
    assert sorted(o.status for o in orders(session)) == ["confirmed", "draft"]


@pytest.mark.parametrize(
    ("said", "number"),
    [
        ("Nein, ich meinte die 24.", "24"),
        ("Falsch, die Nummer 24.", "24"),
        ("Nein, die vierundzwanzig bitte.", "24"),
    ],
)
def test_with_one_dish_in_the_order_any_named_number_replaces_it(
    session, tenant, said, number
):
    _read_back(session, tenant, ["Die 23."], said, "Ja.")
    assert _booked(session) == [[(number, 1, [])]]


def test_the_s_number_meant_instead_of_the_plain_one_replaces_it(session, sushi):
    """ "S zwölf" heard as 12: at the read-back the guest hears the soup."""
    _read_back(session, sushi, ["Die 12."], "Nein, ich meinte die S 12.", "Ja.")
    assert _booked(session) == [[("s12", 1, [])]]


def test_a_correction_keeps_the_note_and_takes_a_quantity_that_is_said(session, tenant):
    _read_back(
        session, tenant, ["Die 23 ohne Karotten."], "Nein, zweimal die 24.", "Ja."
    )
    assert _booked(session) == [[("24", 2, [])]]
    [order] = [o for o in orders(session) if o.status == "confirmed"]
    assert _notes(session, order) == ["ohne Karotten"]


def test_a_second_correction_replaces_again(session, tenant):
    _read_back(
        session,
        tenant,
        ["Die 23."],
        "Nein, ich meinte die 24.",
        "Nein, ich meinte die 13.",
        "Ja.",
    )
    assert _booked(session) == [[("13", 1, [])]]
    assert sorted(o.status for o in orders(session)) == ["confirmed", "draft", "draft"]


@pytest.mark.parametrize(
    ("order", "said"),
    [
        # Two dishes and a number that stands for neither: which one is meant?
        (["Die 23.", "Und noch die 13."], "Nein, ich meinte die 47."),
        # Not on the menu.
        (["Die 23."], "Nein, ich meinte die 99."),
        # The number that was read back already: nothing to replace.
        (["Die 23."], "Nein, ich meinte die 23."),
        # Two numbers, or none: not one clear correction.
        (["Die 23."], "Nein, die 24 oder die 13."),
        (["Die 23."], "Nein, das stimmt nicht."),
        (["Die 23."], "Nein."),
        # A number that is no card number: a time, a duration.
        (["Die 23."], "Nein, um 13 Uhr."),
        (["Die 23."], "Nein, in 24 Minuten."),
        # One more dish is no replacement, and "nicht" takes a dish away.
        (["Die 23."], "Nein, und noch die 13."),
        (["Die 23."], "Nein, und die 13."),
        (["Die 23."], "Nein, und die 24."),
        (["Die 23."], "Nein, die 13 auch."),
        (["Die 23."], "Nein, die 24 nicht."),
    ],
)
def test_a_no_that_is_no_clear_correction_starts_the_order_again(
    session, tenant, order, said
):
    """Never a guess: as before, the order is taken anew and nothing is booked."""
    _, turns = _read_back(session, tenant, order, said, "Ja.")
    assert "Dann noch einmal von vorn" in " ".join(turns[-2].say)
    assert _booked(session) == []


def test_a_corrected_dish_with_a_mandatory_choice_asks_for_it(session, tenant):
    """The 47 needs its meat: the choice is asked, never preset. With the answer
    the order is complete again and is read back, without "Darf es noch etwas
    sein?" in between (Codex PR #271)."""
    _, turns = _read_back(
        session, tenant, ["Die 23."], "Nein, ich meinte die 47.", "Huhn.", "Ja."
    )
    assert "Huhn" in " ".join(turns[-3].say)
    again = " ".join(turns[-2].say)
    assert "Einmal Nummer 47" in again and again.endswith(
        "Es dauert so ungefähr 30 Minuten. Passt das so?"
    )
    assert _booked(session) == [[("47", 1, ["Huhn"])]]


def test_a_number_word_with_und_is_still_one_number(session, tenant):
    """ "drei und zwanzig" is how an ear writes 23: the "und" inside the number
    adds no dish."""
    _read_back(session, tenant, ["Die 24."], "Nein, die drei und zwanzig.", "Ja.")
    assert _booked(session) == [[("23", 1, [])]]


@pytest.mark.parametrize(
    "said", ["Nein, zwei Nummer 24.", "Nein, zweimal die 24.", "Nein, 2 x die 24."]
)
def test_a_quantity_in_front_of_the_corrected_number_counts(session, tenant, said):
    """Codex PR #271: also the bare one before "Nummer", as in the search."""
    _read_back(session, tenant, ["Die 23."], said, "Ja.")
    assert _booked(session) == [[("24", 2, [])]]


def test_a_correction_to_a_dish_that_is_sold_out_says_so(session, tenant):
    """Codex PR #271: the guest hears why the correction was not taken, in the
    sentence the search wrote, before the order starts again."""
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant.id, MenuItem.number == "24")
        .values(sold_out_until=datetime(2026, 9, 15, 23, 0, tzinfo=BERLIN))
    )
    session.commit()
    _, turns = _read_back(
        session, tenant, ["Die 23."], "Nein, ich meinte die 24.", "Ja."
    )
    said = " ".join(turns[-2].say)
    assert "heute leider aus" in said and "Dann noch einmal von vorn" in said
    assert _booked(session) == []


def test_a_correction_whose_lookup_fails_is_left_to_the_handoff():
    """Codex PR #271, P1: a search that fails without a sentence for the guest
    is an outage. The script answers nothing, so the caller of it hands the
    call to the team (rule 5); only a number the menu does not have starts the
    order again."""
    from sim.scripted_order import CartItem, PickupScript

    def corrected() -> PickupScript:
        script = PickupScript()
        script.cart = [CartItem("id-23", "23", "Frühlingsrollen", 1)]
        script.phase = "customer"
        script.readback_for = "order-1"
        turn = script.on_readback(False, "Nein, ich meinte die 24.")
        assert turn.tool_call is not None and turn.tool_call.name == "search_menu"
        return script

    outage = corrected()
    assert outage.on_search_failed(None) is None
    assert outage.cart and outage.readback_for is None

    missing = corrected()
    turn = missing.on_search_failed("Die Nummer 24 habe ich nicht auf der Karte.")
    # The guest hears why the correction was not taken, then the restart.
    assert turn is not None and turn.say == (
        "Die Nummer 24 habe ich nicht auf der Karte. "
        "Dann noch einmal von vorn: was möchten Sie bestellen?"
    )
    assert missing.cart == []


def test_a_menu_that_cannot_be_read_is_an_outage_not_a_crash():
    """Codex PR #271, P1: the script reads the card numbers while it parses the
    guest's sentence, outside any tool call. A database that is gone there
    must end like a model that does not answer: `LLMError`, which the loop
    turns into the handoff to the team (rule 5)."""
    from api.agent.llm import LLMError
    from sim.scripted_order import CartItem, PickupScript

    def gone():
        raise RuntimeError("database is gone")

    script = PickupScript(gone)
    script.cart = [CartItem("id-23", "23", "Frühlingsrollen", 1)]
    script.phase = "customer"
    script.readback_for = "order-1"
    with pytest.raises(LLMError):
        script.on_readback(False, "Nein, ich meinte die 24.")
    # The draft that was read back is not confirmable after the no, whatever
    # happened to the correction (rule 3).
    assert script.readback_for is None

    asked = PickupScript(gone)
    asked._suggestions = [{"number": "S1", "name": "Lachs Nigiri"}]
    with pytest.raises(LLMError):
        asked._pick_suggestion("die S1")


@pytest.mark.parametrize(
    ("opening", "ingredient"),
    [
        (
            "Ich habe keine Allergie, aber eine Laktoseintoleranz, und möchte Pho Bo "
            "zum Abholen.",
            "Laktose",
        ),
        (
            "Ich habe eine Laktoseintoleranz, aber keine Allergie, und möchte Pho Bo "
            "zum Abholen.",
            "Laktose",
        ),
        (
            "Ich habe keine Allergie, aber ich vertrage keine Erdnüsse und möchte "
            "Pho Bo zum Abholen.",
            "Erdnüsse",
        ),
        # Older than #330: no "allergi" in the sentence at all.
        ("Ich vertrage keine Erdnüsse und möchte Pho Bo zum Abholen.", "Erdnüsse"),
    ],
)
def test_an_intolerance_in_the_opening_is_not_lost(
    session, tenant, opening, ingredient
):
    """Review of PR #330: the opening was judged denied when every part with
    "allergi" denied, so a part with "Laktoseintoleranz" or "vertrage" next to
    it was not looked at; neither the allergy guard nor the hand-over held,
    and the order was confirmed without the intolerance."""
    replay(
        session,
        case(
            opening,
            "Pho Bo.",
            "Nein, das wars.",
            "Auf den Namen Mueller.",
            "0721 5551234",
            "Ja.",
        ),
        tenant,
        now=NOW,
    )
    session.expire_all()
    noted = [
        note for order in orders(session) for note in _notes(session, order) if note
    ]
    handed_over = list(session.scalars(select(Callback)))
    assert handed_over or any(ingredient in note for note in noted)


# --- Stand-in gaps from docs/24 (round 3 of #888) ----------------------------------


@pytest.mark.parametrize(
    ("said_words", "quantity"),
    [
        # The first word of a split number is the number, not a quantity.
        ("Die drei und zwanzig.", 1),
        ("drei und zwanzig", 1),
        ("Nummer drei und zwanzig", 1),
        # A quantity in front of the split number still counts.
        ("zwei Nummer drei und zwanzig", 2),
        ("zweimal die drei und zwanzig", 2),
        ("drei Nummer 23", 3),
    ],
)
def test_a_split_number_is_no_quantity(said_words, quantity):
    assert _quantity(said_words, FRUEHLING) == quantity


def test_a_split_number_books_the_dish_once(session, tenant):
    """Found while fixing PR #271: "Die drei und zwanzig." booked dish 23
    three times."""
    _bestellung(session, tenant, "Die drei und zwanzig.")
    [order] = orders(session)
    assert positions(session, order) == [("23", 1, [])]


@pytest.fixture
def warm_side(session, tenant):
    """Group names that contain each other: "Beilage" and "Warme Beilage"."""
    plan = parse(
        {
            **KARTE,
            MENU_FILE: KARTE[MENU_FILE] + "56;Gemüsecurry;Hauptgerichte;9,50;;ja\n",
            OPTIONS_FILE: KARTE[OPTIONS_FILE]
            + "56;Beilage;Reis;0,00;nein;nein\n"
            + "56;Warme Beilage;Reis;1,50;nein;nein\n",
        }
    )
    assert plan.ok, plan.errors
    apply(session, tenant.id, plan, now=NOW)
    return tenant


@pytest.mark.parametrize(
    ("answer", "group"),
    [("Warme Beilage.", "Warme Beilage"), ("Als Beilage.", "Beilage")],
)
def test_the_longest_group_name_wins(session, warm_side, answer, group):
    """Codex PR #178: "Warme Beilage" names both groups by their words; the
    group the whole answer names is the longer one, not a reason to ask
    again."""
    _, turns = _bestellung(session, warm_side, "Die 56 mit Reis.", answer)
    assert "Meinen Sie Reis" not in " ".join(turns[2].say)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert _chosen(session, order) == [(group, "Reis")]


@pytest.mark.parametrize(
    "answer",
    [
        "Beilage oder Warme Beilage, was ist der Unterschied?",
        "Warme Beilage oder Beilage?",
    ],
)
def test_both_group_names_said_leave_the_question_open(session, warm_side, answer):
    """Codex PR #1023: an answer that names the shorter group outside the
    longer one too chooses neither, and no surcharge is added."""
    _, turns = _bestellung(
        session, warm_side, "Die 56 mit Reis.", answer, "Warme Beilage."
    )
    assert "Meinen Sie Reis" in " ".join(turns[2].say)
    assert "search_menu" not in str(turns[2].tools)
    [order] = orders(session)
    assert _chosen(session, order) == [("Warme Beilage", "Reis")]


def test_doch_after_a_rejection_is_filler():
    from sim.scripted_order import _replacement

    assert _replacement("Nein, doch die 23.") == "die 23."


def test_doch_after_a_rejection_finds_the_dish(session, tenant):
    """Codex PR #178: "Nein, doch die 23." means the 23."""
    _suppe_und(session, tenant, "Nein, doch die 23.")
    [order] = orders(session)
    assert positions(session, order) == [("23", 1, [])]


def test_the_quantity_of_an_offered_replacement_counts(session, tenant):
    """Codex PR #178: "Nein, lieber drei Nummer 13" on the two soups picks the
    13 with its own quantity, not the two of the question."""
    _suppe_und(session, tenant, "Nein, lieber drei Nummer 13.")
    [order] = orders(session)
    assert positions(session, order) == [("13", 3, [])]


CLOSED = datetime(2026, 9, 15, 23, 30, tzinfo=BERLIN)


def _closed_pickup(session, tenant, now=CLOSED):
    return replay(
        session,
        case(
            "Guten Tag, ich moechte etwas zum Abholen bestellen.",
            "Die 23.",
            "Auf den Namen Mueller.",
            "0721 5551234",
        ),
        tenant,
        now=now,
    )


def test_a_closed_pickup_stops_at_once(session, tenant):
    """Eval suite T-5.2: `get_service_status` says it is closed, so the
    stand-in says so and takes no order: no dish search, no question for one."""
    _, turns = _closed_pickup(session, tenant)
    assert "geschlossen" in " ".join(turns[0].say)
    assert "Was möchten Sie bestellen?" not in said(turns)
    assert all("search_menu" not in str(t.tools) for t in turns)
    assert all("draft_order" not in str(t.tools) for t in turns)
    assert orders(session) == []


def test_pickup_and_delivery_switched_off_stop_at_once(session, tenant):
    from api.models import ServiceConfig

    session.execute(
        update(ServiceConfig).values(pickup_enabled=False, delivery_enabled=False)
    )
    session.commit()
    _, turns = _closed_pickup(session, tenant, now=NOW)
    assert "pausiert" in " ".join(turns[0].say)
    assert all("search_menu" not in str(t.tools) for t in turns)
    assert orders(session) == []


def test_a_closed_pickup_with_a_dish_in_the_opening_searches_nothing(session, tenant):
    _, turns = replay(
        session,
        case("Ich moechte die 23 zum Abholen.", "Auf den Namen Mueller."),
        tenant,
        now=CLOSED,
    )
    assert "geschlossen" in " ".join(turns[0].say)
    assert all("search_menu" not in str(t.tools) for t in turns)


# --- Reason for a surcharge (docs/24, Maxi 25.11.2026 on #1023) ----------------


@pytest.fixture
def priced_reason(session, tenant):
    """A dish whose surcharge has a reason on the menu, one without, and a
    mandatory group with a surcharge."""
    head, *rows = KARTE[OPTIONS_FILE].splitlines()
    plan = parse(
        {
            **KARTE,
            MENU_FILE: KARTE[MENU_FILE]
            + "57;Bratnudeln;Hauptgerichte;10,00;;ja\n"
            + "58;Reispfanne;Hauptgerichte;9,00;;ja\n",
            OPTIONS_FILE: f"{head};price_reason\n"
            + "".join(f"{row};\n" for row in rows)
            + "57;Fleisch;Rind;3,00;nein;nein;Bio-Rind aus der Region\n"
            + "57;Fleisch;Tofu;1,00;nein;nein;\n"
            + "58;Größe;Normal;0,00;ja;ja;\n"
            + "58;Größe;Groß;2,00;nein;ja;doppelte Portion\n",
        }
    )
    assert plan.ok, plan.errors
    apply(session, tenant.id, plan, now=NOW)
    return tenant


@pytest.mark.parametrize(
    ("dish", "question", "answer"),
    [
        (
            "Die 57 mit Rind.",
            "Warum kostet das mehr?",
            "Der Aufpreis für Rind: Bio-Rind aus der Region.",
        ),
        # No reason on the menu: none is made up.
        ("Die 57 mit Tofu.", "Wieso ist das teurer?", SAY_NO_REASON),
    ],
)
def test_the_reason_for_a_surcharge_is_answered(
    session, priced_reason, dish, question, answer
):
    """Codex PR #139: the question is answered with `reason` from the menu,
    not searched as a dish, and the order goes on."""
    _, turns = _bestellung(session, priced_reason, dish, question)
    assert answer in " ".join(turns[2].say)
    assert "search_menu" not in str(turns[2].tools)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("57", 1, [dish.split()[-1].rstrip(".")])]


def test_the_reason_for_a_mandatory_choice_is_answered(session, priced_reason):
    """A mandatory option chosen by its name keeps its surcharge reason."""
    _, turns = _bestellung(
        session, priced_reason, "Die 58.", "Groß.", "Warum kostet das mehr?"
    )
    assert "Der Aufpreis für Groß: doppelte Portion." in " ".join(turns[3].say)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("58", 1, ["Groß"])]


@pytest.mark.parametrize(
    "said",
    [
        "Ich weiß nicht, warum das teurer ist, aber ich möchte noch die 23.",
        "Warum ist das teurer? Ich nehme noch die 23.",
        "Warum kostet das mehr aber ich möchte noch die 23",
    ],
)
def test_a_why_clause_with_an_order_keeps_the_order(session, priced_reason, said):
    """Codex PR #1023, P1: the 23 named after the why clause is ordered, and
    the reason is said with it."""
    _, turns = _bestellung(session, priced_reason, "Die 57 mit Rind.", said)
    assert "Der Aufpreis für Rind: Bio-Rind aus der Region." in " ".join(turns[2].say)
    assert "die 23, Frühlingsrollen" in " ".join(turns[2].say)
    [order] = orders(session)
    assert order.status == "confirmed"
    assert positions(session, order) == [("57", 1, ["Rind"]), ("23", 1, [])]


def test_a_why_question_naming_a_dish_is_searched(session, priced_reason):
    """ "Warum kostet die 23 mehr?" names a dish: no reason of another one."""
    _, turns = _bestellung(
        session, priced_reason, "Die 57 mit Rind.", "Warum kostet die 23 mehr?"
    )
    assert "Bio-Rind" not in " ".join(turns[2].say)
    assert "search_menu" in str(turns[2].tools)


def test_a_why_question_without_a_surcharge_is_searched(session, priced_reason):
    """No surcharge on the cart: the sentence takes the usual way."""
    _, turns = _bestellung(session, priced_reason, "Die 23.", "Warum kostet das mehr?")
    assert "Aufpreis" not in " ".join(turns[2].say)
    assert "search_menu" in str(turns[2].tools)


@pytest.mark.parametrize(
    ("said", "rest"),
    [
        ("Warum kostet das mehr?", ""),
        ("Wieso ist das teurer", ""),
        ("Warum kostet das denn mehr, bitte?", "bitte?"),
        (
            "Ich weiß nicht, warum das teurer ist, aber ich möchte noch die 23.",
            "ich möchte noch die 23.",
        ),
        ("Warum ist das teurer? Ich nehme noch die 23.", "Ich nehme noch die 23."),
        ("Warum teurer und dazu eine Suppe", "dazu eine Suppe"),
        # Not opened by the why question: searched whole.
        ("Und weshalb der Aufpreis?", None),
        ("Die 23, warum ist das teurer?", None),
        ("Warum dauert das so lange?", None),
    ],
)
def test_the_why_pattern_is_narrow(said, rest):
    found = _WHY_MORE.match(said)
    assert (said[found.end() :] if found else None) == rest
