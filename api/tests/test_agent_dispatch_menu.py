"""agent/dispatch.py: Menue-Tools fuer den Agenten (search_menu, get_item_details,
draft_order, confirm fuer Bestellungen).

Die Tools laufen wie die Stufe-1-Tools ohne HTTP-Umweg. Zwei Dinge sind hier
anders als ueber HTTP: search_menu zerlegt einen Satz mit mehreren Positionen
vorher und sucht je Teil (docs/04 §search_menu: die Zerlegung gehoert zum
Bestellfluss), und draft_order bekommt seinen idempotency_key vom Code, nie
vom Modell.
"""

import uuid

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from api.agent.dispatch import SAY_ALLERGY_SCOPE, _split_allergy, dispatch
from api.agent.state import ConversationState, apply_tool_result
from api.domain.menu.wishes import classify_wish
from api.models import Call, MenuItem, Order
from api.schemas.menu import Wish
from api.tests.test_domain_draft_order import NOW, _call, _tenant


@pytest.fixture
def session(migrated_db_url):
    engine = create_engine(migrated_db_url)
    with Session(engine) as s:
        yield s
    engine.dispose()


@pytest.fixture
def tenant_id(session) -> uuid.UUID:
    return _tenant(session, "Testbetrieb")


@pytest.fixture
def call_id(session, tenant_id) -> uuid.UUID:
    return _call(session, tenant_id)


def run(session, tenant_id, call_id, name, args):
    return dispatch(session, call_id, tenant_id, name, args, now=NOW)


def item_id(session, tenant_id, number: str) -> str:
    return str(
        session.scalar(
            select(MenuItem.id).where(
                MenuItem.tenant_id == tenant_id, MenuItem.number == number
            )
        )
    )


def order_body(session, tenant_id, **over) -> dict:
    return {
        "type": "pickup",
        "customer": {"name": "Müller", "phone": "0721 555 1234"},
        "items": [{"menu_item_id": item_id(session, tenant_id, "23"), "quantity": 2}],
        **over,
    }


# --- search_menu -------------------------------------------------------------------


def test_search_menu_eine_position(session, tenant_id, call_id):
    result = run(session, tenant_id, call_id, "search_menu", {"query": "die 23"})

    assert result.ok
    assert result.data["match_type"] == "exact_number"
    assert [r["number"] for r in result.data["results"]] == ["23"]


def test_search_menu_zerlegt_mehrere_positionen(session, tenant_id, call_id):
    """Ueber HTTP waere das ambiguous ("der Reihe nach"). Der Agent fragt
    stattdessen je Teil und bekommt alle Positionen in einem Zug zurueck."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 23 und einmal Pho Bo"},
    )

    assert result.ok
    assert result.data["match_type"] == "positions"
    parts = result.data["positions"]
    assert [p["query"] for p in parts] == ["die 23", "einmal Pho Bo"]
    assert [p["results"][0]["number"] for p in parts] == ["23", "13"]
    assert all(p["ok"] for p in parts)


def test_search_menu_teil_nicht_gefunden_bleibt_sichtbar(session, tenant_id, call_id):
    """Ein Teil ohne Treffer faellt nicht weg: er steht mit error_code und say da."""
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "die 23 und die 99"}
    )

    assert result.ok
    first, second = result.data["positions"]
    assert first["ok"] and first["results"][0]["number"] == "23"
    assert not second["ok"]
    assert second["error_code"] == "not_found"
    assert "99" in second["say"]


def test_search_menu_nicht_gefunden_als_ganzes(session, tenant_id, call_id):
    result = run(session, tenant_id, call_id, "search_menu", {"query": "Schnitzel"})

    assert not result.ok
    assert result.error_code == "not_found"
    assert result.say


# --- get_item_details --------------------------------------------------------------


def test_get_item_details(session, tenant_id, call_id):
    result = run(
        session,
        tenant_id,
        call_id,
        "get_item_details",
        {"menu_item_id": item_id(session, tenant_id, "47"), "allergen_question": False},
    )

    assert result.ok
    assert result.data["number"] == "47"
    assert {g["group"] for g in result.data["option_groups"]} == {"Fleisch", "Sauce"}


def test_get_item_details_ohne_allergenfrage_ist_invalid_input(
    session, tenant_id, call_id
):
    result = run(
        session,
        tenant_id,
        call_id,
        "get_item_details",
        {"menu_item_id": item_id(session, tenant_id, "47")},
    )
    assert not result.ok and result.error_code == "invalid_input"


# --- draft_order und confirm -------------------------------------------------------


def test_draft_order_erzeugt_eigenen_idempotency_key(session, tenant_id, call_id):
    body = order_body(session, tenant_id)
    first = run(session, tenant_id, call_id, "draft_order", body)
    # Modell-Retry mit denselben Angaben: kein zweiter Entwurf.
    again = run(session, tenant_id, call_id, "draft_order", body)

    assert first.ok and again.ok
    assert first.data["order_id"] == again.data["order_id"]
    assert first.data["readback"].startswith("Zweimal Nummer 23 Frühlingsrollen.")
    assert session.scalar(select(func.count()).select_from(Order)) == 1


def test_draft_order_mit_geaenderter_menge_ist_ein_neuer_entwurf(
    session, tenant_id, call_id
):
    """Korrigiert der Gast nach dem Vorlesen, entsteht ein neuer Entwurf mit
    neuem readback - sonst bestaetigte das naechste Ja die alte Menge."""
    first = run(
        session, tenant_id, call_id, "draft_order", order_body(session, tenant_id)
    )
    items = [{"menu_item_id": item_id(session, tenant_id, "23"), "quantity": 3}]
    second = run(
        session,
        tenant_id,
        call_id,
        "draft_order",
        order_body(session, tenant_id, items=items),
    )

    assert second.data["order_id"] != first.data["order_id"]
    assert second.data["readback"].startswith("Dreimal")


def test_draft_order_fehler_kommt_mit_say(session, tenant_id, call_id):
    items = [{"menu_item_id": item_id(session, tenant_id, "47"), "quantity": 1}]
    result = run(
        session,
        tenant_id,
        call_id,
        "draft_order",
        order_body(session, tenant_id, items=items),
    )

    assert not result.ok
    assert result.error_code == "invalid_input"
    assert result.say == "Welche Auswahl bei Fleisch möchten Sie zu Ente knusprig?"


def test_confirm_fuer_bestellung(session, tenant_id, call_id):
    draft = run(
        session, tenant_id, call_id, "draft_order", order_body(session, tenant_id)
    )
    result = run(
        session,
        tenant_id,
        call_id,
        "confirm",
        {"entity": "order", "entity_id": draft.data["order_id"]},
    )

    assert result.ok
    assert result.data["pickup_code"] == "A1"


def test_jeder_aufruf_landet_in_tool_calls(session, tenant_id, call_id):
    run(session, tenant_id, call_id, "search_menu", {"query": "die 23"})
    run(session, tenant_id, call_id, "draft_order", order_body(session, tenant_id))
    session.expire_all()
    names = [e["name"] for e in session.get(Call, call_id).tool_calls]
    assert names == ["search_menu", "draft_order"]


# --- Zustand -----------------------------------------------------------------------


def test_draft_order_setzt_readback_pending_und_order_id(session, tenant_id, call_id):
    state = ConversationState(call_id=call_id, tenant_id=tenant_id)
    result = run(
        session, tenant_id, call_id, "draft_order", order_body(session, tenant_id)
    )
    apply_tool_result(state, "draft_order", result)

    assert state.stage == "readback_pending"
    assert state.intent == "pickup"
    assert str(state.order_id) == result.data["order_id"]
    # Ohne order_id im Prompt kann das Modell beim Ja kein entity_id liefern.
    assert state.to_prompt_json()["order_id"] == result.data["order_id"]


# --- Zerlegen mit der Karte (Codex PR #127, P1) --------------------------------------


def test_zweites_gericht_ohne_menge_faellt_nicht_weg(session, tenant_id, call_id):
    """ "die 23 und Pho Bo": split_positions laesst den Satz ganz, weil "Pho Bo"
    ohne Menge keine Position eroeffnet. Die Namenssuche ueber den ganzen Satz
    faende nur Pho Bo. Mit der Karte ist klar: beide Teile treffen je ein
    anderes Gericht, also zwei Positionen."""
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "die 23 und Pho Bo"}
    )

    assert result.ok
    assert result.data["match_type"] == "positions"
    assert [p["results"][0]["number"] for p in result.data["positions"]] == [
        "23",
        "13",
    ]


def test_third_dish_without_a_quantity_is_taken_with_the_others(
    session, tenant_id, call_id
):
    """Eval abholung_0081: of "Einmal die 23, zweimal die 47 und Pho Bo" the
    sentence alone cut off "zweimal die 47 und Pho Bo", and that part came back
    as a question with neither dish taken. All three come back as positions."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "Einmal die 23, zweimal die 47 und Pho Bo"},
    )

    assert result.ok and result.data["match_type"] == "positions"
    assert [p["results"][0]["number"] for p in result.data["positions"]] == [
        "23",
        "47",
        "13",
    ]


def test_a_missing_number_next_to_a_name_is_said_and_not_swallowed(
    session, tenant_id, call_id
):
    """Eval abholung_0082: "Zweimal die 99 und Pho Bo" came back as Pho Bo
    alone, with the quantity of the dish that does not exist."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "Zweimal die 99 und Pho Bo"},
    )

    assert result.ok and result.data["match_type"] == "positions"
    missing, found = result.data["positions"]
    assert (missing["ok"], missing["error_code"]) == (False, "not_found")
    assert "99" in missing["say"]
    assert found["results"][0]["number"] == "13" and found["query"] == "Pho Bo"
    # The split's own sentence names the missing number after the dish it
    # took: a model speaks that sentence word for word (#1115, option A).
    say = result.data["say"]
    assert "13, Pho Bo" in say and say.endswith(missing["say"])


def sell_out(session, tenant_id, number: str) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from sqlalchemy import update

    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == number)
        .values(sold_out_until=datetime(2030, 1, 1, tzinfo=ZoneInfo("UTC")))
    )
    session.commit()


def test_a_sold_out_part_is_said_in_the_splits_sentence(session, tenant_id, call_id):
    """#1115, eval abholung_0063: the sold-out sentence stood in its position
    alone and was never said."""
    sell_out(session, tenant_id, "13")
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "die 23 und die 13"}
    )

    _, out = result.data["positions"]
    assert "heute leider aus" in out["say"]
    say = result.data["say"]
    assert say.index("die 23, Frühlingsrollen") < say.index(out["say"])


def test_several_open_parts_tell_first_and_ask_in_order(session, tenant_id, call_id):
    """#1115: every part not taken is said. What tells comes first, what asks
    after it, in order, so the sentence ends in a question; none is held back,
    as a model keeps nothing of this result for the next turn (deep review)."""
    sell_out(session, tenant_id, "13")
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 98, die 13 und die 99"},
    )

    first, out, last = result.data["positions"]
    assert result.data["say"] == f"{out['say']} {first['say']} {last['say']}"


def test_a_question_mark_in_the_guests_words_asks_nothing(session, tenant_id, call_id):
    """#1115 review: the repeat carries the guest's words, "?" included; it
    is told, so the missing number is still said and asked."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 23 ohne Zwiebeln? Geht das? Und die 99"},
    )

    first, missing = result.data["positions"]
    assert "?" in first["wish"]["text"]
    assert result.data["say"].endswith(missing["say"])


@pytest.mark.parametrize("sold_out", [False, True])
def test_no_part_asks_beside_the_question_for_the_ingredient(
    session, tenant_id, call_id, sold_out
):
    """#1115 deep review with Codex PR #139, P1: an allergy without its
    ingredient makes the model ask what it is against; a part's question
    beside it would have "Die 98." noted as the ingredient. It waits in its
    position, as before #1115, also when the allergic dish is out."""
    if sold_out:
        sell_out(session, tenant_id, "13")
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 13 mit Allergie und die 99"},
    )

    missing = result.data["positions"][-1]
    assert missing["error_code"] == "not_found" and "99" in missing["say"]
    assert "99" not in (result.data["say"] or "")


def test_a_waiting_allergy_without_its_ingredient_still_asks_the_open_part(
    session, tenant_id, call_id
):
    """#1115 sweep: an allergy that waits for its dishes is asked about with
    the scope, not the ingredient, so the open part asks before it."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 23 und die 13 mit Allergie und die 99"},
    )

    missing = result.data["positions"][-1]
    assert result.data["say"].endswith(f"{missing['say']} {SAY_ALLERGY_SCOPE}")


def test_two_parts_that_ask_alike_both_ask(session, tenant_id, call_id):
    """#1115 sweep: two parts not on the card ask the same sentence; merged,
    one of them would be lost, as nothing carries it to the next turn."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 98 und die 98"},
    )

    first, second = result.data["positions"]
    assert first["say"] == second["say"]
    assert result.data["say"] == f"{first['say']} {second['say']}"


def test_the_same_sold_out_dish_twice_is_said_once(session, tenant_id, call_id):
    """#1115 review: two parts with the same sentence say it once."""
    sell_out(session, tenant_id, "13")
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "die 13 und die 13"}
    )

    assert [p["say"] for p in result.data["positions"]].count(
        result.data["positions"][0]["say"]
    ) == 2
    assert result.data["say"] == result.data["positions"][0]["say"]


def test_an_open_part_asks_before_the_allergy_scope(session, tenant_id, call_id):
    """#1115 with #1082: a dish of the sentence is still open, so its question
    comes first; the core still asks the scope (Maxi, 27.11.2026, #1067), last,
    or nothing would ask it in the next turn (deep review)."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 99, die 23 und die 13 mit Erdnussallergie"},
    )

    missing = result.data["positions"][0]
    assert result.data["allergy"]["text"] == "WICHTIG !!! Allergie: Erdnuss"
    assert result.data["say"].endswith(f"{missing['say']} {SAY_ALLERGY_SCOPE}")


def test_umgekehrte_reihenfolge(session, tenant_id, call_id):
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "Pho Bo und die 23"}
    )

    assert result.data["match_type"] == "positions"
    assert [p["results"][0]["number"] for p in result.data["positions"]] == [
        "13",
        "23",
    ]


def test_name_mit_und_bleibt_ein_gericht(session, tenant_id, call_id):
    """Trifft ein Stueck nichts, war das "und" Teil eines Namens: ganz lassen."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "Frühlingsrollen und Salat"},
    )

    assert result.data.get("match_type") != "positions"


def test_selbstkorrektur_wird_nicht_mit_der_karte_zerlegt(session, tenant_id, call_id):
    """ "die 23, äh, 24" meint eine Position: die Sperren von split_positions
    gelten auch fuer den Gegencheck mit der Karte."""
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "die 23, äh, 24"}
    )
    assert result.data.get("match_type") != "positions"


# --- Wiederholen, was verstanden wurde (Maxi, PR #127) -------------------------------


def test_nummern_werden_als_nummern_wiederholt(session, tenant_id, call_id):
    """The guest names numbers: the agent repeats each with the dish of the
    menu, so a 14 heard as 40 is caught at once (#1131). The sentence
    comes from the code, not from the model."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 23, die 13 und die 47"},
    )

    assert result.ok
    assert (
        "die 23, Frühlingsrollen, die 13, Pho Bo und die 47, Ente knusprig"
        in result.data["say"]
    )
    assert result.say == result.data["say"]


def test_namen_werden_mit_dem_namen_der_karte_wiederholt(session, tenant_id, call_id):
    """Der Gast beschreibt das Gericht: wiederholt wird, wie es auf der Karte
    heisst, mit Nummer - ein falscher Treffer faellt so sofort auf."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "Frühlingsrollen und knusprige Ente"},
    )

    assert "die 23, Frühlingsrollen und die 47, Ente knusprig" in result.data["say"]


def test_auch_ein_einzelnes_gericht_wird_wiederholt(session, tenant_id, call_id):
    by_number = run(session, tenant_id, call_id, "search_menu", {"query": "die 23"})
    by_name = run(
        session, tenant_id, call_id, "search_menu", {"query": "knusprige Ente bitte"}
    )

    assert "die 23, Frühlingsrollen" in by_number.say
    assert "die 47, Ente knusprig" in by_name.say


def test_teil_ohne_treffer_behaelt_seinen_satz(session, tenant_id, call_id):
    """Only what is clear is repeated. A part without a hit keeps its say, and
    the split's sentence carries it behind the repeat (#1115)."""
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "die 23 und die 99"}
    )
    missing = result.data["positions"][1]
    assert "99" in missing["say"]
    assert "die 23, Frühlingsrollen" in result.data["say"]
    assert result.data["say"].endswith(missing["say"])


def test_nothing_clear_asks_every_open_part(session, tenant_id, call_id):
    """Nothing clear to repeat: each open part asks, one after the other."""
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "die 98 und die 99"}
    )
    first, second = result.data["positions"]
    assert result.data["say"] == f"{first['say']} {second['say']}"


def test_wiederholung_klingt_nicht_immer_gleich_ist_aber_reproduzierbar(
    session, tenant_id, call_id
):
    """Verschiedene Einleitungen, damit es nicht wie eine Ansage klingt. Gewaehlt
    wird aus dem Gesagten, nicht zufaellig: ein Replay sagt dasselbe (docs/08)."""
    queries = ["die 23", "die 13", "die 47", "Nummer 23", "Pho Bo", "Frühlingsrollen"]
    says = [
        run(session, tenant_id, call_id, "search_menu", {"query": q}).say
        for q in queries
    ]
    leads = {s.split("die ")[0] for s in says}
    assert len(leads) > 1
    again = run(session, tenant_id, call_id, "search_menu", {"query": "die 23"}).say
    assert again == says[0]


def test_schluessel_vom_modell_wird_ignoriert(session, tenant_id, call_id):
    """Codex PR #127, P1: den Schluessel bildet der Code aus dem Anruf, nie das
    Modell. Ein erfundener oder wiederverwendeter Schluessel eines anderen
    Anrufs darf dessen Bestellung nicht in diesen Anruf holen."""
    other_call = _call(session, tenant_id)
    foreign = run(
        session,
        tenant_id,
        other_call,
        "draft_order",
        order_body(
            session, tenant_id, customer={"name": "Fremd", "phone": "0721 5559999"}
        ),
    )
    fremder_schluessel = session.get(Order, uuid.UUID(foreign.data["order_id"]))
    result = run(
        session,
        tenant_id,
        call_id,
        "draft_order",
        order_body(
            session, tenant_id, idempotency_key=fremder_schluessel.idempotency_key
        ),
    )

    assert result.ok
    assert result.data["order_id"] != foreign.data["order_id"]
    assert "Fremd" not in result.data["readback"]


# --- Wuensche (T-4.10) -------------------------------------------------------------


def test_hinweis_wird_mit_wiederholt(session, tenant_id, call_id):
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "die 23 ohne Karotten"}
    )
    assert "die 23, Frühlingsrollen, ohne Karotten" in result.say
    assert result.data["wish"]["kind"] == "note"


def test_option_der_karte_mit_aufpreis_wird_mit_wiederholt(session, tenant_id, call_id):
    """Der Aufpreis kommt aus item_options und wird sofort gesagt (D8)."""
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "Ente knusprig mit Erdnuss"},
    )
    assert "die 47, Ente knusprig mit Erdnuss, 50 Cent Aufpreis" in result.say
    assert result.data["wish"]["option"] == "Erdnuss"
    assert result.data["wish"]["price_delta_cents"] == 50


def test_unbekannter_wunsch_hat_seinen_satz_ohne_wiederholung(
    session, tenant_id, call_id
):
    result = run(
        session, tenant_id, call_id, "search_menu", {"query": "die 23 mit Pommes"}
    )
    assert result.say.startswith("Den Wunsch „mit Pommes“ kann ich leider nicht")


@pytest.mark.allergen_answers
def test_allergie_wiederholt_das_gericht_und_sagt_den_hinweis(
    session, tenant_id, call_id
):
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "Pho Bo, ich habe eine Erdnussallergie"},
    )
    assert "die 13, Pho Bo" in result.say
    assert "frei davon" in result.say
    assert "Erdnussallergie" not in result.say


def test_wunsch_in_einer_aufzaehlung(session, tenant_id, call_id):
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 23 ohne Karotten und Pho Bo"},
    )
    assert result.data["match_type"] == "positions"
    first, second = result.data["positions"]
    assert first["wish"]["kind"] == "note"
    assert second["wish"] is None
    assert (
        "die 23, Frühlingsrollen, ohne Karotten und die 13, Pho Bo"
        in result.data["say"]
    )


@pytest.mark.parametrize(
    ("query", "wishes"),
    [
        (
            "die 23 ohne Karotten und die 13 ohne Zwiebeln",
            [("note", "ohne Karotten"), ("note", "ohne Zwiebeln")],
        ),
        ("die 23 und die 13 ohne Zwiebeln", [None, ("note", "ohne Zwiebeln")]),
    ],
)
def test_each_number_in_a_list_keeps_its_own_wish(
    session, tenant_id, call_id, query, wishes
):
    """docs/24, own test PR #139: a second number with a wish of its own was
    glued to the first position, and the sentence ended in "nicht gefunden,
    Nummer?". Each number is its own position now, its wish stays with it."""
    result = run(session, tenant_id, call_id, "search_menu", {"query": query})
    assert result.data["match_type"] == "positions"
    first, second = result.data["positions"]
    assert [p["results"][0]["number"] for p in (first, second)] == ["23", "13"]
    assert [
        (p["wish"]["kind"], p["wish"]["text"]) if p["wish"] else None
        for p in (first, second)
    ] == wishes
    assert result.data["allergy"] is None


@pytest.mark.parametrize(
    ("query", "wishes", "allergy"),
    [
        (
            "die 23 ohne Karotten und die 13 mit Allergie",
            [("note", "ohne Karotten"), None],
            "mit Allergie",
        ),
        (
            "die 23 und die 13 mit Erdnussallergie",
            [None, None],
            "WICHTIG !!! Allergie: Erdnuss",
        ),
        (
            "die 23 und Pho Bo mit Erdnussallergie",
            [None, None],
            "WICHTIG !!! Allergie: Erdnuss",
        ),
        (
            "die 23 und die 13, ich habe eine Erdnussallergie",
            [None, None],
            "WICHTIG !!! Allergie: Erdnuss",
        ),
        # A removal said with the allergy stays on its dish (Codex PR #1082).
        (
            "die 23 ohne Erdnüsse, mit Allergie und die 13",
            [("note", "ohne Erdnüsse"), None],
            "mit Allergie",
        ),
    ],
)
def test_an_allergy_with_several_dishes_is_asked_about(
    session, tenant_id, call_id, query, wishes, allergy
):
    """Maxi, 27.11.2026 (#1067): where an allergy stands in a sentence of
    several dishes says nothing about whose dishes it is for. It goes on none
    of them; the core asks whether it holds for all or for one."""
    result = run(session, tenant_id, call_id, "search_menu", {"query": query})
    assert result.data["match_type"] == "positions"
    first, second = result.data["positions"]
    assert [
        (p["wish"]["kind"], p["wish"]["text"]) if p["wish"] else None
        for p in (first, second)
    ] == wishes
    assert result.data["allergy"]["text"] == allergy
    assert result.data["say"].endswith(SAY_ALLERGY_SCOPE)
    assert "frei davon" not in result.data["say"]


def test_a_removal_said_with_the_allergy_stays_on_its_dish():
    """Codex PR #1082: with the ingredient known the removal is in the text."""
    kept, allergy = _split_allergy(
        Wish(
            text="WICHTIG !!! Allergie: Erdnuss. Ohne Zwiebeln",
            kind="allergy",
            ingredient="Erdnuss",
        )
    )
    assert kept is not None and (kept.kind, kept.text) == ("note", "Ohne Zwiebeln")
    assert allergy.text == "WICHTIG !!! Allergie: Erdnuss"
    alone, same = _split_allergy(
        Wish(text="WICHTIG !!! Allergie: Erdnuss", kind="allergy", ingredient="Erdnuss")
    )
    assert alone is None and same.text == "WICHTIG !!! Allergie: Erdnuss"


def test_a_kein_behind_the_allergy_goes_with_the_allergy():
    """Deep review of the "kein X" fix: said behind the allergy it is the
    guest's word about the allergy, so it waits for the dishes with it and is
    not pinned to one dish as its own removal."""
    wish = classify_wish("ich habe eine Erdnussallergie, kein Sesam", [])
    assert wish is not None
    kept, allergy = _split_allergy(wish)
    assert kept is None
    assert allergy.text == "WICHTIG !!! Allergie: Erdnuss, kein Sesam"


def test_an_allergy_with_one_dish_stays_with_it(session, tenant_id, call_id):
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 13 mit Erdnussallergie"},
    )
    assert result.data["wish"]["kind"] == "allergy"
    assert SAY_ALLERGY_SCOPE not in result.say


def search_with_cart(session, tenant_id, call_id, query, *numbers):
    in_cart = [item_id(session, tenant_id, number) for number in numbers]
    args = {"query": query}
    return dispatch(
        session, call_id, tenant_id, "search_menu", args, now=NOW, in_cart=in_cart
    )


def test_an_allergy_with_one_dish_waits_when_the_order_holds_another(
    session, tenant_id, call_id
):
    """#1084: with another dish in the order the allergy goes on none by its
    place; the same dish in the order is no other dish."""
    query = "die 13 mit Erdnussallergie"
    result = search_with_cart(session, tenant_id, call_id, query, "23")
    assert result.data["match_type"] == "positions"
    [position] = result.data["positions"]
    assert position["wish"] is None
    assert result.data["allergy"]["text"] == "WICHTIG !!! Allergie: Erdnuss"
    assert result.data["say"].endswith(SAY_ALLERGY_SCOPE)
    same = search_with_cart(session, tenant_id, call_id, query, "13")
    assert same.data["wish"]["kind"] == "allergy"
    assert SAY_ALLERGY_SCOPE not in same.say


def test_a_sold_out_dish_with_an_allergy_is_not_asked_about(
    session, tenant_id, call_id
):
    """Review of #1084: the scope question about a dish that is out hid its
    sold-out sentence in the position. The guest hears that it is out."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from sqlalchemy import update

    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == "13")
        .values(sold_out_until=datetime(2030, 1, 1, tzinfo=ZoneInfo("UTC")))
    )
    session.commit()
    query = "die 13 mit Erdnussallergie"
    result = search_with_cart(session, tenant_id, call_id, query, "23")
    assert result.data["match_type"] != "positions"
    assert "heute leider aus" in result.say
    assert SAY_ALLERGY_SCOPE not in result.say


def test_wiederholung_mit_leeren_vorgaben_ist_derselbe_entwurf(
    session, tenant_id, call_id
):
    """Offener Punkt aus PR #127 (T-4.10): ein Modell-Retry mit `options: []` und
    `note: null` statt weggelassener Felder ist dieselbe Bestellung - der
    Schluessel kommt aus der gepruefen Form, nicht aus den rohen Argumenten."""
    body = order_body(session, tenant_id)
    first = run(session, tenant_id, call_id, "draft_order", body)
    explicit = {
        **body,
        "items": [{**i, "options": [], "note": None} for i in body["items"]],
    }
    again = run(session, tenant_id, call_id, "draft_order", explicit)
    assert again.data["order_id"] == first.data["order_id"]
    assert session.scalar(select(func.count()).select_from(Order)) == 1


def test_hinweise_der_teile_stehen_im_satz_der_antwort(session, tenant_id, call_id):
    """Codex PR #139, P1: in einer Aufzaehlung fielen "kann ich nicht anbieten" und
    der Hinweis zur Allergie weg - nur die Wiederholung stand im Satz."""
    unknown = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 23 mit Pommes und Pho Bo"},
    )
    assert unknown.data["match_type"] == "positions"
    assert "kann ich leider nicht anbieten" in unknown.data["say"]
    allergy = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "Pho Bo, ich habe eine Erdnussallergie und die 23"},
    )
    assert allergy.data["match_type"] == "positions"
    # With several dishes the allergy belongs to none by its place: the core
    # asks for its dishes (Maxi, 27.11.2026), not "frei davon" about one.
    assert allergy.data["say"].endswith(SAY_ALLERGY_SCOPE)


def test_ausverkauft_mit_wunsch_nur_einmal(session, tenant_id, call_id):
    """(7) Ausverkauft und ein Wunsch dazu: der Satz "heute aus" steht nicht
    zusaetzlich unter den Pflichtsaetzen der Antwort."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from sqlalchemy import update

    session.execute(
        update(MenuItem)
        .where(MenuItem.tenant_id == tenant_id, MenuItem.number == "23")
        .values(sold_out_until=datetime(2030, 1, 1, tzinfo=ZoneInfo("UTC")))
    )
    session.commit()
    result = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 23 mit Pommes und Pho Bo"},
    )
    # Once, from the part's own sentence (#1115), never also as a wish notice.
    assert result.data["say"].count("heute leider aus") == 1
    assert "heute leider aus" in result.data["positions"][0]["say"]
    # An allergy of the sentence waits for its dishes; the dish's sold-out
    # sentence stays (Codex PR #1082).
    allergy = run(
        session,
        tenant_id,
        call_id,
        "search_menu",
        {"query": "die 23 mit Erdnussallergie und Pho Bo"},
    )
    assert allergy.data["allergy"] is not None
    assert "heute leider aus" in allergy.data["positions"][0]["say"]
    assert allergy.data["say"].count("heute leider aus") == 1


def test_eine_position_wird_nur_einmal_zerlegt(
    session, tenant_id, call_id, monkeypatch
):
    """(10) dispatch zerlegt selbst; search_menu prueft danach nicht noch einmal."""
    import api.domain.menu.search as search_module

    calls = []
    original = search_module.position_parts

    def spy(*a, **kw):
        calls.append(a[2])
        return original(*a, **kw)

    monkeypatch.setattr(search_module, "position_parts", spy)
    import sys

    dispatch_module = sys.modules["api.agent.dispatch"]
    monkeypatch.setattr(dispatch_module, "position_parts", spy)
    run(session, tenant_id, call_id, "search_menu", {"query": "die 23 ohne Karotten"})
    assert calls.count("die 23 ohne Karotten") == 1


@pytest.mark.parametrize(
    "query",
    [
        "Ich habe eine Erdnussallergie, die 13 bitte",
        "Ich habe eine Erdnussallergie, Nummer 13",
    ],
)
def test_an_allergy_in_front_of_a_card_number_finds_the_dish(
    session, tenant_id, call_id, query
):
    """`position_parts` puts the allergy behind its dish; the search reads
    that part, not the sentence as said, which asked "Welche Nummer meinen
    Sie?" (G0 code review #1130, finding 6)."""
    result = run(session, tenant_id, call_id, "search_menu", {"query": query})

    assert result.ok, result.say
    assert [r["number"] for r in result.data["results"]] == ["13"]
    assert result.data["wish"]["kind"] == "allergy"
