"""sim/scripted_llm.py: der regelbasierte Modell-Ersatz bis T-2.4.

Geprueft wird, was `agent/loop.py` von einem Modell erwartet: genau ein `say` oder
ein `tool_call`, Angaben als `state_patch`, ein gemeldeter Fehlversuch, wenn nichts
erkannt wurde - und vor allem, dass er nie raet (CLAUDE.md §2 Regel 2) und ohne ein
Ja nicht bestaetigt (Regel 3).
"""

import json
import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from api.agent.guards import HINT_GUEST_NAME, HINT_GUEST_PHONE, HINT_PARTY_SIZE
from api.core.errors import SAY_ON_FAILURE
from sim.scripted_llm import (
    _PRICE_QUESTION,
    CLOSE_ANSWERS,
    GREETING,
    QUESTIONS,
    SAY_ASK_AGAIN,
    SAY_CLOSED_NOW,
    SAY_PHONE_AGAIN,
    ScriptedLLM,
    _address_answer,
    _address_said,
    _digits_said,
    _house_number,
    _labelled_address,
)
from sim.scripted_order import PickupScript

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 9, 15, 18, 0, tzinfo=BERLIN)  # Dienstag, Abendfenster
WUNSCH = "Guten Tag, ich haette gern einen Tisch fuer vier Personen morgen um 19 Uhr."
START: dict[str, Any] = {"stage": "start", "open": []}


@pytest.fixture
def llm():
    return ScriptedLLM(now=NOW, timezone="Europe/Berlin")


def tool_result(name: str, ok: bool = True, **rest) -> str:
    return json.dumps({"tool": name, "ok": ok, **rest})


def nach_status(llm: ScriptedLLM, state: dict) -> None:
    """Die beiden Zuege, die jedes Gespraech eroeffnen: Status fragen, Status hoeren."""
    llm.next_turn("", state, "Guten Tag")
    llm.next_turn("", state, tool_result("get_service_status", data={}))


def test_erster_zug_fragt_den_status_und_merkt_sich_die_angaben(llm):
    turn = llm.next_turn("", START, WUNSCH)

    assert turn.tool_call is not None
    assert turn.tool_call.name == "get_service_status"
    assert turn.state_patch == {
        "party_size": 4,
        "reserved_for": "2026-09-16T19:00:00+02:00",
    }


def test_status_ergebnis_begruesst_einmal_und_fragt_das_naechste_feld(llm):
    state = {
        **START,
        "slots": {"party_size": 4, "reserved_for": "2026-09-16T19:00:00+02:00"},
    }
    llm.next_turn("", state, WUNSCH)

    turn = llm.next_turn("", state, tool_result("get_service_status", data={}))

    assert turn.tool_call is None
    assert turn.say.startswith(GREETING)
    assert QUESTIONS["guest_name"] in turn.say


def test_vollstaendige_angaben_pruefen_den_slot(llm):
    state = {
        **START,
        "slots": {
            "party_size": 4,
            "reserved_for": "2026-09-16T19:00:00+02:00",
            "guest_name": "Mueller",
            "phone": "0721 5551234",
        },
    }
    nach_status(llm, state)

    turn = llm.next_turn("", state, "Passt das?")

    assert turn.tool_call.name == "check_slot"
    assert turn.tool_call.args == {
        "reserved_for": "2026-09-16T19:00:00+02:00",
        "party_size": 4,
    }


def test_ja_nach_dem_vorlesen_bestaetigt(llm):
    reservation_id = str(uuid.uuid4())
    state = {"stage": "readback_pending", "open": [], "reservation_id": reservation_id}

    turn = llm.next_turn("", state, "Ja, passt so.")

    assert turn.tool_call.name == "confirm"
    assert turn.tool_call.args == {
        "entity": "reservation",
        "entity_id": reservation_id,
    }


def test_ohne_klares_ja_wird_nichts_bestaetigt(llm):
    """CLAUDE.md §2 Regel 3: aus dem Entwurf fuehrt nur ein ausdrueckliches Ja heraus."""
    state = {
        "stage": "readback_pending",
        "open": [],
        "reservation_id": str(uuid.uuid4()),
    }

    for text in ("Nein, lieber spaeter.", "Hm, warten Sie kurz."):
        turn = llm.next_turn("", state, text)
        assert turn.tool_call is None
        assert turn.say == SAY_ASK_AGAIN


def test_nicht_verstandener_zug_meldet_einen_fehlversuch(llm):
    state = {**START, "slots": {}}
    nach_status(llm, state)

    turn = llm.next_turn("", state, "Oehm, ja, also.")

    assert turn.understanding_failure == "party_size"
    assert turn.say == QUESTIONS["party_size"]


def test_anliegen_ausserhalb_von_version_eins_wird_zum_rueckruf(llm):
    state = {**START, "slots": {"phone": "0721 5551234"}}
    nach_status(llm, state)

    turn = llm.next_turn("", state, "Haben Sie eine Speisekarte zum Vorlesen?")

    assert turn.tool_call.name == "create_callback"
    assert turn.tool_call.args["reason"] == "out_of_scope"


def test_fehlgeschlagenes_tool_ohne_satz_uebergibt_wirklich(llm):
    """Kein erfundener Satz und keine blosse Ankuendigung: ohne vorgeschriebene
    Formulierung bleibt nur die echte Uebergabe (CLAUDE.md §2 Regeln 2 und 5)."""
    turn = llm.next_turn(
        "", START, tool_result("create_reservation", ok=False, error_code="conflict")
    )

    assert turn.tool_call.name == "transfer_to_team"


@pytest.mark.parametrize(
    "failed",
    [
        # Nobody there: the tool answers, the team is not reachable (docs/04).
        tool_result("transfer_to_team", data={"available": False}),
        tool_result("transfer_to_team", ok=False, error_code="not_found"),
        # The core's own sentence of a fault promises the team too.
        tool_result(
            "transfer_to_team", ok=False, error_code="not_found", say=SAY_ON_FAILURE
        ),
    ],
)
def test_a_failed_transfer_is_never_answered_with_a_promise(llm, failed):
    """Codex PR #244 (P1): a handover sentence after a transfer that found
    nobody promised the team, and neither a transfer nor a callback followed.
    The stand-in hands the call to the core again, which carries it out with
    the callback (`loop._handoff`), as a real model's call is (#655)."""
    turn = llm.next_turn("", {**START, "slots": {"phone": "+4972215551234"}}, failed)

    assert turn.say is None
    assert turn.tool_call.name == "transfer_to_team"


def test_fehlgeschlagenes_tool_mit_satz_geht_an_den_kunden(llm):
    turn = llm.next_turn(
        "",
        START,
        tool_result("check_slot", data={"available": False}, say="Um sieben ist voll."),
    )

    assert turn.tool_call is None
    assert turn.say == "Um sieben ist voll."


@pytest.mark.parametrize(
    ("text", "erwartet"),
    [
        ("Morgen um halb acht fuer zwei Personen", "2026-09-16T19:30:00+02:00"),
        ("Morgen um 11:30 fuer zwei Personen", "2026-09-16T11:30:00+02:00"),
        ("Am 22.09. um 20 Uhr fuer zwei Personen", "2026-09-22T20:00:00+02:00"),
    ],
)
def test_zeitangaben(llm, text, erwartet):
    """ "halb acht" ist der Abend, "11:30" bleibt der Mittagstisch."""
    state = {**START, "slots": {}}
    nach_status(llm, state)

    turn = llm.next_turn("", state, text)

    assert turn.state_patch["reserved_for"] == erwartet


# --- Codex-Review PR #104 ------------------------------------------------


def test_anliegen_ausser_reichweite_ueberlebt_die_nummernfrage(llm):
    """P1: Ohne bekannte Nummer wird erst danach gefragt. Der naechste Zug enthaelt
    dann nur die Nummer und traefe kein Stichwort mehr - ohne gemerktes Anliegen
    liefe der Kunde in die Reservierungsfragen statt in den Rueckruf."""
    state = {**START, "slots": {}}
    nach_status(llm, state)

    frage = llm.next_turn("", state, "Haben Sie eine Speisekarte?")
    assert frage.say == QUESTIONS["phone"]

    state["slots"]["phone"] = "0721 5551234"
    turn = llm.next_turn("", state, "0721 5551234")

    assert turn.tool_call is not None
    assert turn.tool_call.name == "create_callback"
    assert turn.tool_call.args["reason"] == "out_of_scope"
    assert "Speisekarte" in turn.tool_call.args["summary"]


def test_ausser_reichweite_im_ersten_zug_fragt_nicht_nach_der_personenzahl(llm):
    """P1: Die Statusabfrage im ersten Zug darf den Sonderfall nicht verschlucken."""
    state = {**START, "slots": {"phone": "0721 5551234"}}

    turn = llm.next_turn("", state, "Haben Sie eine Speisekarte?")

    assert turn.tool_call is not None
    assert turn.tool_call.name == "create_callback"


def test_neue_uhrzeit_behaelt_den_schon_genannten_tag(llm):
    """P1: Auf eine Alternative antwortet der Kunde nur mit der Uhrzeit. Ohne den
    gemerkten Tag buchte der Simulator denselben Abend auf heute um."""
    state = {
        **START,
        "slots": {"party_size": 4, "reserved_for": "2026-09-16T19:00:00+02:00"},
    }
    nach_status(llm, state)

    turn = llm.next_turn("", state, "Dann 19:30 Uhr.")

    assert turn.state_patch["reserved_for"] == "2026-09-16T19:30:00+02:00"


@pytest.mark.parametrize(
    "text", ["Im Januar muss ich erst nachsehen.", "Ich muss Jana fragen."]
)
def test_ja_in_einem_anderen_wort_ist_kein_ja(llm, text):
    """P1: CLAUDE.md §2 Regel 3 verlangt ein ausdrueckliches Ja. Teilstueck-Treffer
    ("Januar", "Jana") haetten den Entwurf ohne Zustimmung gebucht."""
    state = {
        "stage": "readback_pending",
        "open": [],
        "reservation_id": str(uuid.uuid4()),
    }

    turn = llm.next_turn("", state, text)

    assert turn.tool_call is None
    assert turn.say == SAY_ASK_AGAIN


def test_unmoegliches_datum_beendet_nicht_das_gespraech(llm):
    """P2: "am 31.02." ist ein zu erwartender Erkennungsfehler, kein Programmfehler."""
    state = {**START, "slots": {}}
    nach_status(llm, state)

    turn = llm.next_turn("", state, "Am 31.02. um 19 Uhr fuer zwei Personen.")

    assert "reserved_for" not in (turn.state_patch or {})
    assert turn.state_patch["party_size"] == 2


def test_korrektur_beim_vorlesen_baut_einen_neuen_entwurf(llm):
    """P1: Nennt der Gast beim Vorlesen eine andere Zahl, darf ein spaeteres Ja nicht
    den alten Entwurf buchen (CLAUDE.md §2 Regel 3). Also erst ein neuer Entwurf."""
    state = {
        "stage": "readback_pending",
        "open": [],
        "reservation_id": str(uuid.uuid4()),
        "slots": {
            "party_size": 4,
            "reserved_for": "2026-09-16T19:00:00+02:00",
            "guest_name": "Mueller",
            "phone": "0721 5551234",
        },
    }

    turn = llm.next_turn("", state, "Nein, wir sind fuenf Personen.")

    assert turn.tool_call is not None
    assert turn.tool_call.name == "check_slot"
    assert turn.tool_call.args["party_size"] == 5
    assert turn.state_patch == {"party_size": 5}


def test_no_second_greeting_when_the_phone_already_greeted(llm):
    """On the phone the code says the AI disclosure before the first turn
    (telephony/handler.py); the scripted model must not repeat it."""
    state = {**START, "greeted": True, "slots": {"party_size": 4}}
    llm.next_turn("", state, "Einen Tisch fuer vier bitte.")

    turn = llm.next_turn("", state, tool_result("get_service_status", data={}))

    assert turn.say is not None
    assert GREETING not in turn.say
    assert QUESTIONS["reserved_for"] in turn.say


def test_detail_the_core_did_not_take_is_asked_for_again(llm):
    """The core drops a phone number without its area code
    (agent/guest_details.py), so the state of the next hop lacks what this
    script read from the sentence. It asks again; before, building the draft
    from the state ended the turn with a KeyError."""
    taken = {
        "party_size": 2,
        "reserved_for": "2026-09-16T19:00:00+02:00",
        "guest_name": "Mueller",
    }

    turn = llm.next_turn(
        "",
        {**START, "slots": taken},
        tool_result("check_slot", data={"available": True}),
    )

    assert turn.tool_call is None
    assert turn.say == QUESTIONS["phone"]
    assert turn.understanding_failure == "phone"


# With a caller ID the state always holds a number; without one it holds none.
WITH_CALLER_ID = {"guest_name": "Mueller", "phone": "+497215551234"}


@pytest.mark.parametrize("taken", [WITH_CALLER_ID, {}])
@pytest.mark.parametrize(
    ("tool", "hint", "question", "field"),
    [
        ("draft_order", HINT_GUEST_PHONE, SAY_PHONE_AGAIN, "phone"),
        ("create_callback", HINT_GUEST_PHONE, SAY_PHONE_AGAIN, "phone"),
        ("create_reservation", HINT_GUEST_PHONE, SAY_PHONE_AGAIN, "phone"),
        ("create_reservation", HINT_GUEST_NAME, QUESTIONS["guest_name"], "guest_name"),
        # #1183: the size the guest never said is asked for, not handed over.
        ("check_slot", HINT_PARTY_SIZE, QUESTIONS["party_size"], "party_size"),
        ("create_reservation", HINT_PARTY_SIZE, QUESTIONS["party_size"], "party_size"),
    ],
)
def test_call_the_core_refused_for_a_guest_detail_asks_for_it_again(
    llm, taken, tool, hint, question, field
):
    """Codex PR #244, P1, and the review after it: handed over instead, the
    call ended outside the opening hours with "Ich gebe an das Team weiter"
    and neither a transfer nor a callback, also when the state held the caller
    ID and so lacked nothing."""
    refused = tool_result(tool, ok=False, error_code="invalid_input", hint=hint)

    turn = llm.next_turn("", {**START, "slots": taken}, refused)

    assert turn.tool_call is None
    assert turn.say == question
    assert turn.understanding_failure == field


def test_refusal_for_another_reason_still_goes_to_the_team(llm):
    refused = tool_result("draft_order", ok=False, error_code="conflict", hint="x")

    turn = llm.next_turn("", {**START, "slots": WITH_CALLER_ID}, refused)

    assert turn.tool_call.name == "transfer_to_team"


# --- An address as the eval cases say it (T-6.8) ---------------------------------


@pytest.mark.parametrize(
    ("said", "digits"),
    [
        ("12345", "12345"),
        ("Eins zwei drei vier fuenf.", "12345"),
        ("zwölf drei fünfundvierzig", "12345"),
        ("null sieben", "07"),
        ("Musterdorf", None),
        ("eins zwei, Moment", None),
        ("", None),
    ],
)
def test_digits_said(said, digits):
    assert _digits_said(said) == digits


@pytest.mark.parametrize(
    ("said", "number"),
    [
        (" 7b", "7b"),
        (" 7 b, 12345", "7b"),
        (" sieben b", "7b"),
        (" neunzehn, Postleitzahl", "19"),
        (" 12 in Musterdorf", "12"),
        (" und dann", None),
        (", bitte", None),
        ("", None),
    ],
)
def test_house_number(said, number):
    assert _house_number(said) == number


def test_the_number_behind_the_no_counts():
    said = _address_said("12345 Musterdorf, Gartenweg 14, nein, 41.")
    assert said["house_number"] == "41"
    assert _address_said("Gartenweg 14, nein, danke.")["house_number"] == "14"


def test_a_code_of_the_wrong_length_reaches_the_tool():
    """Only `check_delivery` says that a code was not understood (docs/04)."""
    assert _address_said("1234 Musterdorf")["postal_code"] == "1234"
    assert "postal_code" not in _address_said("Meine Nummer ist 0721 5551234.")


def test_labelled_details_read_in_words():
    said = _labelled_address("Postleitzahl eins zwei drei vier fuenf, Musterdorf.", {})
    assert said == {"postal_code": "12345", "city": "Musterdorf"}
    assert _labelled_address("Nein, die Hausnummer ist 41.", {}) == {
        "house_number": "41"
    }
    assert _labelled_address("Ahornweg neunzehn.", {}) == {"house_number": "19"}
    assert _labelled_address("Postleitzahl weiss ich nicht.", {}) == {}


@pytest.mark.parametrize(
    ("said", "street"),
    [
        ("W, E, S, E, R, W, E, G, Hausnummer 9.", "Weserweg"),
        ("W-E-S-E-R-W-E-G", "Weserweg"),
        ("M U E H L E N Strasse 21.", "Muehlenstrasse"),
        ("Lindenstrasse.", "Lindenstrasse"),
    ],
)
def test_a_street_in_the_answer_for_the_address(said, street):
    assert _address_answer(said, {})["street"] == street


def test_a_bare_number_is_what_the_address_lacks():
    assert _address_answer("12", {"street": "Lindenstrasse"}) == {"house_number": "12"}
    full = {"street": "Lindenstrasse", "house_number": "12"}
    assert _address_answer("12345", full) == {"postal_code": "12345"}
    # A number to call back on is none of the address.
    assert _address_answer("07215551234", {}) == {}
    assert _address_answer("Das weiss ich nicht.", {}) == {}


def test_the_answer_is_read_only_until_the_address_stands():
    """A name like "Hartweg" is no street once the zone took the address, and a
    stored address needs no answer."""
    slots = {
        "postal_code": "12345",
        "city": "Musterdorf",
        "street": "Lindenstrasse",
        "house_number": "12",
    }
    script = PickupScript()
    script.delivery, script.phase = True, "more"
    assert not script.takes_address(slots)
    script.phase = "customer"
    assert script.takes_address(slots)
    script.on_zone(slots)
    assert not script.takes_address(slots)


def test_a_stored_address_goes_with_a_refused_draft():
    script = PickupScript()
    script.delivery, script.phase = True, "customer"
    script.on_lookup({"address_id": "a"}, "An dieselbe Adresse?", {})
    script.on_customer("Ja", {}, {})
    script.phase = "customer"
    assert not script.takes_address({})

    script.on_order_refused("draft_order", "invalid_input")

    assert script.takes_address({})


def test_out_of_zone_leaves_the_delivery_and_the_dishes():
    script = PickupScript()
    script.delivery, script.phase = True, "dishes"
    script.on_order_refused("check_delivery", "out_of_zone")
    assert (script.delivery, script.phase) == (False, "more")

    script.delivery, script.phase = True, "customer"
    script.on_order_refused("draft_order", "out_of_zone")
    assert (script.delivery, script.phase) == (False, "customer")


def test_below_the_minimum_asks_for_more_dishes():
    script = PickupScript()
    script.delivery, script.phase = True, "customer"
    script.on_order_refused("draft_order", "below_minimum")
    assert (script.delivery, script.phase) == (True, "more")


@pytest.mark.parametrize(
    ("hint", "kept"),
    # The domain's conflict or out_of_zone (#1186) drops the read-back; the core's own refusal (no yes
    # heard) keeps the draft that still waits for one (#1185).
    [(None, None), ("no yes from the guest", "order-1")],
)
@pytest.mark.parametrize("code", ["conflict", "out_of_zone"])
def test_a_refused_confirm_drops_the_read_back_only_for_good(code, hint, kept):
    script = PickupScript()
    script.readback_for = "order-1"
    script.on_order_refused("confirm", code, hint)
    assert script.readback_for == kept


@pytest.mark.parametrize(
    ("said", "number"),
    [
        ("Was kostet die 13?", "13"),
        ("Wie teuer ist die Nummer S12?", "S12"),
        ("Was kostet Nummer 35a?", "35a"),
        # Deep review of #928: no number of another sentence or a street.
        ("Was kostet die Lieferung? Ich nehme die 12.", None),
        ("Was kostet die Lieferung in die Hauptstraße 13?", None),
    ],
)
def test_the_stand_in_reads_a_price_question_for_one_card_number(said, number):
    found = _PRICE_QUESTION.search(said)
    assert (found.group(1) if found else None) == number


def test_a_price_question_with_two_dishes_found_asks_which(llm):
    """Deep review of #888 round 3 item 17: "7" finds "7" and "07" (rule 2):
    the stand-in asks the search's question instead of the first hit's price."""
    asked = llm.next_turn("", START, "Was kostet die 7?")
    assert asked.tool_call.name == "search_menu"
    question = "Meinen Sie Nummer 07, Suppe oder Nummer 7, Ente?"
    hits = [
        {"number": "07", "name": "Suppe", "price_cents": 450},
        {"number": "7", "name": "Ente", "price_cents": 1290},
    ]
    found = tool_result(
        "search_menu",
        data={"match_type": "ambiguous", "results": hits},
        say=question,
    )

    turn = llm.next_turn("", START, found)

    assert turn.say == question


@pytest.mark.parametrize(
    ("data", "say", "heard"),
    [
        # Closed: the status sentence says all.
        ({"is_open": False}, "Wir haben gerade geschlossen.", "geschlossen."),
        # Open for dining in only: a status about delivery gets the pickup line.
        (
            {"is_open": True},
            "Lieferung ist gerade pausiert.",
            "pausiert. Abholung ist gerade leider nicht möglich.",
        ),
        ({"is_open": True}, None, "Abholung ist gerade leider nicht möglich."),
    ],
)
def test_a_closed_pickup_names_the_pickup(llm, data, say, heard):
    """docs/24, T-5.2: with neither pickup nor delivery open the stand-in says
    so at once, and later sentences get the same answer, never a dish search."""
    llm.next_turn("", START, "Ich moechte etwas zum Abholen bestellen.")
    status = {**data, "pickup_enabled": False, "delivery_enabled": False}
    turn = llm.next_turn(
        "", START, tool_result("get_service_status", data=status, say=say)
    )
    assert turn.tool_call is None
    assert turn.say.endswith(heard)
    again = llm.next_turn("", START, "Die 23.")
    assert again.tool_call is None
    assert again.say.endswith(heard)


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        (
            "Bis wann haben Sie heute offen?",
            "Wir haben heute bis 23 Uhr geöffnet.",
        ),
        (
            "Bis wann kann ich abholen?",
            "Abholen können Sie heute bis 21:30 Uhr.",
        ),
        (
            "Bis wann liefern Sie noch?",
            "Liefern können wir heute bis 21:05 Uhr.",
        ),
    ],
)
def test_a_close_question_is_answered_from_its_service(llm, question, answer):
    """#1271: the close of the service asked for, never another's."""
    closes = {
        "dinein": "2026-09-15T23:00+02:00",
        "pickup": "2026-09-15T21:30+02:00",
        "delivery": "2026-09-15T21:05+02:00",
    }
    state = dict(START)
    turn = llm.next_turn("", state, question)
    assert turn.tool_call is not None and turn.tool_call.name == "get_service_status"
    turn = llm.next_turn(
        "", state, tool_result("get_service_status", data={"closes": closes})
    )
    assert turn.say is not None and turn.say.endswith(answer)


def test_a_close_question_for_a_closed_service_promises_no_time(llm):
    llm.next_turn("", dict(START), "Bis wann kann ich abholen?")
    turn = llm.next_turn(
        "",
        dict(START),
        tool_result("get_service_status", data={"closes": {"pickup": None}}),
    )
    assert turn.say is not None and turn.say.endswith(SAY_CLOSED_NOW)
    assert "Uhr" not in turn.say


def _close_turn(llm, question, closes, say=None, state=None):
    state = state if state is not None else dict(START)
    first = llm.next_turn("", state, question)
    assert first.tool_call is not None and first.tool_call.name == "get_service_status"
    result = tool_result("get_service_status", data={"closes": closes}, say=say)
    return first, llm.next_turn("", state, result)


def test_an_order_question_names_the_order_services_not_the_tables(llm):
    """Review of #1271: "bis wann bestellen" is the end of ordering (#1255),
    not dine-in's 23:00."""
    _, turn = _close_turn(
        llm,
        "Bis wann kann ich heute noch bestellen?",
        {
            "dinein": "2026-09-15T23:00+02:00",
            "pickup": "2026-09-15T21:30+02:00",
            "delivery": "2026-09-15T22:00+02:00",
        },
    )
    assert "21:30 Uhr" in turn.say and "22 Uhr" in turn.say
    assert "23 Uhr" not in turn.say


def test_open_question_with_the_tables_closed_names_pickup_and_delivery(llm):
    """Dine-in over, pickup and delivery still on: the restaurant is open."""
    _, turn = _close_turn(
        llm,
        "Bis wann haben Sie heute offen?",
        {"dinein": None, "pickup": "2026-09-15T22:00+02:00", "delivery": None},
    )
    assert turn.say.endswith("Abholen können Sie heute bis 22 Uhr.")


def test_a_close_question_between_two_windows_reads_the_status_sentence(llm):
    """15:00, lunch over, dinner from 17:00: the core's sentence names the
    next opening, the stand-in must not end the day."""
    reopens = "Wir haben gerade geschlossen. Wir öffnen wieder heute um 17 Uhr."
    _, turn = _close_turn(
        llm,
        "Bis wann haben Sie heute offen?",
        {"dinein": None, "pickup": None, "delivery": None},
        say=reopens,
    )
    assert turn.say.endswith(reopens)


def test_a_close_question_keeps_the_details_said_with_it(llm):
    """The table details in the same sentence reach the state."""
    first, answer = _close_turn(
        llm,
        "Einen Tisch fuer vier Personen morgen um 19 Uhr. Bis wann haben Sie offen?",
        {"dinein": "2026-09-15T23:00+02:00", "pickup": None, "delivery": None},
    )
    assert (first.state_patch or {}).get("party_size") == 4
    assert answer.say is not None and answer.say.endswith(
        "Wir haben heute bis 23 Uhr geöffnet."
    )


@pytest.mark.parametrize(
    "sentence",
    [
        "Ich moechte die 23 zum Abholen, bis wann ist das fertig?",
        "Bis wann wird das geliefert?",
        "Bis wann kann es fertig sein?",
        "Bis wann kann ich noch reservieren?",
    ],
)
def test_bis_wann_about_an_order_is_no_close_question(llm, sentence):
    turn = llm.next_turn("", dict(START), sentence)
    assert llm._close_for is None
    turn = llm.next_turn(
        "", dict(START), tool_result("get_service_status", data={"closes": {}})
    )
    said = turn.say or ""
    assert SAY_CLOSED_NOW not in said
    assert not any(a.split("{}")[0] in said for a in CLOSE_ANSWERS.values())


def _status_answer(llm, question, data):
    state = dict(START)
    llm.next_turn("", state, question)
    return llm.next_turn("", state, tool_result("get_service_status", data=data)).say


EVENING = ["2026-09-15T17:00+02:00", "2026-09-15T22:00+02:00"]


def test_a_close_question_at_lunch_names_the_evening_window(llm):
    """#1278: "bis 14 Uhr" alone hid the evening; `reopens` of the asked
    service is named with it, another service's is not."""
    said = _status_answer(
        llm,
        "Bis wann haben Sie heute offen?",
        {
            "is_open": True,
            "closes": {"dinein": "2026-09-15T14:00+02:00"},
            "reopens": {
                "dinein": [EVENING],
                "pickup": [["2026-09-15T17:30+02:00", "2026-09-15T21:30+02:00"]],
            },
        },
    )
    assert "bis 14 Uhr" in said and "von 17 Uhr bis 22 Uhr" in said
    assert "21:30" not in said


def test_before_the_first_window_every_later_window_is_named(llm):
    """Review of #1278: at 10:00 lunch alone hid the evening."""
    lunch = ["2026-09-15T11:30+02:00", "2026-09-15T14:00+02:00"]
    said = _status_answer(
        llm,
        "Bis wann haben Sie heute offen?",
        {"is_open": False, "closes": {}, "reopens": {"dinein": [lunch, EVENING]}},
    )
    assert "von 11:30 Uhr bis 14 Uhr und von 17 Uhr bis 22 Uhr" in said


def test_a_service_on_its_break_names_its_later_window(llm):
    """Review of #1278: pickup paused between its windows while the tables
    are open is not "heute nicht mehr"."""
    said = _status_answer(
        llm,
        "Bis wann kann ich heute abholen?",
        {
            "is_open": True,
            "closes": {"dinein": "2026-09-15T22:00+02:00"},
            "reopens": {"pickup": [EVENING]},
        },
    )
    assert SAY_CLOSED_NOW not in said and "wieder von 17 Uhr bis 22 Uhr" in said


def test_tables_on_their_break_name_their_window_not_the_pickup_close(llm):
    """Review of #1278: with no dine-in close now, the open question fell
    back to pickup and never named the tables' evening."""
    said = _status_answer(
        llm,
        "Bis wann haben Sie heute offen?",
        {
            "is_open": True,
            "closes": {"pickup": "2026-09-15T21:30+02:00"},
            "reopens": {"dinein": [EVENING]},
        },
    )
    assert "von 17 Uhr bis 22 Uhr geöffnet" in said and "21:30" not in said


def test_a_read_back_waits_for_its_yes_before_a_close_question(llm):
    state = {**START, "stage": "readback_pending"}
    turn = llm.next_turn("", state, "Ja, passt. Bis wann haben Sie eigentlich offen?")
    assert llm._close_for is None
    assert turn.tool_call is None or turn.tool_call.name != "get_service_status"


def test_a_close_question_for_a_service_that_is_over_says_so(llm):
    """Pickup over, tables open, reservations off: the side sentence alone
    would answer nothing."""
    no_tables = "Reservierungen nehmen wir gerade nicht an."
    state = dict(START)
    llm.next_turn("", state, "Bis wann kann ich abholen?")
    result = tool_result(
        "get_service_status",
        data={"is_open": True, "closes": {"dinein": "2026-09-15T23:00+02:00"}},
        say=no_tables,
    )
    turn = llm.next_turn("", state, result)
    assert SAY_CLOSED_NOW in turn.say and "23 Uhr" not in turn.say
