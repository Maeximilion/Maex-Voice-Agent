"""search_menu: Nummer, Alias, unscharf, Nachfrage, nie raten (T-4.3, docs/04 §search_menu)."""

import unicodedata
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session

from api.config import settings
from api.core.errors import Ambiguous, NotFound
from api.db import get_db
from api.domain.menu import has_item_number_marker
from api.domain.menu import search as search_module
from api.domain.menu.importer import (
    ALIASES_FILE,
    ALLERGENS_FILE,
    MENU_FILE,
    OPTIONS_FILE,
    apply,
    parse,
)
from api.domain.menu.items import card_format
from api.domain.menu.normalize import normalize_query
from api.domain.menu.search import (
    CLEAR_MATCHES,
    SAY_IN_TURN,
    SAY_WHICH_NUMBER,
    position_parts,
    search_menu,
)
from api.domain.menu.split import raw_pieces, split_positions
from api.main import app
from api.models import MenuItem
from api.tests.conftest import p95_ms
from api.tests.test_domain_menu_search_linear import (
    _eval_sentences,
    _old_takes_a_number_back,
    _test_sentences,
)
from scripts.seed import seed

NOW = datetime(2026, 9, 18, 16, 0, tzinfo=UTC)
AUTH = {"Authorization": f"Bearer {settings.agent_api_token}"}

KARTE = {
    MENU_FILE: (
        "number;name;category;price_eur;description;active\n"
        "23;Frühlingsrollen (4 Stück);Vorspeisen;6,90;;ja\n"
        "24;Sommerrollen mit Garnelen;Vorspeisen;7,50;;ja\n"
        "12;Wan-Tan-Suppe;Suppen;5,00;;ja\n"
        "13;Pho Bo;Suppen;11,90;;ja\n"
        "47;Ente knusprig;Hauptgerichte;15,50;;ja\n"
        "48;Ente süß-sauer;Hauptgerichte;14,90;;ja\n"
        "50;Altes Gericht;Hauptgerichte;9,00;;nein\n"
    ),
    OPTIONS_FILE: (
        "number;group_name;option_name;price_delta_eur;is_default;required\n"
        "47;Fleisch;Ente;0,00;ja;ja\n"
        "47;Fleisch;Huhn;-1,00;nein;ja\n"
        "47;Sauce;Erdnuss;0,50;nein;nein\n"
    ),
    ALLERGENS_FILE: "number;allergen_codes;confirmed_by\n",
    ALIASES_FILE: (
        "number;alias\n"
        "23;Frühlingsrollen\n"
        "23;die knusprigen Rollen\n"
        "24;Sommerrollen\n"
        "12;Suppe\n"
        "13;Suppe\n"
        "13;Pho\n"
        "47;die knusprige Ente\n"
        "48;süßsaure Ente\n"
        "50;alt\n"
    ),
}


# --- ohne Datenbank ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("gesagt", "rest"),
    [
        ("Ich hätte gern zweimal die knusprige Ente, bitte", "knusprige ente"),
        ("zwei Frühlingsrollen", "frühlingsrollen"),
        ("einmal die Nummer dreiundzwanzig", ""),
        ("die 23", ""),
        ("2 x Pho Bo", "pho bo"),
        ("Wan-Tan-Suppe", "wan-tan-suppe"),
        # Kompakte Mengen wie in numberwords (Codex PR #117, P2)
        ("2x Pho", "pho"),
        ("2 Stück Pho", "pho"),
        # Suffix g like a (T-4.12)
        ("die 25 g", ""),
        ("die 25g bitte", ""),
        ("2 stk Pho", "pho"),
        ("2 st Pho", "pho"),
        ("Frühlingsrollen (4 Stück)", "frühlingsrollen"),
        # Erkennung ohne Umlaut: "haette" darf nicht als Name stehen bleiben,
        # sonst trifft der exakte Alias "pho" nicht mehr (Codex PR #117, P2).
        ("ich haette gern Pho", "pho"),
        ("ich moechte Pho", "pho"),
        ("aeh Pho", "pho"),
        # Every spelling of a hesitation (#327); "ah" can be the letter a.
        ("öh Pho ähhh", "pho"),
        ("Ähm, eh, die knusprige Ente", "knusprige ente"),
        ("hmmm Pho", "pho"),
        # Dieselben Fuellwoerter wie im Nummernsatz, sonst sucht der Name nach
        # "wuerde pho" (Review PR #147).
        ("ich würde gern Pho", "pho"),
        ("ich wuerde gern Pho", "pho"),
        ("Hallo, die knusprige Ente", "knusprige ente"),
        ("dazu Pho", "pho"),
        ("Guten Abend, ich würd gern Pho bestellen", "pho"),
        # Der Gerichtname selbst wird nie umgeschrieben.
        ("Frühlingsrollen", "frühlingsrollen"),
    ],
)
def test_normalize_query(gesagt, rest):
    assert normalize_query(gesagt) == rest


@pytest.mark.parametrize(
    ("gesagt", "marker"),
    [
        ("Nummer 23", True),
        ("die Nr. 23", True),
        ("die 23", False),
        ("zwei Rollen", False),
    ],
)
def test_nummer_marker(gesagt, marker):
    assert has_item_number_marker(gesagt) is marker


# --- mit Datenbank -----------------------------------------------------------------


@pytest.fixture
def engine(migrated_db_url):
    engine = create_engine(migrated_db_url)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine):
    with Session(engine) as s:
        yield s


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    tid = uuid.UUID(
        seed(session, tenant_name="Testbetrieb", timezone="Europe/Berlin").tenant_id
    )
    plan = parse(KARTE)
    assert plan.ok, plan.errors
    apply(session, tid, plan, now=NOW)
    return tid


def suche(session, tenant_id, text, **kw):
    return search_menu(session, tenant_id, text, now=NOW, **kw)


def nummern(result) -> list[str]:
    return [hit.number for hit in result.results]


@pytest.mark.parametrize(
    "gesagt",
    ["einmal die Nummer dreiundzwanzig", "die 23", "Nummer 23", "dreiundzwanzig"],
)
def test_nummer_trifft_exakt(session, tenant_id, gesagt):
    result = suche(session, tenant_id, gesagt)

    assert result.match_type == "exact_number" and nummern(result) == ["23"]
    hit = result.results[0]
    assert hit.price_cents == 690 and hit.sold_out is False and result.say is None


def test_unbekannte_nummer_raet_nicht(session, tenant_id):
    """Nummer 99 gibt es nicht: kein Ausweichen auf einen aehnlichen Namen."""
    with pytest.raises(NotFound) as err:
        suche(session, tenant_id, "Nummer 99")
    assert err.value.say is not None
    assert "Nummer 99" in err.value.say


def test_menge_ist_keine_nummer(session, tenant_id):
    """ "zwei Frühlingsrollen" ist nicht Gericht 2, sondern zweimal die 23."""
    result = suche(session, tenant_id, "zwei Frühlingsrollen")

    assert result.match_type == "alias" and nummern(result) == ["23"]


@pytest.mark.parametrize(
    ("gesagt", "nummer"),
    [
        ("die knusprigen Rollen", "23"),
        ("Die knusprigen Rollen, bitte", "23"),
        ("Sommerrollen", "24"),
        ("Pho", "13"),
        # Fuellwoerter auf beiden Seiten egal: Alias "die knusprige ente".
        ("knusprige Ente bitte", "47"),
        ("2x Pho", "13"),
        ("zwei Stück Sommerrollen", "24"),
    ],
)
def test_alias_exakt(session, tenant_id, gesagt, nummer):
    result = suche(session, tenant_id, gesagt)

    assert result.match_type == "alias" and nummern(result) == [nummer]


def test_alias_an_zwei_gerichten_fragt_nach(session, tenant_id):
    result = suche(session, tenant_id, "eine Suppe bitte")

    assert result.match_type == "ambiguous"
    assert nummern(result) == ["12", "13"]
    assert result.say.startswith("Meinen Sie Nummer 12")


def test_zwei_starke_treffer_fragen_nach(session, tenant_id):
    """ "Ente" passt auf zwei Gerichte gleich gut: nachfragen, nicht waehlen."""
    result = suche(session, tenant_id, "Ente")

    assert result.match_type == "ambiguous"
    assert set(nummern(result)) == {"47", "48"}
    assert " oder " in result.say


def test_eindeutig_unscharf(session, tenant_id):
    """Kein Alias passt ("Ente knusprig" steht so nur als Name da): Trigram entscheidet."""
    result = suche(session, tenant_id, "Ente knusprig, bitte")

    assert result.match_type == "fuzzy_single" and nummern(result) == ["47"]


def test_tippfehler_der_erkennung_findet_das_gericht(session, tenant_id):
    result = suche(session, tenant_id, "Frülingsrolle")

    assert result.match_type in {"fuzzy_single", "ambiguous"}
    assert nummern(result)[0] == "23"


@pytest.mark.parametrize("gesagt", ["Pizza Hawaii", "bitte", "ähm"])
def test_nichts_gefunden(session, tenant_id, gesagt):
    with pytest.raises(NotFound) as err:
        suche(session, tenant_id, gesagt)
    assert err.value.say is not None
    assert "Nummer sagen" in err.value.say


@pytest.mark.parametrize("gesagt", ["Altes Gericht", "Nummer 50", "alt"])
def test_inaktives_gericht_wird_nie_gefunden(session, tenant_id, gesagt):
    with pytest.raises(NotFound):
        suche(session, tenant_id, gesagt)


def test_ausverkauft_mit_satz(session, tenant_id):
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == "47")
        .values(sold_out_until=NOW + timedelta(hours=6))
    )
    session.commit()

    result = suche(session, tenant_id, "Nummer 47")

    assert result.results[0].sold_out is True
    # Mit Alternative aus derselben Kategorie (T-4.8, docs/06 §3).
    assert result.say == (
        "Ente knusprig ist heute leider aus. "
        "Stattdessen hätte ich Nummer 48 Ente süß-sauer."
    )


def test_ausverkauft_abgelaufen_ist_wieder_da(session, tenant_id):
    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == "47")
        .values(sold_out_until=NOW - timedelta(minutes=1))
    )
    session.commit()

    assert suche(session, tenant_id, "Nummer 47").results[0].sold_out is False


def test_optionen_nach_gruppe_default_zuerst(session, tenant_id):
    hit = suche(session, tenant_id, "Nummer 47").results[0]

    gruppen = {g.group: g for g in hit.option_groups}
    assert set(gruppen) == {"Fleisch", "Sauce"}
    fleisch = gruppen["Fleisch"]
    assert fleisch.required is True
    assert [(o.name, o.default) for o in fleisch.options] == [
        ("Ente", True),
        ("Huhn", False),
    ]
    assert fleisch.options[1].price_delta_cents == -100


def test_max_results_begrenzt_vorschlaege(session, tenant_id):
    result = suche(session, tenant_id, "eine Suppe bitte", max_results=1)

    assert result.match_type == "ambiguous" and nummern(result) == ["12"]


def test_fremder_mandant_sieht_die_karte_nicht(session, tenant_id):
    anderer = uuid.UUID(
        seed(session, tenant_name="Zweitbetrieb", timezone="Europe/Berlin").tenant_id
    )
    with pytest.raises(NotFound):
        suche(session, anderer, "Nummer 23")


# --- HTTP-Huelle ---------------------------------------------------------------


@pytest.fixture
def client(engine, tenant_id):
    def override_get_db():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def post(client, tenant_id, query, **extra):
    body = {
        "call_id": str(uuid.uuid4()),
        "tenant_id": str(tenant_id),
        "query": query,
        **extra,
    }
    return client.post("/v1/tools/search_menu", json=body, headers=AUTH)


def test_tool_folgt_der_huelle(client, tenant_id):
    response = post(client, tenant_id, "einmal die Nummer dreiundzwanzig")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["say"] is None
    assert body["data"]["match_type"] == "exact_number"
    hit = body["data"]["results"][0]
    assert set(hit) == {
        "menu_item_id",
        "number",
        "name",
        "price_cents",
        "sold_out",
        "option_groups",
    }
    assert hit["number"] == "23" and hit["price_cents"] == 690


def test_tool_nicht_gefunden_als_fehler_mit_satz(client, tenant_id):
    body = post(client, tenant_id, "Pizza Hawaii").json()

    assert body["ok"] is False and body["error"]["code"] == "not_found"
    assert "Nummer sagen" in body["say"]


def test_tool_braucht_token(client, tenant_id):
    body = {"call_id": str(uuid.uuid4()), "tenant_id": str(tenant_id), "query": "23"}
    assert client.post("/v1/tools/search_menu", json=body).status_code == 401


@pytest.mark.parametrize(
    "extra", [{"query": ""}, {"max_results": 0}, {"max_results": 9}]
)
def test_tool_prueft_eingaben(client, tenant_id, extra):
    body = {"call_id": str(uuid.uuid4()), "tenant_id": str(tenant_id), "query": "Ente"}
    body.update(extra)
    response = client.post("/v1/tools/search_menu", json=body, headers=AUTH)

    assert response.json()["error"]["code"] == "invalid_input"


@pytest.mark.latency
def test_tool_bleibt_schnell_mit_grosser_karte(client, session, tenant_id):
    """Latenzbudget 300 ms p95 (docs/04), auch mit 200 Gerichten und unscharfer Suche."""
    zeilen = "".join(
        f"{100 + i};Testgericht Nummer {i} mit Reis;Test;9,90;;ja\n" for i in range(200)
    )
    plan = parse(
        {MENU_FILE: KARTE[MENU_FILE] + zeilen, ALIASES_FILE: KARTE[ALIASES_FILE]}
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)

    assert p95_ms(lambda: post(client, tenant_id, "knusprige Ente bitte")) < 300
    assert p95_ms(lambda: post(client, tenant_id, "Frülingsrolle")) < 300


# --- Kartennummern als Text (Befund Codex PR #116, P1) ---------------------------


@pytest.fixture
def buchstaben(session, tenant_id):
    """Karte mit 23 und 23a, 31a ohne 31, 7 und 08 (fuehrende Null)."""
    zeilen = (
        "23a;Frühlingsrollen vegan;Vorspeisen;6,90;;ja\n"
        "31a;Glasnudelsalat;Vorspeisen;7,90;;ja\n"
        "7;Misosuppe;Suppen;4,50;;ja\n"
        "08;Edamame;Vorspeisen;4,90;;ja\n"
    )
    plan = parse(
        {MENU_FILE: KARTE[MENU_FILE] + zeilen, ALIASES_FILE: KARTE[ALIASES_FILE]}
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


@pytest.mark.parametrize(
    ("gesagt", "nummer"),
    [
        ("Nummer 23a", "23a"),
        ("Nummer 23 a", "23a"),
        ("die 23A bitte", "23a"),
        ("Nummer 23", "23"),
        ("Nummer 31a", "31a"),
        ("Nummer 07", "7"),
        ("Nummer 7", "7"),
        ("Nummer acht", "08"),
        ("Nummer 08", "08"),
    ],
)
def test_nummer_als_text(session, buchstaben, gesagt, nummer):
    result = suche(session, buchstaben, gesagt)

    assert result.match_type == "exact_number" and nummern(result) == [nummer]


def test_zahl_ohne_buchstabe_trifft_nicht_die_variante(session, buchstaben):
    """Es gibt 31a, aber keine 31: "Nummer 31" ist nicht gefunden, nicht 31a."""
    with pytest.raises(NotFound) as err:
        suche(session, buchstaben, "Nummer 31")
    assert err.value.say is not None
    assert "Nummer 31 " in err.value.say


def test_unbekannte_buchstabennummer(session, buchstaben):
    with pytest.raises(NotFound) as err:
        suche(session, buchstaben, "Nummer 23c")
    assert err.value.say is not None
    assert "Nummer 23c" in err.value.say


# --- Eine Fundstelle fuer Nummer, Buchstabe und Marker (Codex PR #117, P1) --------


def test_marker_ohne_zahl_dahinter_macht_menge_nicht_zur_nummer(session, tenant_id):
    """ "Nummer weiß ich nicht": das Wort Nummer gehoert nicht zur zwei."""
    result = suche(session, tenant_id, "zwei Frühlingsrollen, Nummer weiß ich nicht")

    assert result.match_type != "exact_number"
    assert nummern(result)[0] == "23"


@pytest.mark.parametrize("gesagt", ["Nummer 23g", "Nummer 23ab", "Nummer 23 g"])
def test_ungueltiger_buchstabe_wird_nicht_abgeschnitten(session, tenant_id, gesagt):
    """Befund Codex PR #117: "23g" ist nicht die 23 - nicht gefunden statt still 23."""
    with pytest.raises(NotFound) as err:
        suche(session, tenant_id, gesagt)
    assert err.value.say is not None
    assert "Nummer 23" in err.value.say and err.value.say != ""
    assert err.value.say is not None
    assert "23 habe" not in err.value.say


def test_zwei_x_bleibt_eine_menge(session, tenant_id):
    assert nummern(suche(session, tenant_id, "2x Pho")) == ["13"]


@pytest.mark.parametrize(
    ("gesagt", "nummer"),
    [("drei Portionen von der 23", "23"), ("die 23 a", "23a")],
)
def test_verbindungswoerter_und_abgesetzter_buchstabe(
    session, buchstaben, gesagt, nummer
):
    """Codex PR #117: "von" und ein abgesetztes "a" sind kein Gerichtname."""
    result = suche(session, buchstaben, gesagt)

    assert result.match_type == "exact_number" and nummern(result) == [nummer]


def test_nummer_ist_23(session, tenant_id):
    result = suche(session, tenant_id, "die Nummer ist 23")

    assert result.match_type == "exact_number" and nummern(result) == ["23"]


def test_unmarkierte_ungueltige_nummer_liefert_nie_die_23(session, tenant_id):
    """ "die 23g" ohne Marker: nicht gefunden, aber nie still Gericht 23."""
    with pytest.raises(NotFound):
        suche(session, tenant_id, "die 23g")


def test_alias_mit_ziffer_vorn(session, tenant_id):
    """Codex PR #117: ein Alias wie "7up" darf nicht als Kartennummer verschwinden."""
    getraenk = "90;Seven Up;Getränke;2,50;;ja"
    plan = parse(
        {
            MENU_FILE: KARTE[MENU_FILE] + getraenk + "\n",
            ALIASES_FILE: KARTE[ALIASES_FILE] + "90;7up" + "\n",
        }
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)

    for gesagt in ("7up", "ein 7up bitte", "2 x 7up bitte", "zwei mal 7up"):
        assert nummern(suche(session, tenant_id, gesagt)) == ["90"], gesagt


# --- Regel A: Nummer nur direkt, wenn der Satz eindeutig ist ----------------------


@pytest.mark.parametrize(
    "gesagt",
    [
        "Nummer 23",
        "die 23",
        "dreiundzwanzig",
        "einmal die Nummer dreiundzwanzig",
        "drei Portionen von der 23",
        "die Nummer ist 23",
        "Nummer 23 zweimal",
        "zwei Nummer 23",
        "2x die 23",
        "Nummer 23 bitte",
        "Nummer 23, äh, bitte",
    ],
)
def test_eindeutiger_nummernsatz_trifft(session, tenant_id, gesagt):
    result = suche(session, tenant_id, gesagt)

    assert result.match_type == "exact_number" and nummern(result) == ["23"]


@pytest.mark.parametrize(
    "gesagt",
    [
        "Nummer 23 oder 24",
        "Nummer 23, nein 24",
        "Nummer 23 oder Nummer 24",
        "Nummer 23, äh, 24",
        "Nummer 23 und 24",
        "Nummer 47, die Ente",
        "Nummer 23 mit 2 Soßen",
        "Nummer 1000 und 23",
        "23a, nein, Nummer 23",
        "23 und 24",
        "Nummer 07 oder Nummer 7",
        # Ohne Marker: sonst suchte die Namenssuche nach "oder" (Codex PR #117).
        "23 oder 24",
        "Nummer A12 oder 24",
        # Der Marker ueberlebt Fuellwort und Zoegerlaut (Codex PR #117, P1).
        "Nummer bitte 23, Pho",
        # Zurueckgenommen oder nicht zu Ende gesprochen (Codex PR #117, P1).
        "Nummer 23, nein",
        "Nummer 23 oder",
    ],
)
def test_nummer_mit_mehr_im_satz_fragt_nach(session, tenant_id, gesagt):
    """Regel A: eine zweite Zahl oder Text neben der Nummer - nie selbst waehlen."""
    with pytest.raises(Ambiguous) as err:
        suche(session, tenant_id, gesagt)
    assert err.value.say is not None
    assert "Welche Nummer" in err.value.say


def test_ohne_nummer_im_satz_bleibt_die_namenssuche(session, tenant_id):
    """ "Nummer weiß ich nicht" ist kein Nummernsatz: die Namenssuche entscheidet."""
    result = suche(session, tenant_id, "zwei Frühlingsrollen, Nummer weiß ich nicht")

    assert nummern(result)[0] == "23" and result.match_type != "exact_number"


@pytest.mark.parametrize(
    ("gesagt", "teile"),
    [
        ("die 23 und einmal Pho Bo", "die 23 | einmal Pho Bo"),
        (
            "einmal die 23 und zweimal Sommerrollen",
            "einmal die 23 | zweimal Sommerrollen",
        ),
    ],
)
def test_mehrere_positionen_ohne_marker_fragen_nach(session, tenant_id, gesagt, teile):
    """Vorher fiel die 23 still weg: ohne "Nummer" ist der Satz kein Nummernsatz
    (Regel A), und die Namenssuche fand nur Pho Bo (Open Point 21.09.2026).

    Jetzt erkennt search_menu mit `split_positions`, dass mehr als eine Position
    im Satz steht, und fragt nach, statt eine zu verschlucken (Codex PR #124,
    P1). Zerlegt wird hier nichts: die Teile stehen in `message`, der Aufrufer
    fragt je Teil erneut.
    """
    with pytest.raises(Ambiguous) as err:
        suche(session, tenant_id, gesagt)
    assert teile in err.value.message
    assert err.value.say == SAY_IN_TURN


def test_zweites_gericht_ohne_menge_fragt_auch_ueber_http_nach(session, tenant_id):
    """ "die 23 und Pho Bo": der Satz allein trennt nicht, die Karte schon - jedes
    Stueck trifft ein anderes Gericht. Dann fragt search_menu nach, statt ueber
    den ganzen Satz nur Pho Bo zu finden (Codex PR #127, P1)."""
    with pytest.raises(Ambiguous) as err:
        suche(session, tenant_id, "die 23 und Pho Bo")
    assert "die 23 | Pho Bo" in err.value.message
    assert err.value.say == SAY_IN_TURN


def test_name_mit_und_bleibt_eine_suche(session, tenant_id):
    """Trifft ein Stueck nichts, gehoert das "und" zum Namen: normale Suche."""
    result = suche(session, tenant_id, "die knusprige Ente und so")
    assert nummern(result)[0] == "47"


KARTE_ZUSAMMEN = {
    MENU_FILE: (
        "number;name;category;price_eur;description;active\n"
        "60;Fisch und Chips;Hauptgerichte;12,50;;ja\n"
        "61;Fisch;Hauptgerichte;10,00;;ja\n"
        "62;Chips;Beilagen;3,00;;ja\n"
        "13;Pho Bo;Suppen;11,90;;ja\n"
        "23;Frühlingsrollen;Vorspeisen;6,90;;ja\n"
        "63;Reis;Beilagen;2,50;;ja\n"
    ),
    OPTIONS_FILE: "number;group_name;option_name;price_delta_eur;is_default;required\n",
    ALLERGENS_FILE: "number;allergen_codes;confirmed_by\n",
    # "Fisch" und "Chips" treffen je fuer sich eindeutig (Alias), wie im Befund.
    # "mit Reis" als Alias der Beilage: ein Hinweis, der selbst ein Gericht trifft.
    # "Backfisch mit Pommes": dasselbe Gericht wie "Fisch und Chips", andere Worte.
    ALIASES_FILE: (
        "number;alias\n61;Fisch\n62;Chips\n62;Pommes\n63;mit Reis\n"
        "60;Backfisch mit Pommes\n"
    ),
}


@pytest.fixture
def zusammen_tenant(session) -> uuid.UUID:
    tid = uuid.UUID(
        seed(session, tenant_name="Zusammen", timezone="Europe/Berlin").tenant_id
    )
    plan = parse(KARTE_ZUSAMMEN)
    assert plan.ok, plan.errors
    apply(session, tid, plan, now=NOW)
    return tid


def test_gericht_mit_und_im_namen_wird_nicht_zerlegt(session, zusammen_tenant):
    """Codex PR #127, P1: "Fisch und Chips" steht selbst auf der Karte. Dass
    "Fisch" und "Chips" es auch tun, macht daraus keine zwei Positionen."""
    result = suche(session, zusammen_tenant, "Fisch und Chips")
    assert nummern(result) == ["60"]


def test_zwei_gerichte_bleiben_zwei_auch_neben_einem_zusammengesetzten(
    session, zusammen_tenant
):
    """Pommes (Alias von Chips) und Pho Bo: kein ganzes Gericht, also zwei."""
    with pytest.raises(Ambiguous) as err:
        suche(session, zusammen_tenant, "Pommes und Pho Bo")
    assert "Pommes | Pho Bo" in err.value.message


@pytest.mark.parametrize(
    "gesagt",
    ["einmal Fisch und Chips", "Fisch und Chips bitte", "zweimal Fisch und Chips"],
)
def test_ganzes_gericht_mit_menge_oder_fuellwort(session, zusammen_tenant, gesagt):
    """Codex PR #127, P1: Menge und Fuellwort gehoeren nicht zum Namen. Der
    Vergleich mit dem Gericht laeuft deshalb in der Form der Suche selbst."""
    result = suche(session, zusammen_tenant, gesagt)
    assert nummern(result) == ["60"]


@pytest.mark.parametrize("gesagt", ["die 23, mit Reis", "Pho Bo, extra Reis"])
def test_hinweis_nach_dem_komma_bleibt_an_der_position(
    session, zusammen_tenant, gesagt
):
    """Codex PR #127, P1: "mit Reis" trifft selbst die Beilage, ist hier aber
    ein Hinweis zur Position davor, keine zweite. Wie split_positions haengt
    ein Stueck mit "mit", "ohne", "extra" vorn an dem davor."""
    assert position_parts(session, zusammen_tenant, gesagt, now=NOW) == [gesagt]


@pytest.mark.parametrize("gesagt", ["die 23 und Pho", "Pho und die 23"])
def test_alias_im_rest_ist_kein_ganzes_gericht(session, tenant_id, gesagt):
    """Codex PR #127, P1: ohne Nummer bleibt von "die 23 und Pho" nur "pho",
    und das ist ein Alias. Ein Alias zaehlt nur fuer den ganzen Satz, wenn kein
    Stueck dabei leer wird - sonst fiele die 23 still weg."""
    assert len(position_parts(session, tenant_id, gesagt, now=NOW)) == 2


def test_eigene_menge_je_teil_sind_zwei_positionen(session, zusammen_tenant):
    """Nennt der Gast je Teil eine Menge, eroeffnet jeder Teil eine Position:
    "zweimal Fisch und zweimal Chips" sind zwei, nicht zweimal Fisch und Chips.
    Wer "Fisch und Chips" meint, hoert es beim Vorlesen und korrigiert."""
    assert position_parts(
        session, zusammen_tenant, "zweimal Fisch und zweimal Chips", now=NOW
    ) == ["zweimal Fisch", "zweimal Chips"]


def test_dasselbe_gericht_zweimal_genannt_sind_zwei_positionen(
    session, zusammen_tenant
):
    """Codex PR #127, P1: "Pho Bo und Pho Bo" sind zwei Portionen. Als ganzer
    Satz faende die Suche ein Pho Bo, die zweite Portion fiele still weg."""
    assert position_parts(session, zusammen_tenant, "Pho Bo und Pho Bo", now=NOW) == [
        "Pho Bo",
        "Pho Bo",
    ]


@pytest.mark.parametrize(
    "said",
    [
        "einmal Pho Bo, und 30",
        "einmal Pho Bo, und öhm 30",
        "zweimal die drei und äh zwanzig und Pho Bo",
        "Pho Bo, und zwanzig und einer Sesamallergie",
        "die Nummer 48 Ente süß und sauer",
        # A name that hits two dishes before the unclear number: kept whole,
        # the name search stripped the 30 (#328).
        "einmal Suppe, und 30",
        "einmal Suppe, und eh 30",
    ],
)
def test_an_unclear_number_piece_makes_the_sentence_ask(session, tenant_id, said):
    """Codex PR #147 and its ultra review: a piece with an unclear number makes
    the whole sentence a question. Kept whole, the name search dropped the
    numbers and took Pho Bo alone; as a position of its own, "die drei" before
    the cut was taken as a dish, and an allergy hung on the wrong part."""
    with pytest.raises(Ambiguous):
        position_parts(session, tenant_id, said, now=NOW)
    with pytest.raises(Ambiguous):
        suche(session, tenant_id, said)


@pytest.mark.parametrize(
    "said",
    [
        "die drei, und zwanzig",
        "die drei, und zwanzig Frühlingsrollen",
        "die drei und, zwanzig Frühlingsrollen",
    ],
)
def test_a_comma_at_the_und_keeps_the_number_whole_and_asks(session, tenant_id, said):
    """#328: a comma on either side of the "und" is a pause in "drei und
    zwanzig". Cut there, "die drei" was taken as a dish and the 20 went on as
    a quantity of Fruehlingsrollen; kept whole, the search asks."""
    assert position_parts(session, tenant_id, said, now=NOW) == [said]
    with pytest.raises(Ambiguous):
        suche(session, tenant_id, said)


def test_an_unclear_part_asks_alone(session, tenant_id):
    """Only the part with the unclear number asks; a part the sentence cut off
    as clear is still taken (own review PR #329)."""
    said = "die 13 und die 24, und 30"
    assert position_parts(session, tenant_id, said, now=NOW) == [
        "die 13",
        "die 24, und 30",
    ]
    with pytest.raises(Ambiguous):
        suche(session, tenant_id, "die 24, und 30")


def test_an_unclear_number_before_a_wish_asks(session, tenant_id):
    """ "und 30 mit Reis": handed to the search over the whole sentence, the
    wish words were a name and found another dish (ultra review PR #329)."""
    with pytest.raises(Ambiguous):
        suche(session, tenant_id, "und 30 mit Reis")


def test_dasselbe_gericht_verschieden_genannt_bleibt_ganz(session, tenant_id):
    """ "Pho und Pho Bo" trifft zweimal die 13, aber mit anderen Worten: das kann
    ein Gericht sein, das der Gast praezisiert. Ganz lassen, nicht verdoppeln."""
    assert position_parts(session, tenant_id, "Pho und Pho Bo", now=NOW) == [
        "Pho und Pho Bo"
    ]


KARTE_DOPPELALIAS = {
    **KARTE_ZUSAMMEN,
    MENU_FILE: (
        "number;name;category;price_eur;description;active\n"
        "60;Backfisch mit Pommes;Hauptgerichte;12,50;;ja\n"
        "61;Fisch;Hauptgerichte;10,00;;ja\n"
        "62;Chips;Beilagen;3,00;;ja\n"
        "64;Seelachs mit Kartoffeln;Hauptgerichte;13,50;;ja\n"
    ),
    ALIASES_FILE: (
        "number;alias\n61;Fisch\n62;Chips\n60;Fisch und Chips\n64;Fisch und Chips\n"
    ),
}


def test_doppelter_alias_fuer_den_ganzen_satz_fragt_nach(session):
    """Codex PR #127, P2: "Fisch und Chips" haengt an zwei Gerichten. Dass
    "Fisch" und "Chips" einzeln treffen, macht daraus keine zwei Positionen -
    die Suche fragt, welches der beiden gemeint ist."""
    tid = uuid.UUID(
        seed(session, tenant_name="Doppelalias", timezone="Europe/Berlin").tenant_id
    )
    plan = parse(KARTE_DOPPELALIAS)
    assert plan.ok, plan.errors
    apply(session, tid, plan, now=NOW)

    assert position_parts(session, tid, "Fisch und Chips", now=NOW) == [
        "Fisch und Chips"
    ]
    result = suche(session, tid, "Fisch und Chips")
    assert result.match_type == "ambiguous"
    assert sorted(nummern(result)) == ["60", "64"]


@pytest.mark.parametrize(
    ("gesagt", "teile"),
    [
        ("Fisch und Chips und Pho Bo", ["Fisch und Chips", "Pho Bo"]),
        ("Pho Bo und Fisch und Chips", ["Pho Bo", "Fisch und Chips"]),
        ("einmal Fisch und Chips und Pho Bo", ["einmal Fisch und Chips", "Pho Bo"]),
    ],
)
def test_zusammengesetztes_gericht_in_einer_aufzaehlung(
    session, zusammen_tenant, gesagt, teile
):
    """Codex PR #127, P1: steht "Fisch und Chips" neben einem weiteren Gericht,
    ist der ganze Satz kein Gericht, die Stuecke "Fisch" und "Chips" aber schon.
    Benachbarte Stuecke werden deshalb zuerst gemeinsam gegen die Karte
    geprueft, das laengste zuerst."""
    assert position_parts(session, zusammen_tenant, gesagt, now=NOW) == teile


@pytest.mark.latency
def test_aufzaehlung_ohne_mengen_bleibt_im_latenzbudget(session, zusammen_tenant):
    """Das Zusammenfassen benachbarter Stuecke sucht je Spanne einmal. Fuenf
    Gerichte ohne Menge sind der teure Fall; das Budget von 300 ms gilt auch hier."""
    gesagt = "Pho Bo und Fisch und Chips und Frühlingsrollen und Pommes und Pho Bo"
    assert position_parts(session, zusammen_tenant, gesagt, now=NOW) == [
        "Pho Bo",
        "Fisch und Chips",
        "Frühlingsrollen",
        "Pommes",
        "Pho Bo",
    ]
    assert (
        p95_ms(lambda: position_parts(session, zusammen_tenant, gesagt, now=NOW)) < 300
    )


def test_mehrere_positionen_ueber_http_ohne_bitte_um_wiederholung(session, tenant_id):
    """Maxi, PR #127: der Gast darf mehreres hintereinander nennen. Die Antwort
    bittet ihn nicht, es eins nach dem anderen zu wiederholen - der Aufrufer
    fragt je Teil, der Gast wartet."""
    with pytest.raises(Ambiguous) as err:
        suche(session, tenant_id, "die 23 und einmal Pho Bo")
    assert err.value.say is not None
    assert "eins nach dem anderen" not in err.value.say
    assert err.value.say is not None
    assert "Reihe nach" in err.value.say


def test_zusammengesetztes_gericht_zweimal_mit_anderen_worten_bleibt_ganz(
    session, zusammen_tenant
):
    """Codex PR #127, P1: "Fisch und Chips" und "Backfisch mit Pommes" sind
    dasselbe Gericht (Name und Alias). Mit anderen Worten zweimal genannt kann
    das eine Praezisierung sein - wie bei einzelnen Stuecken bleibt der Satz
    ganz, statt die Bestellung zu verdoppeln."""
    gesagt = "Fisch und Chips und Backfisch mit Pommes"
    assert position_parts(session, zusammen_tenant, gesagt, now=NOW) == [gesagt]


def test_zusammengesetztes_gericht_zweimal_gleich_sind_zwei(session, zusammen_tenant):
    gesagt = "Fisch und Chips und Fisch und Chips"
    assert position_parts(session, zusammen_tenant, gesagt, now=NOW) == [
        "Fisch und Chips",
        "Fisch und Chips",
    ]


FRUECHTE = [
    "Apfel",
    "Birne",
    "Kirsche",
    "Dattel",
    "Feige",
    "Guave",
    "Honigmelone",
    "Ingwer",
    "Johannisbeere",
    "Kiwi",
    "Limette",
    "Mango",
    "Nektarine",
    "Orange",
    "Papaya",
    "Quitte",
    "Rhabarber",
    "Stachelbeere",
    "Traube",
    "Zitrone",
]


@pytest.mark.latency
def test_lange_aufzaehlung_sucht_nur_spannen_bis_zur_laengsten_karte(
    session, monkeypatch
):
    """Codex PR #127, P2: ohne Grenze prueft das Zusammenfassen jede Spanne,
    bei 20 Gerichten rund 190 Suchen. Laenger als der laengste Name oder Alias
    der Karte (in Stuecken an den Trennern) kann keine Spanne ein Gericht sein:
    hier hat die Karte "Fisch und Chips", also hoechstens zwei Stuecke."""
    tid = uuid.UUID(
        seed(session, tenant_name="Obst", timezone="Europe/Berlin").tenant_id
    )
    zeilen = "".join(
        f"{70 + i};{name};Test;3,00;;ja\n" for i, name in enumerate(FRUECHTE)
    )
    plan = parse(
        {
            **KARTE_ZUSAMMEN,
            MENU_FILE: KARTE_ZUSAMMEN[MENU_FILE] + zeilen,
        }
    )
    assert plan.ok, plan.errors
    apply(session, tid, plan, now=NOW)

    import api.domain.menu.search as search_module

    calls = []
    original = search_module._whole_dish

    def counting(*a, **kw):
        calls.append(a[3])
        return original(*a, **kw)

    monkeypatch.setattr(
        search_module,
        "_whole_dish",
        counting,
    )
    gesagt = " und ".join(FRUECHTE)
    assert position_parts(session, tid, gesagt, now=NOW) == FRUECHTE
    # Je Startstueck hoechstens eine Spanne aus zwei Stuecken.
    assert len(calls) <= len(FRUECHTE) - 1
    assert p95_ms(lambda: position_parts(session, tid, gesagt, now=NOW)) < 300


# --- Prefix from the menu and suffix g (T-4.12) ------------------------------------


@pytest.fixture
def sushi(session, tenant_id):
    """A menu like the register: S and SM in the group Sushi, 25 and 25g, plus
    the 12 (Wan-Tan-Suppe) and 13 (Pho Bo) without a prefix."""
    rows = (
        "S1;Lachs Nigiri;Sushi;4,50;;ja\n"
        "S07;Gurken Maki;Sushi;3,90;;ja\n"
        "S12;Thunfisch Maki;Sushi;5,90;;ja\n"
        "SM1;Sushi-Menü klein;Sushi;16,90;;ja\n"
        "25;Chop Suey;Hauptgerichte;12,50;;ja\n"
        "25G;Soße Chop Suey;Hauptgerichte;2,00;;ja\n"
    )
    plan = parse(
        {MENU_FILE: KARTE[MENU_FILE] + rows, ALIASES_FILE: KARTE[ALIASES_FILE]}
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


@pytest.mark.parametrize(
    ("said", "number"),
    [
        ("S12", "s12"),
        ("Nummer S12", "s12"),
        ("S 12", "s12"),
        ("S zwölf", "s12"),
        ("Es zwölf", "s12"),
        ("die S zwölf bitte", "s12"),
        ("Sushi zwölf", "s12"),
        ("SM eins", "sm1"),
        ("Es Em eins", "sm1"),
        ("SM1", "sm1"),
        ("S7", "s07"),
        ("S sieben", "s07"),
        ("fünfundzwanzig G", "25g"),
        ("25 g", "25g"),
        ("25G", "25g"),
        ("Nummer 25", "25"),
        ("die 12", "12"),
    ],
)
def test_prefix_and_suffix_g_match_exactly(session, sushi, said, number):
    result = suche(session, sushi, said)

    assert result.match_type == "exact_number" and nummern(result) == [number]


def test_category_word_with_two_hits_asks_back(session, sushi):
    """ "Sushi eins" is S1 or SM1: both are on the menu, so ask back."""
    result = suche(session, sushi, "Sushi eins")

    assert result.match_type == "ambiguous"
    assert sorted(nummern(result)) == ["s1", "sm1"]
    assert "Nummer S1" in result.say and "Nummer SM1" in result.say


@pytest.mark.parametrize(
    "said",
    [
        "Ist zwölf.",
        "Zweimal ist zwölf.",
        "Die ist zwölf, bitte.",
        "Nummer ist 12",
        "Ich nehme ist zwölf",
    ],
)
def test_s12_heard_as_ist_zwoelf_asks_which_dish(session, sushi, said):
    """Eval abholung_0077: the ear writes "S zwölf" as "ist zwölf". The menu has
    the 12 and the S12, so the guest is asked by name instead of getting the
    soup (rule 2)."""
    result = suche(session, sushi, said)

    assert result.match_type == "ambiguous"
    assert sorted(nummern(result)) == ["12", "s12"]
    assert "Nummer 12, Wan-Tan-Suppe" in result.say
    assert "Nummer S12, Thunfisch Maki" in result.say


@pytest.mark.parametrize("said", ["Ist sieben.", "Das ist sieben.", "Nummer ist 7"])
def test_ist_number_with_only_the_s_dish_on_the_menu_asks_whether_it_is_meant(
    session, sushi, said
):
    """Codex PR #257: the menu has S7 and no 7. "Das ist sieben" may be plain
    German for a dish that does not exist, so S7 is offered, never taken."""
    result = suche(session, sushi, said)

    assert result.match_type == "ambiguous" and nummern(result) == ["s07"]
    assert result.say == "Meinen Sie Nummer S07, Gurken Maki?"


@pytest.mark.parametrize(
    ("said", "offer"),
    [
        ("Ist dreizehn.", "Meinen Sie Nummer 13, Pho Bo?"),
        ("Ich nehme ist dreizehn", "Meinen Sie Nummer 13, Pho Bo?"),
        ("die Nummer ist 23", "Meinen Sie Nummer 23, Frühlingsrollen"),
    ],
)
def test_ist_number_with_only_the_plain_dish_on_the_menu_offers_it(
    session, sushi, said, offer
):
    """Codex PR #257: the guest may have said "S dreizehn", which this menu does
    not have. The 13 that it has is offered, never taken in its place."""
    result = suche(session, sushi, said)

    assert result.match_type == "ambiguous" and len(result.results) == 1
    assert result.say.startswith(offer)


def test_a_prefix_that_was_said_is_taken_without_a_question(session, sushi):
    result = suche(session, sushi, "S sieben")

    assert result.match_type == "exact_number" and nummern(result) == ["s07"]


def test_ist_number_that_is_on_the_menu_in_neither_form_is_not_found(session, sushi):
    with pytest.raises(NotFound) as err:
        suche(session, sushi, "Ist neunundneunzig.")
    assert err.value.say is not None
    assert "99 oder S99" in err.value.say


@pytest.mark.parametrize("said", ["S 13", "S dreizehn", "Sushi 99", "Nummer 23g"])
def test_missing_prefixed_number_is_never_the_bare_number(session, sushi, said):
    """Rule 2: "S 13" is not Pho Bo (13), "Nummer 23g" is not the 23."""
    with pytest.raises(NotFound) as err:
        suche(session, sushi, said)
    assert err.value.say is not None
    assert "Nummer 13 " not in err.value.say and "Nummer 23 " not in err.value.say


def test_without_prefix_on_the_menu_s12_is_not_12(session, tenant_id):
    """The prefix comes from the menu: without S numbers there is no S12, and
    it never silently becomes the 12 (rule 2)."""
    try:
        result = suche(session, tenant_id, "S zwölf")
    except (Ambiguous, NotFound):
        return
    assert result.match_type != "exact_number"


def test_prefixed_number_next_to_name_asks_back(session, sushi):
    """Review PR #155: a prefixed number is never a quantity. Directly next to a
    name the search asks for the one number instead of guessing via the name."""
    with pytest.raises(Ambiguous) as err:
        suche(session, sushi, "S12 Lachs")
    assert err.value.say == SAY_WHICH_NUMBER


def test_prefixed_number_and_name_are_two_positions(session, sushi):
    """Code review PR #155: separated by "und" these are two positions as with
    "die 23 und Pho Bo", not the question for the one number."""
    with pytest.raises(Ambiguous) as err:
        suche(session, sushi, "S12 und Pho Bo")
    assert err.value.say == SAY_IN_TURN


@pytest.mark.parametrize(
    ("said", "parts"),
    [
        # A Sushi number without a quantity, behind two other dishes.
        (
            "Die 25, zweimal die 12 und die S12",
            ["Die 25", "zweimal die 12", "die S12"],
        ),
        (
            "Einmal die 13, die S12 und zweimal die 25",
            ["Einmal die 13", "die S12", "zweimal die 25"],
        ),
        ("Die S1, die S12 und einmal die 25g", ["Die S1", "die S12", "einmal die 25g"]),
        # A name without a quantity, behind two other dishes.
        (
            "Einmal die 23, zweimal die 12 und Pho Bo",
            ["Einmal die 23", "zweimal die 12", "Pho Bo"],
        ),
        # Four dishes, two of them without a quantity.
        (
            "Zweimal die 23, die S12, einmal die 25 und die SM1",
            ["Zweimal die 23", "die S12", "einmal die 25", "die SM1"],
        ),
    ],
)
def test_a_dish_without_a_quantity_later_in_a_list_is_a_position_of_its_own(
    session, sushi, said, parts
):
    """Eval abholung_0081: the sentence alone cuts "Die 25, zweimal die 12 und
    die S12" in two, because "die S12" opens no position without the menu, and
    the second part was a question about two numbers. Each part is now checked
    with the menu like a sentence of its own."""
    assert position_parts(session, sushi, said, now=NOW) == parts
    for part in parts:
        assert suche(session, sushi, part).match_type == "exact_number" or "Pho" in part


@pytest.mark.parametrize(
    ("said", "parts"),
    [
        # A name with an "und" in it stays one dish.
        (
            "Einmal die 23, zweimal Ente süß und sauer",
            ["Einmal die 23", "zweimal Ente süß und sauer"],
        ),
        # A hint for the dish before it is no dish.
        (
            "Die 25, zweimal die 12 und ohne Zwiebeln",
            ["Die 25", "zweimal die 12 und ohne Zwiebeln"],
        ),
    ],
)
def test_a_part_that_is_no_clear_list_stays_whole(session, sushi, said, parts):
    """The menu decides: a piece that is no dish of its own keeps its part
    whole, as it keeps a sentence whole (rule 2)."""
    assert position_parts(session, sushi, said, now=NOW) == parts


@pytest.mark.parametrize(
    ("said", "parts"),
    [
        ("Zweimal die 99 und Pho Bo", ["Zweimal die 99", "Pho Bo"]),
        ("die 99 und Pho Bo", ["die 99", "Pho Bo"]),
        ("S99 und Pho Bo", ["S99", "Pho Bo"]),
        ("Die 25, zweimal die 99 und Pho Bo", ["Die 25", "zweimal die 99", "Pho Bo"]),
        ("Die 25, zweimal die 12 und die S99", ["Die 25", "zweimal die 12", "die S99"]),
    ],
)
def test_a_card_number_the_menu_does_not_have_is_a_position_of_its_own(
    session, sushi, said, parts
):
    """Eval abholung_0082: "Zweimal die 99 und Pho Bo" stayed whole because the
    99 hit nothing, the name search over the sentence found Pho Bo alone, and
    the guest got Pho Bo twice without a word about the 99. A piece that is one
    card number is a position whether the menu has it or not; its search then
    says that the number does not exist (rule 2)."""
    assert position_parts(session, sushi, said, now=NOW) == parts
    with pytest.raises(NotFound) as err:
        suche(session, sushi, next(p for p in parts if "99" in p))
    assert err.value.say is not None
    assert "99" in err.value.say


@pytest.mark.parametrize(
    "said",
    [
        # No card number, and no dish either: the "und" belongs to a name.
        "Ente süß und sauer",
        "Fisch und Chips",
        # A number next to a word is no card number said alone.
        "7 Kostbarkeiten und Reis",
        "um 12 und Pho Bo",
    ],
)
def test_a_piece_that_is_no_card_number_and_no_dish_keeps_the_sentence_whole(
    session, sushi, said
):
    assert position_parts(session, sushi, said, now=NOW) == [said]


def test_heard_number_and_name_are_two_positions(session, sushi):
    """Codex PR #257: "S zwölf und Pho Bo" arrives as "Ist zwölf und Pho Bo".
    The number that needs a question is a position of its own, as the S12 that
    was said clearly; kept whole, the sentence found Pho Bo alone and the first
    dish dropped out without a word."""
    assert position_parts(session, sushi, "Ist zwölf und Pho Bo", now=NOW) == [
        "Ist zwölf",
        "Pho Bo",
    ]
    with pytest.raises(Ambiguous) as err:
        suche(session, sushi, "Ist zwölf und Pho Bo")
    assert err.value.say == SAY_IN_TURN
    # Each part then gets its own answer: the question, and the dish.
    assert suche(session, sushi, "Ist zwölf").match_type == "ambiguous"


@pytest.mark.parametrize(
    "said",
    [
        "Nummer fünfundzwanzig die.",
        "Nummer fünfundzwanzig, die?",
        "Zweimal die 25 die",
        "Die 25 die bitte",
        "Und die 25 die noch",
    ],
)
def test_25g_heard_as_25_die_asks_which_dish(session, sushi, said):
    """Eval abholung_0080: the ear writes the trailing letter as a word, "25g"
    as "fünfundzwanzig die". The menu has the 25 and the 25g, so the guest is
    asked by name instead of getting the 25 (rule 2)."""
    result = suche(session, sushi, said)

    assert result.match_type == "ambiguous"
    assert sorted(nummern(result)) == ["25", "25g"]
    assert "Nummer 25, Chop Suey" in result.say
    assert "Nummer 25g, Soße Chop Suey" in result.say


def test_heard_suffix_with_only_the_lettered_dish_on_the_menu_offers_it(session, sushi):
    """The menu has 35a and no 35: "35 ja" may be the 35 that does not exist
    and a yes, so 35a is offered, never taken."""
    plan = parse(
        {
            MENU_FILE: KARTE[MENU_FILE] + "35a;Bun Bo Nam Bo;Hauptgerichte;12,90;;ja\n",
            ALIASES_FILE: KARTE[ALIASES_FILE],
        }
    )
    assert plan.ok, plan.errors
    apply(session, sushi, plan, now=NOW)
    result = suche(session, sushi, "Nummer fünfunddreißig ja.")

    assert result.match_type == "ambiguous" and nummern(result) == ["35a"]
    assert result.say == "Meinen Sie Nummer 35a, Bun Bo Nam Bo?"


@pytest.mark.parametrize("said", ["Nummer S sieben ja", "S7 ja.", "Sushi sieben ja"])
def test_heard_suffix_behind_a_prefixed_number_asks_which_dish(session, sushi, said):
    """Codex PR #282: the menu has S7 and S7a. "S sieben ja" may be either, so
    the guest is asked by name instead of getting the S7."""
    plan = parse(
        {
            MENU_FILE: KARTE[MENU_FILE]
            + "S07;Gurken Maki;Sushi;3,90;;ja\n"
            + "S07a;Avocado Maki;Sushi;4,20;;ja\n",
            ALIASES_FILE: KARTE[ALIASES_FILE],
        }
    )
    assert plan.ok, plan.errors
    apply(session, sushi, plan, now=NOW)
    result = suche(session, sushi, said)

    assert result.match_type == "ambiguous"
    assert sorted(nummern(result)) == ["s07", "s07a"]
    assert "Nummer S07, Gurken Maki" in result.say
    assert "Nummer S07a, Avocado Maki" in result.say


@pytest.mark.parametrize(
    "said", ["Nummer 25 der", "Die 25 bitte", "Nummer 13 die", "Die 25. Die, bitte."]
)
def test_word_behind_the_number_asks_nothing_without_that_dish(session, sushi, said):
    """No 25d and no 13g on the menu: the plain number, without a question."""
    assert suche(session, sushi, said).match_type == "exact_number"


def test_number_with_heard_suffix_and_name_are_two_positions(session, sushi):
    """As with the heard prefix (Codex PR #257): the number that needs a
    question is a position of its own and does not drop out next to a name."""
    assert position_parts(session, sushi, "25 die und Pho Bo", now=NOW) == [
        "25 die",
        "Pho Bo",
    ]


def test_category_word_without_hit_names_card_numbers(session, sushi):
    with pytest.raises(NotFound) as err:
        suche(session, sushi, "Sushi 99")
    assert err.value.say is not None
    assert "S99 oder SM99" in err.value.say


def test_by_number_rejects_a_bare_str(session, sushi):
    """Review PR #155: a str would be looked up character by character."""
    from api.domain.menu.search import _by_number

    with pytest.raises(TypeError):
        _by_number(session, sushi, "023")  # type: ignore[arg-type]  # a bare str is the bug under test


def test_card_format_read_once_per_search(session, sushi, monkeypatch):
    """Review PR #155: position_parts searches recursively, the menu is still
    read only once."""
    import api.domain.menu.search as search_mod
    from api.domain.menu import items

    calls = []
    real = items.card_format

    def counting(*a):
        calls.append(1)
        return real(*a)

    monkeypatch.setattr(search_mod, "card_format", counting)
    with pytest.raises(Ambiguous):
        suche(session, sushi, "die 23 und Pho Bo und die 24")
    assert len(calls) == 1


@pytest.mark.latency
def test_prefix_search_stays_within_latency_budget(client, session, tenant_id):
    """300 ms p95 (docs/04) with a menu the size of the register, prefixes included."""
    rows = "".join(
        f"S{i};Sushi Nummer {i};Sushi;4,90;;ja\n" for i in range(1, 54)
    ) + "".join(
        f"{100 + i};Testgericht Nummer {i} mit Reis;Test;9,90;;ja\n" for i in range(200)
    )
    plan = parse(
        {MENU_FILE: KARTE[MENU_FILE] + rows, ALIASES_FILE: KARTE[ALIASES_FILE]}
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)

    assert p95_ms(lambda: post(client, tenant_id, "Es zwölf")) < 300
    assert p95_ms(lambda: post(client, tenant_id, "Sushi zwölf")) < 300
    assert p95_ms(lambda: post(client, tenant_id, "knusprige Ente bitte")) < 300


@pytest.mark.parametrize("said", ["Nummer Z12", "Nummer Z 12", "Nummer H zwölf"])
def test_unknown_prefix_after_marker_is_not_found(session, sushi, said):
    """Codex PR #155, P2: the import allows every prefix; one the menu does not
    have is a named number that does not exist - no follow-up question and
    never the bare number."""
    with pytest.raises(NotFound) as err:
        suche(session, sushi, said)
    assert err.value.say is not None
    assert "Nummer 12 " not in err.value.say


def test_weight_stays_in_the_name():
    """Code review PR #155: in a name "250g" is a weight, not a card number -
    otherwise "Rumpsteak 200g" and "Rumpsteak 300g" cannot be told apart."""
    from api.domain.menu.normalize import normalize_query

    assert normalize_query("Rumpsteak 250g") == "rumpsteak 250g"
    assert normalize_query("Rumpsteak 250 g") == "rumpsteak g"


# --- The judge of spoken orders splits a sentence as the conversation does --------


@pytest.mark.parametrize(
    "said",
    [
        "Einmal die 25 und die S12.",
        "Die S12 und die 25g",
        "Die 25, zweimal die 12 und die S12.",
        "Zweimal die 13, die 25g und einmal die S12.",
        "Die 13, die 12 und die 25",
        "Einmal die 13 und die 99.",
        "Zweimal die 99 und die S12",
        "Die 25, zweimal die 12, die S99 und die S1",
        "Die 13 und Nummer 23h",
        "Die 13 und ist zwölf",
        "Die 13 und die 25 die",
        "Zweimal die 13 die 25 einmal die S12",
        "Die 13 und Sushi eins",
        "Die 13.",
        "Zweimal die drei und äh zwanzig und die 13",
        "Die 13 und die 24, und 30",
        # A spoken correction keeps the sentence whole: the search asks (docs/24).
        "die 23, quatsch, die 24",
        "die 23, ich meine die 24",
        "die 23, ich meine, die 24",
        "die 23, ich mein die 24",
        "die 23, ich meine 24",
        "die 23, die 24 meine ich",
        "die 23, die 24, meine ich",
        "die 23, doch zweimal die 24",
        "die 23, doch die Nummer 24",
        "die 23, quatsch, die 24 mit Reis",
        "die 23, sorry, also die 24",
        "die 23, ich meine ist zwölf",
        "S12, ich meine S1",
        "die 23 und die 13, ich meine die 47",
        "die 23 und die 13, quatsch, die 47",
        "Zweimal die 23, quatsch, die 24 und die S12",
        # Order words, a quantity, a pause and "also" take nothing back.
        "die 23, also die 24",
        "die 13, also dann noch die 24",
        "die 13, ich nehme die 24",
        "die 13, bitte die 24",
        "die 13, noch 24",
        "Ja, also, die 13 und die 24",
        "die 13, die 24 äh und die 12",
        "Quatsch, die 24 und die 13",
        "die 13 und die 25 g",
    ],
)
def test_the_judge_of_spoken_orders_finds_the_positions_of_the_conversation(
    session, sushi, said
):
    """`evals.heard.positions` has no database and no name search: for sentences
    of card numbers it must cut where `position_parts` cuts, or the speech kit
    would judge another conversation than the one guests get (T-10.3)."""
    from api.domain.menu.items import active_numbers
    from evals.heard import Menu, positions

    menu = Menu.from_rows(active_numbers(session, sushi))
    real = [p.strip(" .!?;:") for p in position_parts(session, sushi, said, now=NOW)]
    assert positions(said, menu) == real


# --- #676: a clear card number is never lost in a sentence kept whole -------------


@pytest.mark.parametrize(
    ("said", "parts"),
    [
        ("die 23 und Ente", ["die 23", "Ente"]),
        ("die 23 und Sommerrollen und Ente", ["die 23", "Sommerrollen und Ente"]),
        ("die 23 und die 24 und Ente", ["die 23", "die 24", "Ente"]),
        ("S12 und Ente", ["S12", "Ente"]),
        ("die 23 und Ente und die 24", ["die 23", "Ente", "die 24"]),
    ],
)
def test_a_card_number_stays_a_position_beside_an_unclear_name(
    session, sushi, said, parts
):
    """#676: an unclear or unknown name piece kept the sentence whole, and the
    name search over it dropped the card numbers said before it."""
    assert position_parts(session, sushi, said, now=NOW) == parts


@pytest.fixture
def thirty(session, tenant_id):
    """A number with and without a letter, as the register has them."""
    rows = "30;Ente Kung Pao;Hauptgerichte;12,00;;ja\n30a;Huhn Kung Pao;Hauptgerichte;11,00;;ja\n"
    plan = parse(
        {MENU_FILE: KARTE[MENU_FILE] + rows, ALIASES_FILE: KARTE[ALIASES_FILE]}
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


@pytest.mark.parametrize("said", ["Die 30, A.", "die 30, ah"])
def test_a_letter_after_a_pause_is_not_cut_off_its_number(session, thirty, said):
    """The cut at card numbers must not take the 30 for a 30a and leave the
    letter as a piece of its own."""
    assert position_parts(session, thirty, said, now=NOW) == [said]
    # Both offered, neither taken (#677).
    result = suche(session, thirty, said)
    assert result.match_type == "ambiguous"
    assert sorted(nummern(result)) == ["30", "30a"]


def test_the_same_dish_named_twice_keeps_the_sentence_whole(session, sushi):
    """Codex PR #721: the cut at card numbers skipped the check for one dish
    named in other words, and Pho Bo (the 13) became two positions."""
    said = "die 13 und Pho Bo und S12 und Ente"
    assert position_parts(session, sushi, said, now=NOW) == [said]
    with pytest.raises(Ambiguous):
        suche(session, sushi, said)


@pytest.mark.parametrize(
    "said",
    ["Die 13, meine Frau hat eine Erdnussallergie", "die 13, ich habe keine Allergie"],
)
def test_a_wish_behind_a_card_number_stays_with_it(session, sushi, said):
    """The cut at card numbers leaves a sentence with a wish whole (evals
    allergie_0015 and allergie_0016)."""
    assert position_parts(session, sushi, said, now=NOW) == [said]
    assert nummern(suche(session, sushi, said)) == ["13"]


@pytest.mark.parametrize(
    "said",
    [
        "die 23, die 24, äh, Pho Bo",
        "Pho Bo, äh, die 23",
        "die 23 und Pho Bo statt Wan-Tan-Suppe",
        "die 23, nee, die 24",
    ],
)
@pytest.mark.parametrize("split_check", [True, False])
def test_a_sentence_kept_whole_with_a_card_number_asks(
    session, sushi, said, split_check
):
    """#676: a hesitation or correction keeps the sentence whole; the name
    search stripped the card number and took a name, or the corrected number."""
    with pytest.raises(Ambiguous) as err:
        suche(session, sushi, said, split_check=split_check)
    assert "Welche Nummer" in (err.value.say or "")


def test_a_joined_number_with_a_quantity_is_no_card_number_beside_a_name(
    session, sushi
):
    """Codex PR #721: the check for a card number beside more cut "drei und
    zwanzig" into a 3 and asked, though it is 23 portions of Pho Bo."""
    result = suche(session, sushi, "drei und zwanzig Portionen Pho Bo")
    assert nummern(result) == ["13"]


def test_nee_is_a_correction():
    assert split_positions("die 23, nee, die 24") == ["die 23, nee, die 24"]


def _clear_parts(session, tid, said: str) -> list[str]:
    clear: list[str] = []
    try:
        parts = position_parts(session, tid, said, now=NOW)
    except Ambiguous:
        return clear  # the whole sentence asks back
    for part in parts:
        try:
            found = suche(session, tid, part)
        except (Ambiguous, NotFound):
            continue
        if found.match_type in CLEAR_MATCHES:
            clear.append(part)
    return clear


@pytest.mark.parametrize(
    ("said", "taken_back"),
    [
        ("die 23, ne, die 24", "23"),
        ("die 23, quatsch, die 24", "23"),
        ("die 23, sorry, die 24", "23"),
        ("die 23, doch die 24", "23"),
        ("die 23, Moment, die 24", "23"),
        ("die 23, ich meine, die 24", "23"),
        ("die 23 ohne Zwiebeln, quatsch, die 24", "23"),
        ("zwei Pho Bo, quatsch, die 24", "Pho Bo"),
        ("die 24, ich habe ja Zöliakie, also die 13", "24"),
        # A number with a wish is a position of its own now (docs/24); the
        # correction in front of it still takes the first back.
        ("die 23, quatsch, die 24 mit Reis", "23"),
        ("die 23, ne, die 24 ohne Zwiebeln", "23"),
        ("die 23 ohne Zwiebeln, sorry, die 24 ohne Zwiebeln", "23"),
        ("die 23, Moment, die 13 mit Allergie", "23"),
        # docs/24: without a comma behind the marker the piece hit the number
        # after it, so nothing took the number before it back.
        ("die 23, ich meine die 24", "23"),
        ("die 23, ich meine die 13 mit Allergie", "23"),
        # Deep review of item 25: a quantity in front of the number goes with
        # it, and a number without its article counts as well.
        ("die 23, doch zweimal die 24", "23"),
        ("die 23, quatsch zweimal die 24", "23"),
        ("die 23, ich meine zweimal die 24", "23"),
        ("die 23, ich meine 24", "23"),
        ("S12, ich meine S1", "S12"),
    ],
)
def test_a_spoken_correction_never_books_both(session, sushi, said, taken_back):
    """Review #207, regression of #721: the cut took the corrected 23 as a
    clear position beside the 24. A piece between two numbers that hits no
    dish may take the first back, so the sentence stays whole and asks."""
    clear = _clear_parts(session, sushi, said)
    assert len(clear) < 2, clear
    assert not any(taken_back in part for part in clear), clear


@pytest.fixture
def near_words(session, tenant_id):
    """The sushi menu with dishes a correction word fuzzily hits: "sorry" next
    to "Mango Sorbet", "ne" next to "Nem Rán", "ich meine" next to "Chow
    Mein"."""
    rows = (
        "S1;Lachs Nigiri;Sushi;4,50;;ja\n"
        "S12;Thunfisch Maki;Sushi;5,90;;ja\n"
        "60;Mango Sorbet;Desserts;4,50;;ja\n"
        "61;Nem Rán;Vorspeisen;5,50;;ja\n"
        "62;Chow Mein;Hauptgerichte;11,50;;ja\n"
    )
    plan = parse(
        {MENU_FILE: KARTE[MENU_FILE] + rows, ALIASES_FILE: KARTE[ALIASES_FILE]}
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


# docs/24 "Spoken corrections that still book both numbers" (chain round 4
# item 31): the shapes the deep reviews of 23.11. and 27.11.2026 found that
# hold a card number on both sides of the correction.
_TAKEN_BACK = [
    ("die 23, die 24 meine ich", "23"),
    ("die 23, die 24 meinte ich", "23"),
    ("die 23, die 24, meine ich", "23"),
    ("die 23, die 24 mein ich", "23"),
    ("die 23, die 24 meinte ich doch", "23"),
    ("die 23, die 24 mit Reis meine ich", "23"),
    ("die 23, ich meine die 24 danke", "23"),
    ("die 23, ich mein die 24", "23"),
    ("die 23, ich mein, die 24", "23"),
    ("die 23, sorry, Pho Bo die 13", "23"),
    ("die 23, sorry und eine Erdnussallergie, die 24", "23"),
    ("die 23, sorry, die 24 und eine Erdnussallergie", "23"),
]


@pytest.mark.parametrize(("said", "taken_back"), _TAKEN_BACK)
def test_a_correction_takes_the_number_before_it_back(session, sushi, said, taken_back):
    """The sentence asks instead of booking the corrected number."""
    clear = _clear_parts(session, sushi, said)
    assert len(clear) < 2, clear
    assert not any(taken_back in part for part in clear), clear


@pytest.mark.parametrize(
    ("said", "taken_back"),
    [
        ("die 23, ich meine die 24", "23"),
        ("die 23, ich meinte die 24", "23"),
        ("die 23, ich meine 24", "23"),
        ("die 23, ich mein die 24", "23"),
        ("die 23, ich mein, die 24", "23"),
        ("die 23, die 24 meine ich", "23"),
    ],
)
def test_a_form_of_meinen_takes_back_next_to_chow_mein(
    session, near_words, said, taken_back
):
    """On a menu with "Chow Mein" the search finds a dish in "ich mein", so
    the forms of "meinen" are read as words; "die 23, ich mein, die 24" booked
    the 23, Chow Mein and the 24."""
    clear = _clear_parts(session, near_words, said)
    assert len(clear) < 2, clear
    assert not any(taken_back in part for part in clear), clear


@pytest.mark.parametrize("said", ["die 23, doch 24", "die 23, doch 24 danke"])
def test_a_second_number_the_number_reading_refuses_is_never_booked(
    session, sushi, said
):
    """Left open in docs/24: the number reading takes no number from "doch
    24", so the 23 stays clear and the rest is not found; never both."""
    assert _clear_parts(session, sushi, said) == ["die 23"]


@pytest.mark.parametrize(
    ("said", "clear"),
    [
        # Item 31's deep review: normal orders a broader version asked about.
        # Each keeps the cut of main before item 31 (as computed there).
        ("Ja, also, die 13 und die 24", ["die 13", "die 24"]),
        (
            "Guten Tag, also ich hätte gerne die 13 und die 24",
            ["also ich hätte gerne die 13", "die 24"],
        ),
        (
            "Hallo, ich hätte gern äh die 13 und die 24",
            ["ich hätte gern äh die 13", "die 24"],
        ),
        ("Falsch, ich meinte die Nummer 24.", ["ich meinte die Nummer 24"]),
        ("Okay, super, dann die 13", ["dann die 13"]),
        (
            "Sind bei den Sommerrollen Garnelen drin? Ach, steht ja im Namen, dann zweimal die 24.",
            ["dann zweimal die 24"],
        ),
        ("die 13 und äh die 24", ["die 13", "äh die 24"]),
        (
            "zweimal die 13 und ähm einmal die 24",
            ["zweimal die 13", "ähm einmal die 24"],
        ),
        ("die 13, die 24 äh und die 12", ["die 13", "die 24 äh", "die 12"]),
        ("die 13 und die 24 genau", ["die 13", "die 24 genau"]),
        ("die 23 und die 24 wäre das", ["die 23", "die 24 wäre das"]),
        ("die 13 und die 25 g", ["die 13", "die 25 g"]),
        ("die 13 und die 24 für meine Frau", ["die 13"]),
        ("die 13, die 24 für meine Frau, die 12", ["die 13", "die 12"]),
        ("die 13 und die 24 für meine Frau und die 12", ["die 13", "die 12"]),
        ("die 13, die Sommerrollen für meine Frau und die 12", ["die 13", "die 12"]),
        (
            "die 13, meine Adresse ist Hauptstraße 5, und die 24",
            ["die 13", "und die 24"],
        ),
        ("die 13, also die 24", ["die 13", "also die 24"]),
        ("die 13, also dann noch die 24", ["die 13", "also dann noch die 24"]),
        ("die 13 und dann also noch die 24", ["die 13", "dann also noch die 24"]),
        ("die 13, also, und dann noch die 24", ["die 13", "und dann noch die 24"]),
        ("die 13, also und dann die 24", ["die 13", "dann die 24"]),
        ("die 13 und auch die Sommerrollen", ["die 13", "auch die Sommerrollen"]),
        ("die 13 und als Vorspeise die Sommerrollen", ["die 13"]),
        ("die 13, für meine Frau die Sommerrollen", ["die 13"]),
        (
            "die 13, ich nehme die Sommerrollen",
            ["die 13", "ich nehme die Sommerrollen"],
        ),
        (
            "die 13, eine Frühlingsrolle und die 24",
            ["die 13", "eine Frühlingsrolle", "die 24"],
        ),
        ("die 13, Fruehlingsrollen und die 24", ["die 13", "die 24"]),
        (
            "Pho Bo, ich habe eine Erdnussallergie und die 23",
            ["Pho Bo, ich habe eine Erdnussallergie", "die 23"],
        ),
        ("Pho Bo und äh die Sommerrollen", ["Pho Bo", "äh die Sommerrollen"]),
    ],
)
def test_a_normal_order_is_cut_as_before_item_31(session, sushi, said, clear):
    """ "meine" as a possessive, "also", a pause, a greeting in front and a
    dish said in other words take nothing back; only "ich meine" and "meine
    ich" do."""
    assert _clear_parts(session, sushi, said) == clear


@pytest.mark.parametrize(
    "said",
    [
        "die 23 und die 13, ich meine die 47",
        "die 23 und die 13, ich meine 47",
        "die 23 und die 13, doch zweimal die 47",
    ],
)
def test_a_correction_in_a_list_takes_the_number_before_it_back(session, sushi, said):
    """docs/24: in "die 23 und die 13, ich meine die 47" the marker takes the
    13 back (or the whole list); the sentence asks instead of booking all
    three."""
    clear = _clear_parts(session, sushi, said)
    assert not any("13" in part for part in clear), clear


@pytest.mark.parametrize(
    "said",
    [
        "die 23, ich meine die 13 mit Allergie",
        "die 23 und die 13, ich meine die 47",
        # Deep review of item 25: kept whole, the name search over the wishes
        # found the 24 (Sommerrollen mit Garnelen), a dish nobody named, or
        # answered that nothing was found.
        "Die 23 mit Garnelen, ich meine die 13 mit Garnelen.",
        "die 23 ohne Zwiebeln, ich meine die 24 ohne Zwiebeln",
        "die 23 ohne Zwiebeln, sorry, die 24 ohne Zwiebeln",
    ],
)
def test_a_correction_without_a_comma_makes_the_search_ask(session, sushi, said):
    """docs/24: the whole search asks for the number instead of finding both."""
    with pytest.raises(Ambiguous) as err:
        suche(session, sushi, said)
    assert "Welche Nummer" in (err.value.say or "")


@pytest.mark.parametrize(
    ("said", "clear"),
    [
        ("die 13, ich nehme die 24", ["die 13", "ich nehme die 24"]),
        ("die 13, zweimal die 24", ["die 13", "zweimal die 24"]),
        ("die 13, bitte die 24", ["die 13", "bitte die 24"]),
        ("die 13, noch 24", ["die 13", "noch 24"]),
    ],
)
def test_an_order_word_in_front_of_a_number_takes_nothing_back(
    session, sushi, said, clear
):
    """docs/24: only words that hit no dish and are no filler or quantity take
    the number before them back; "ich nehme", "zweimal", "bitte" leave both."""
    assert _clear_parts(session, sushi, said) == clear


def test_takes_back_wherever_the_old_version_did_on_a_real_menu(session, sushi) -> None:
    """The stub search of test_domain_menu_search_linear.py cannot hold the
    new version to the old one where only the words in front of a number are
    searched (`_words_before_a_number` there). On the test menu with the real
    search, every sentence the old version kept whole (and asked about) stays
    whole: the change only adds questions (deep review of chain round 4 item
    25, "die 23, doch zweimal die 24")."""
    card = card_format(session, sushi)
    find = search_module._piece_search(session, sushi, NOW, None, None, card)
    lost = []
    for sentence in sorted(_test_sentences() | _eval_sentences()):
        pieces = raw_pieces(sentence)
        if len(pieces) < 2:
            continue
        if _old_takes_a_number_back(
            find, pieces, card
        ) and not search_module._takes_a_number_back(find, pieces, card):
            lost.append(sentence)
    assert lost == []


def test_a_number_said_again_is_not_split_off_in_a_part(session, tenant_id):
    """Codex PR #1082: the top split keeps "die 23 mit Erdnussallergie" with
    the part before, since the 23 was said already; the split of that part
    alone forgot the first 23 and cut it off as a third position, with the
    allergy away from the 23 ordered first."""
    said = "die 23 und zweimal die 13, die 23 mit Erdnussallergie"
    assert position_parts(session, tenant_id, said, now=NOW) == [
        "die 23",
        "zweimal die 13, die 23 mit Erdnussallergie",
    ]


@pytest.mark.parametrize(
    ("said", "first"),
    [
        ("Die 13 bitte, ich habe Zöliakie.", "Die 13 bitte"),
        ("die 13, ich reagiere auf Nüsse", "die 13"),
        ("Die 13, danke.", "Die 13"),
        ("die 13, Cola", "die 13"),
        ("die 23, quatsch", "die 23"),
        ("die 23 und Ente, zweimal", "die 23"),
        ("die 13, zwei Cola", "die 13"),
        ("die 13, um 19 Uhr abholen", "die 13"),
    ],
)
def test_a_piece_with_no_number_after_it_takes_nothing_back(
    session, sushi, said, first
):
    """Eval allergie_0026: "ich habe Zöliakie" hits no dish either, but with no
    number after it nothing is corrected; the number stays a clear position of
    its own, as before, and the rest is answered on its own ("danke", an item
    not on the menu)."""
    parts = position_parts(session, sushi, said, now=NOW)
    assert parts[0] == first
    assert _clear_parts(session, sushi, said) == [first]


@pytest.mark.parametrize(
    "said",
    [
        "die 13, zwei Cola, die 24",
        "die 13, Pho Bo für 8,50, die 24",
        "die 13, Schärfe 2, die 24",
    ],
)
def test_a_piece_with_its_own_quantity_is_no_correction(session, sushi, said):
    """Review of #911: a correction carries no quantity, price or time, so
    such a piece between two numbers leaves both numbers clear."""
    assert _clear_parts(session, sushi, said) == ["die 13", "die 24"]


@pytest.mark.parametrize(
    "said", ["Eine Cola 0,5", "ein Wasser 0,75", "die 23 für 8,50"]
)
def test_a_decimal_comma_is_no_separator(session, sushi, said):
    """#676: "0,5" was cut into "0" and a dish 5."""
    assert split_positions(said) == [said]
    assert len(position_parts(session, sushi, said, now=NOW)) == 1


def test_a_comma_with_a_space_between_numbers_still_separates():
    assert split_positions("die 23, 24") == ["die 23", "24"]


@pytest.fixture
def sake(session, tenant_id):
    """Two dishes whose names differ only by a number, an alias on one."""
    rows = "70;Sake 100 ml;Getränke;4,00;;ja\n71;Sake 200 ml;Getränke;7,00;;ja\n"
    plan = parse(
        {
            MENU_FILE: KARTE[MENU_FILE] + rows,
            ALIASES_FILE: KARTE[ALIASES_FILE] + "70;der Sake 100 ml\n",
        }
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


def test_an_alias_never_wins_for_a_dish_that_differs_only_by_its_number(session, sake):
    """#676: "Sake 200 ml" normalises like the alias of the 100 ml and was
    taken as the 100 ml without a question."""
    result = suche(session, sake, "Sake 200 ml")
    assert nummern(result) != ["70"]
    assert result.match_type not in CLEAR_MATCHES or nummern(result) == ["71"]


def test_the_alias_said_as_it_is_still_finds_its_dish(session, sake):
    assert nummern(suche(session, sake, "der Sake 100 ml")) == ["70"]


@pytest.fixture
def menus(session, tenant_id):
    """Three dishes apart only by their number, the bare name an alias of the
    first; 82 lets "Menü fünf" ask (#1272)."""
    rows = "80;Menü 1;Mittagstisch;9,50;;ja\n81;Menü 2;Mittagstisch;10,50;;ja\n82;Menü 5;Mittagstisch;11,50;;ja\n"
    plan = parse(
        {
            MENU_FILE: KARTE[MENU_FILE] + rows,
            ALIASES_FILE: KARTE[ALIASES_FILE] + "80;Menü\n",
        }
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


@pytest.mark.parametrize("said", ["Menü zwei", "Menü 02", "einmal das Menü zwei"])
def test_a_spoken_number_beside_an_alias_asks_like_the_digit(session, menus, said):
    """#1272: the exact alias compared digits only, so "Menü zwei" took the
    alias dish 80 without the question "Menü 2" gets, and "02" was not "2"."""
    digit = suche(session, menus, "Menü 2")
    result = suche(session, menus, said)

    assert result.match_type == "ambiguous"
    assert {"80", "81"} <= set(nummern(result))
    assert (result.match_type, nummern(result)) == (
        digit.match_type,
        nummern(digit),
    )


@pytest.mark.parametrize(
    ("said", "parts"),
    [
        ("Menü zwei und Frühlingsrollen", ["Menü zwei", "Frühlingsrollen"]),
        ("Frühlingsrollen und Menü zwei", ["Frühlingsrollen", "Menü zwei"]),
        ("Menü 2 und Pho Bo", ["Menü 2", "Pho Bo"]),
        ("Menü eins und Pho Bo", ["Menü eins", "Pho Bo"]),
    ],
)
def test_an_alias_that_asks_stays_a_position_of_its_own(session, menus, said, parts):
    """#1272 review: an alias piece that asks which dish ("Menü zwei") went
    back to the whole sentence, whose name search found the other dish alone
    and dropped the Menü without a question."""
    assert position_parts(session, menus, said, now=NOW) == parts


def test_a_decomposed_spoken_number_counts_in_the_alias_step(session, menus):
    """The alias match reads the NFC query, so the numbers must too."""
    said = unicodedata.normalize("NFD", "Menü fünf")
    assert said != "Menü fünf"
    assert suche(session, menus, said).match_type == "ambiguous"


def test_a_spoken_quantity_before_the_alias_asks_which_menu(session, menus):
    """ "zwei Menü" reads as dish number 2 (as "2 Menü"): ask, never guess."""
    assert suche(session, menus, "zwei Menü").match_type == "ambiguous"


@pytest.mark.parametrize("said", ["Menü 1", "Menü eins", "Menü 01"])
def test_the_number_of_the_alias_dish_still_finds_it(session, menus, said):
    assert nummern(suche(session, menus, said)) == ["80"]


@pytest.mark.parametrize(
    ("said", "numbers"),
    [
        ("Menü zwei", {"2"}),
        ("Menü 02", {"2"}),
        ("Sake 1000 ml", {"1000"}),
        ("zweimal Menü", set()),
        ("zwei Hundert-Blumen-Tee", {"2", "100", "200"}),
        ("Pizza 20, 5", {"20", "5"}),
    ],
)
def test_the_guest_s_numbers_count_every_reading(said, numbers):
    """#1272: number words count, leading zeros do not, digits from 1000 up
    count, and a number joined with its neighbour counts alone too."""
    assert search_module._said_numbers(said) == numbers


@pytest.mark.parametrize(
    ("name", "digits"),
    [
        ("Menü 02", {"2"}),
        ("Menü 0", {"0"}),
        ("Menü 00", {"0"}),
        ("Menü \uff12", {"2"}),
        ("Acht Schätze", set()),
        ("Pizza 20/5", {"20", "5"}),
    ],
)
def test_a_dish_name_counts_its_digits_only(name, digits):
    """#1272 review: a number word in a name lets the dish join the question,
    as before; only digits keep a dish out."""
    assert search_module._digits(name) == digits


def test_the_bare_alias_still_takes_its_dish(session, menus):
    assert nummern(suche(session, menus, "Menü")) == ["80"]


@pytest.fixture
def duck(session, tenant_id):
    """The alias of one dish is the exact name of another (audit menu-1)."""
    rows = "51;Entenbrust;Hauptgerichte;16,90;;ja\n52;Ente;Hauptgerichte;13,90;;ja\n"
    plan = parse(
        {
            MENU_FILE: KARTE[MENU_FILE] + rows,
            ALIASES_FILE: KARTE[ALIASES_FILE] + "51;Ente\n51;Entenbrust\n",
        }
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


@pytest.mark.parametrize("said", ["Ente", "2x Ente", "einmal die Ente, bitte"])
def test_an_exact_alias_never_wins_over_a_dish_with_that_name(session, duck, said):
    """Audit menu-1: "Ente" is an alias of 51 and the name of 52; the search
    took 51 as a single alias hit and never offered 52."""
    result = suche(session, duck, said)
    assert result.match_type == "ambiguous"
    assert nummern(result) == ["51", "52"]


def test_a_named_dish_beside_an_alias_of_another_is_no_named_dish(session, duck):
    """Audit menu-1: the wish search took the alias dish the same way."""
    assert len(search_module._named_dishes(session, duck, "Ente")) == 2


@pytest.fixture
def pizza(session, tenant_id):
    """A clear "Pizza" and two dishes for the whole "Pizza mit Salami": 61 and
    62 by a shared alias, 63 by its exact name."""
    rows = (
        "60;Pizza;Hauptgerichte;8,00;;ja\n"
        "61;Pizza Salami klein;Hauptgerichte;9,00;;ja\n"
        "62;Pizza Salami groß;Hauptgerichte;11,00;;ja\n"
        "63;Pizza mit Schinken;Hauptgerichte;10,00;;ja\n"
        "64;Pizza Schinken spezial;Hauptgerichte;12,00;;ja\n"
    )
    aliases = (
        "60;Pizza\n61;Pizza mit Salami\n62;Pizza mit Salami\n64;Pizza mit Schinken\n"
    )
    plan = parse(
        {
            MENU_FILE: KARTE[MENU_FILE] + rows,
            ALIASES_FILE: KARTE[ALIASES_FILE] + aliases,
        }
    )
    assert plan.ok, plan.errors
    apply(session, tenant_id, plan, now=NOW)
    return tenant_id


@pytest.mark.parametrize(
    ("said", "numbers"),
    [
        ("Pizza mit Salami", ["61", "62"]),
        ("Pizza mit Schinken", ["63", "64"]),
        ("Pizza mit Salami ohne Zwiebeln", ["61", "62"]),
    ],
)
def test_a_whole_name_of_several_dishes_asks_instead_of_a_wish(
    session, pizza, said, numbers
):
    """Codex PR #1261: the whole phrase names several dishes; the wish search
    took the plain Pizza with the wish "mit Salami" instead of asking."""
    result = suche(session, pizza, said)
    assert result.match_type == "ambiguous"
    assert nummern(result) == numbers


def test_an_alias_equal_to_its_own_name_stays_one_dish(session, duck):
    """51 carries its own name as alias: still one clear alias hit."""
    result = suche(session, duck, "Entenbrust")
    assert result.match_type == "alias" and nummern(result) == ["51"]


@pytest.mark.parametrize("said", ["Nummer da 12", "Nummer ab 12"])
def test_not_found_keeps_letters_that_are_no_prefix_of_the_menu(session, sushi, said):
    """Deep review of #987: two letters the guest said apart are not a prefix of
    this menu, so the sentence keeps them as heard instead of spelling them."""
    with pytest.raises(NotFound) as err:
        suche(session, sushi, said)
    assert err.value.say is not None
    assert f"Nummer {said.split()[1]}12 " in err.value.say
