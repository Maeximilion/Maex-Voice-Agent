"""Regelbasierter Ersatz für das Modell, bis T-2.4 ein echtes anbindet.

`api/agent/llm.py` hält die Schnittstelle (`LLMClient`) und ein Testdouble für die
Loop-Unit-Tests bereit; das hier ist der skriptfähige Fake für `sim/`, den sein
Docstring ankündigt. Er versteht die Abläufe aus `prompts/system_v3.md`: Status
abfragen, dann entweder Reservierungsangaben einsammeln, `check_slot`,
`create_reservation`, vorlesen, auf ein Ja hin `confirm` - oder eine Abholung
oder Lieferung (`sim/scripted_order.py`).

Er ist ausdrücklich **kein** Sprachmodell: er rät nichts, er erkennt Muster. Wo er
nichts erkennt, meldet er einen Fehlversuch (`understanding_failure`) und überlässt
die Leiter `agent/ladder.py`. Fachdaten (Öffnung, Kapazität, Vorlesesatz) kommen
auch hier ausschließlich aus den Tool-Ergebnissen, nie aus diesem Modul
(CLAUDE.md §2 Regel 1).
"""

import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from api.agent.escalation import speaks_of_allergies
from api.agent.guards import (
    HINT_ALLERGY_CALL,
    HINT_ALLERGY_DISH,
    HINT_ALLERGY_TURN,
    HINT_GUEST_NAME,
    HINT_GUEST_PHONE,
    HINT_LATE_READBACK,
    HINT_PARTY_SIZE,
    HINT_UNLICENSED_ALLERGEN,
    HINT_UNNOTED_ALLERGY,
    HINT_UNNOTED_LATER,
    SAY_ALLERGENS_OFFER,
    SAY_ALLERGY_NOTED,
    SAY_ASK_ALLERGY,
)
from api.agent.llm import LLMTurn, ToolCall
from api.agent.loop import SAY_ALLERGENS_BEYOND
from api.config import settings
from api.domain.menu.normalize import normalize_query
from api.domain.menu.numberwords import parse_cardinal
from api.domain.menu.pos_convert import names_an_allergen
from api.domain.menu.wishes import (
    denies_allergy,
    mentions_allergy,
    names_coeliac,
    only_denies,
    speaks_of_health,
)
from api.domain.ordering.validation import SAY_PICKUP_CLOSED
from sim.scripted_order import (
    ADDRESS_FIELDS,
    CLEAR_MATCHES,
    SAY_NAME,
    MenuNumbers,
    PickupScript,
)

# Reihenfolge, in der gefragt wird. Entspricht den Pflichtfeldern von
# CreateReservationRequest (api/schemas/reservations.py).
SLOT_ORDER = ("party_size", "reserved_for", "guest_name", "phone")

QUESTIONS = {
    "party_size": "Für wie viele Personen darf ich reservieren?",
    "reserved_for": "An welchem Tag und um wie viel Uhr möchten Sie kommen?",
    "guest_name": "Auf welchen Namen darf ich den Tisch notieren?",
    "phone": "Unter welcher Telefonnummer sind Sie erreichbar?",
}

GREETING = (
    "Guten Tag, hier ist der KI-Assistent des Restaurants. "
    "Ich kann einen Tisch für Sie reservieren oder eine Bestellung zum Abholen oder Liefern aufnehmen."
)
SAY_ASK_AGAIN = "Was soll ich ändern?"
# A named person is never put through (prompts/system_v3.md), "Die ist"
# for a woman.
SAY_PERSON_AWAY = (
    "{} ist gerade leider nicht erreichbar. "
    "Kann ich etwas ausrichten oder Ihnen weiterhelfen?"
)
# The prompt's question when the core refused `decline_call`.
SAY_WHAT_ABOUT = "Worum geht es Ihnen genau?"
SUMMARY_PERSON = "Gast wollte eine bestimmte Person sprechen, bittet um Rückruf."
SAY_HANDOVER = "Ich gebe an das Team weiter."
# After a number the core did not take. Why it did not is not known here, the
# most likely reason is named.
SAY_PHONE_AGAIN = (
    "Die Rufnummer brauche ich bitte mit Vorwahl. "
    "Unter welcher Nummer sind Sie erreichbar?"
)

# Anliegen, die dieses Skript nicht selbst kann: Allergene und das Vorlesen der
# Karte (dafuer ist ein echtes Modell noetig).
OUT_OF_SCOPE = ("speisekarte", "allergi", "karte")
# Waehrend einer Bestellung faellt "Karte" natuerlich ("die 23 von der Karte").
# Die Frage nach Allergenen geht ans Team; die eigene Allergie ("ich habe eine
# Erdnussallergie") ist ein Hinweis zur Position (E14, Codex PR #139).
OUT_OF_SCOPE_IN_ORDER = ("allergen", "allergiefrei")
# In the sentence that announces the pickup the guest's own allergy may be a
# note on the dish named with it (Codex PR #139); everything else in that
# sentence is judged like the call before the order and like the order itself.
ALLERGY_STEM = "allergi"
# The parts of an opening sentence, with what joins them kept.
_PARTS = re.compile(r"(,|\bund\b)", re.IGNORECASE)
# A question for safety or contact about allergens, which the prompt answers
# with one fixed sentence (`prompts/system_v3.md`); the core hands the call to
# the team on it (`guards.allergen_claim`, L17). Patterns, as everywhere here.
_SAFETY = re.compile(
    r"\b(?:wirklich|ganz|absolut) sicher|hundertprozentig|garantier"
    r"|\bin kontakt|\bkontakt mit|\bist das sicher",
    re.IGNORECASE,
)
# A question about one ingredient ("Ist da Erdnuss drin?"): with kitchen notes
# only the prompt puts it on the dish's note (`prompts/allergy_notes_v3.md`).
_ASKED_INGREDIENT = re.compile(r"\b(?:ist|sind)\b.*?\b(\w+) drin\b", re.IGNORECASE)
PICKUP = ("abhol", "mitnehmen")
DELIVERY = ("liefer",)
# "bestellen" allein ist keine Abholung: "einen Tisch bestellen" ist eine
# Reservierung (Codex PR #130, P1). Nur ohne Wort aus der Reservierung.
ORDER_WORD = ("bestell",)
RESERVATION_WORDS = ("tisch", "reserv", "platz", "personen")
SUMMARY_OUT_OF_SCOPE = "Anliegen außerhalb dessen, was die KI selbst kann."

YES = (
    "ja",
    "genau",
    "passt",
    "richtig",
    "stimmt",
    "gerne",
    "jawohl",
    "okay",
    "ok",
    "jup",
    "jupp",
    "jep",
    "jap",
    "japp",
)
NO = ("nein", "nicht", "falsch", "doch nicht", "anders")
ACKNOWLEDGED = ("gut", "klar", "in ordnung")

WEEKDAYS = {
    "montag": 0,
    "dienstag": 1,
    "mittwoch": 2,
    "donnerstag": 3,
    "freitag": 4,
    "samstag": 5,
    "sonntag": 6,
}

_PARTY_NOUN = re.compile(
    r"\b(?:personen|person|leute|gäste|gast|mann)\b", re.IGNORECASE
)
_PARTY_TABLE = re.compile(r"tisch\s+für\s+([\wäöüß]+)", re.IGNORECASE)
# Gross- und Kleinschreibung nur fuer die Einleitung ignorieren: der Name selbst
# muss gross anfangen, sonst wuerde "auf morgen" den Namen "morgen" ergeben.
_NAME = re.compile(
    r"(?i:auf den namen|mein name ist|name ist|ich heiße|ich heisse|auf)\s+"
    r"([A-ZÄÖÜ][^\s,.;!?]{1,40})"
)
# Mindestens sieben Ziffern, damit Uhrzeit ("19:30") und Datum ("22.09.") nicht als
# Rufnummer durchgehen. Der Punkt fehlt deshalb bewusst in der Zeichenklasse.
# Nur die eindeutigen Einleitungen eines Namens. Das nackte "auf" von _NAME ist in
# einem Gerichtnamen eine Praeposition ("Ente auf Reis") (Codex PR #133, P2).
_NAME_CLAUSE = re.compile(
    r"(?i:auf den namen|mein name ist|name ist|ich heiße|ich heisse)\s+"
    r"[A-ZÄÖÜ][^\s,.;!?]{1,40}"
)
_PHONE = re.compile(r"(\+?\d[\d\s/()-]{5,})")
# An address in the usual street words, as far as the eval cases say one. A
# street without such a word is for a real model. A code of the wrong length
# passes: only `check_delivery` tells a code not understood (docs/04).
_POSTAL = re.compile(r"\b(\d{4,6})\s+([A-ZÄÖÜ][\wäöüß-]+)")
_STREET_WORD = r"(?:stra(?:ss|ß)e|str\.|weg|platz|gasse|allee|ring|damm)"
_STREET_NAME = rf"[A-ZÄÖÜ][\wäöüß-]*{_STREET_WORD}|Am [A-ZÄÖÜ][\wäöüß-]+"
_STREET = re.compile(rf"\b({_STREET_NAME})\s+(\d+\s?[a-z]?)\b")
_STREET_ALONE = re.compile(rf"\b({_STREET_NAME})")
# "W, E, S, E, R, W, E, G" or "L I N D E N Strasse": what `_spelled` of
# `agent/guest_details.py` takes for a name, here for the street.
_SPELLED = re.compile(
    r"(\b[A-ZÄÖÜ]\b(?:[\s,.-]+\b[A-ZÄÖÜ]\b){2,})"
    rf"(?:[\s,.-]*((?i:{_STREET_WORD}))\b)?"
)
_LABELLED_POSTAL = re.compile(
    r"(?i:postleitzahl)\s+(?:ist\s+)?([^,.]+)(?:,\s*([A-ZÄÖÜ][\wäöüß-]+))?"
)
_LABELLED_HOUSE = re.compile(r"(?i:hausnummer)(?:\s+ist)?")
_HOUSE = re.compile(r"[\s,]*(\d+|[^\W\d_]+)(?:\s?([a-zA-Z])\b)?")
# "Gartenweg 14, nein, 41": the number behind the no counts.
_HOUSE_AGAIN = re.compile(r"\bnein\W+(\d+\s?[a-z]?)\b")
_CITY = re.compile(r"\b(?:in|nach)\s+([A-ZÄÖÜ][\wäöüß-]+)")
# An objection to recognition goes to the team, by the prompt's rule.
_OBJECTION = re.compile(r"widersprech|widerspruch|wiedererkannt", re.IGNORECASE)
# A sales caller and a named person, as the prompt tells a model to hear them
# (Maxi, 14.12.2026). The stand-in's own words, no rule of the core.
_SALES = re.compile(
    r"wir bieten ihnen|ihnen \w+ anbieten|angebot für ihr restaurant", re.IGNORECASE
)
# Only the person right before a word of reaching them, or "ist der Chef
# da": a name for a table says "Frau Müller" too.
_NAMED_PERSON = re.compile(
    r"\b(?:[Hh]errn?|(?P<woman>[Ff]rau)) [A-ZÄÖÜ]\w+ (?:sprechen|erreichen)\b"
    r"|\b[Ii]st (?:der|die) (?:[Cc]hef|(?P<boss>[Cc]hefin)) (?:da|im [Hh]aus)\b"
)
_MESSAGE = re.compile(r"ausrichten|zur(?:ü|ue)ckrufen", re.IGNORECASE)
# "Bis wann haben Sie offen?", "Bis wann kann ich bestellen?": answered from
# the close of the service asked for, as `prompts/tools_v3.md` tells a model
# (#1271). "Bis wann ist das fertig?" asks a wait, no close.
_CLOSE_QUESTION = re.compile(
    r"\bbis\s+wann\b[^.?!]*\b(?:offen|ge(?:ö|oe)ffnet|kann|k(?:ö|oe)nnen|liefern|abholen|bestellen)\b",
    re.IGNORECASE,
)
ORDER_SERVICES = ("pickup", "delivery")
SAY_CLOSED_NOW = "Das geht heute leider nicht mehr."
CLOSE_ANSWERS = {
    "dinein": "Wir haben heute bis {} geöffnet.",
    "pickup": "Abholen können Sie heute bis {}.",
    "delivery": "Liefern können wir heute bis {}.",
}
# A price question for one card number ("Was kostet die 13?", #928): the
# number right after the question, so a street number or the next sentence is
# none ("Was kostet die Lieferung? Ich nehme die 12").
_PRICE_QUESTION = re.compile(
    r"\b(?:was\s+kostet|wie\s+teuer\s+ist)\s+(?:die\s+|der\s+|das\s+)?"
    r"(?:nummer\s+)?([a-z]{0,2}\d{1,3}[a-z]?)\b",
    re.IGNORECASE,
)
# Above this many digits a bare number is a phone number, no part of an address.
_MAX_ADDRESS_DIGITS = 6
_DELIVERY_WORDS = re.compile(
    r"\b(?:liefern lassen|liefern|geliefert haben|geliefert|lieferung|nach)\b",
    re.IGNORECASE,
)
_TIME_COLON = re.compile(r"\b(\d{1,2}):(\d{2})\b")
_TIME_DOT = re.compile(r"\b(\d{1,2})\.(\d{2})\s*uhr\b", re.IGNORECASE)
_TIME_HOUR = re.compile(r"\b(\d{1,2})\s*uhr(?:\s+(\d{1,2}))?\b", re.IGNORECASE)
_TIME_HALF = re.compile(r"\bhalb\s+([\wäöüß]+)", re.IGNORECASE)
_DATE = re.compile(r"\b(\d{1,2})\.\s*(\d{1,2})\.(\d{4})?")


class ScriptedLLM:
    """Ein Objekt je Anruf: `sim/` baut es zusammen mit dem Gesprächszustand auf.

    `now` und `timezone` kommen von außen, damit ein Replay denselben Satz zweimal
    gleich versteht ("morgen um 19 Uhr" ist sonst vom Kalender des Rechners abhängig).
    `menu` reads the card numbers of the active menu for the pickup script
    (`MenuNumbers`); the caller has the database, this module does not.
    """

    def __init__(
        self,
        *,
        now: datetime,
        timezone: str,
        menu: Callable[[], MenuNumbers] | None = None,
    ):
        self._now = now
        self._menu = menu
        self._zone = ZoneInfo(timezone)
        self._status_checked = False
        self._greeted = False
        # Das zuletzt gehoerte Anliegen ausserhalb von Version 1, bis der Rueckruf
        # steht (Codex-Review PR #104, P1).
        self._out_of_scope_request: str | None = None
        # Abholung, sobald der Gast sie nennt; die letzte Suchanfrage, weil das
        # Tool-Ergebnis sie nicht mitliefert.
        self._pickup: PickupScript | None = None
        self._last_query = ""
        # "Ich moechte die 23 zum Abholen": der erste Satz nennt schon ein Gericht.
        # Er wird nach der Statusabfrage gesucht, die Begruessung davor gesprochen
        # (Codex PR #130, P2).
        self._opening_query: str | None = None
        self._opening_prefix: str | None = None
        # The sentence that announced the pickup together with the guest's own
        # allergy, until the search shows whether the allergy reached a dish.
        self._opening_allergy: str | None = None
        # The call spoke of allergies: a question for safety gets the fixed
        # sentence of the prompt.
        self._allergy_talk = False
        # The card number of this turn's price question, until it is answered.
        self._price_for: str | None = None
        # The service a close question asked about, until the status answers.
        self._close_for: str | None = None
        # The guest asked for a named person: a message becomes a callback.
        self._person_asked = False

    def next_turn(
        self,
        system_prompt: str,
        state_json: dict[str, Any],
        input_text: str,
        *,
        timeout: float | None = None,  # rules answer at once: nothing to cut off
    ) -> LLMTurn:
        if state_json.get("greeted"):
            # The phone line said the disclosure already (telephony/handler.py).
            self._greeted = True
        if _as_tool_result(input_text) is None:
            # As the core arms `allergy_talk` (`loop.py`).
            if (
                speaks_of_allergies(input_text)
                or names_an_allergen(input_text)
                or names_coeliac(input_text)
            ):
                self._allergy_talk = True
            if self._allergy_talk and "?" in input_text and _SAFETY.search(input_text):
                # Kitchen notes only: the prompt's one sentence for it.
                return LLMTurn(
                    say=SAY_ALLERGENS_BEYOND
                    if settings.allergen_answers
                    else SAY_ALLERGY_NOTED
                )
        result = _as_tool_result(input_text)
        if result is not None:
            return self._after_tool(state_json, result)
        return self._after_customer(state_json, input_text)

    # -- Kundenzug ---------------------------------------------------------

    def _after_customer(self, state: dict[str, Any], text: str) -> LLMTurn:
        if _OBJECTION.search(text):
            return LLMTurn(
                tool_call=ToolCall("transfer_to_team", {"reason": "out_of_scope"})
            )
        if state.get("stage") != "readback_pending" and _SALES.search(text):
            return LLMTurn(tool_call=ToolCall("decline_call", {}))
        phone = state.get("slots", {}).get("phone")
        person_asked, self._person_asked = self._person_asked, False
        if person_asked and _MESSAGE.search(text) and phone:
            return LLMTurn(
                tool_call=ToolCall(
                    "create_callback",
                    {
                        "phone": phone,
                        "reason": "human_requested",
                        "summary": SUMMARY_PERSON,
                    },
                )
            )
        if away := _NAMED_PERSON.search(text):
            self._person_asked = True
            woman = away.group("woman") or away.group("boss")
            return LLMTurn(say=SAY_PERSON_AWAY.format("Die" if woman else "Der"))
        # A read-back waits for its yes first.
        price = (
            None
            if state.get("stage") == "readback_pending"
            else _PRICE_QUESTION.search(text)
        )
        self._price_for = price.group(1) if price else None
        if self._price_for:
            return LLMTurn(
                tool_call=ToolCall("search_menu", {"query": self._price_for})
            )
        patch = self._extract(text, state.get("slots", {}))
        if (
            self._pickup is None
            and state.get("stage") != "readback_pending"
            and _asks_a_close(text)
            and not _mentions_stem(text, OUT_OF_SCOPE)
        ):
            # Asked again even when known: the close may have passed (tools_v3).
            # `_status_checked` stays: an order later still asks for its flags.
            self._close_for = (
                "pickup"
                if _mentions_stem(text, PICKUP)
                else "delivery"
                if _mentions_stem(text, DELIVERY)
                else "order"
                if _mentions_stem(text, ORDER_WORD)
                else "dinein"
            )
            return LLMTurn(
                tool_call=ToolCall("get_service_status"), state_patch=patch or None
            )
        slots = {**state.get("slots", {}), **patch}

        if (
            self._pickup is not None
            and self._pickup.readback_for
            and state.get("stage") != "readback_pending"
            and not state.get("cart")
        ):
            # The core dropped the draft and its lines ("stornieren", #678):
            # nothing waits for a yes any more. An allergy takes back only the
            # draft and keeps the lines (below).
            self._pickup.readback_for = None
        if self._pickup is not None and self._pickup.readback_for:
            # "So lange? Dann hole ich es doch ab": a new draft, before any yes.
            if self._pickup.delivery and _mentions_stem(text, PICKUP):
                return self._pickup.to_pickup(slots)
            # Its own words, not the core's rule (consent.py): the time an
            # order's read-back states before its question is acknowledged too
            # (#678, #1120 (d)).
            timed = "Minuten." in (self._pickup.readback or "")
            yes = (
                _mentions_word(text, YES)
                or (timed and _mentions_word(text, ACKNOWLEDGED))
            ) and not _mentions_word(text, NO)
            if (
                not yes
                # The core kept it without a health word too ("Und gegen
                # Kiwi auch.", #1120 (a)).
                and (
                    speaks_of_health(text)
                    or text.strip() in state.get("allergy_said", [])
                )
                and state.get("stage") != "readback_pending"
            ):
                # The guest spoke of their health at the read-back, and the
                # core took the draft back (`loop._note_allergy_said`): the
                # same order once more, with what the guest said on its note.
                self._pickup.readback_for = None
                return self._pickup.draft_again(slots, _health_note(state))
            if not yes and any(field in patch for field in ADDRESS_FIELDS):
                return self._pickup.on_new_address(slots, patch)
            return self._pickup.on_readback(yes, text)
        if state.get("stage") == "readback_pending" and self._pickup is None:
            return self._after_readback(state, text, slots, patch)

        wants_delivery = _mentions_stem(text, DELIVERY)
        if self._pickup is not None and wants_delivery:
            self._pickup.delivery = True
        wants_pickup = self._pickup is None and (wants_delivery or _wants_pickup(text))
        # A denied allergy ("ich habe keine Allergie") is no allergy (#252).
        # Judged on the clause the search classifies, not with the dish in
        # front ("Ente auf Thai Art").
        # The allergy words as the domain reads them, not only "allergi": a
        # part with "Laktoseintoleranz" or "vertrage keine" next to a denial
        # was not judged, and the intolerance was lost (review of PR #330).
        mentioned = mentions_allergy(text)
        # Also a denial in a part of its own, before the dish: "Ich habe keine
        # Allergie, ich moechte Pho Bo zum Abholen", "... keine Allergie und
        # moechte Pho Bo zum Abholen" (Codex PR #330).
        parts = _PARTS.split(text)
        # Neighbouring parts with allergy words are one clause, judged whole:
        # split at its "und", "keine Allergien und Unvertraeglichkeiten gegen
        # Laktose" would leave a second part that reads as an intolerance
        # (Codex PR #338).
        runs: list[tuple[int, int]] = []
        for n in range(0, len(parts), 2):
            if mentions_allergy(parts[n]):
                if runs and runs[-1][1] == n - 2:
                    runs[-1] = (runs[-1][0], n)
                else:
                    runs.append((n, n))
        named = {run: "".join(parts[run[0] : run[1] + 1]) for run in runs}
        denying = [run for run, said in named.items() if denies_allergy(said)]
        # As the core judges it (`wishes.only_denies`).
        denied = only_denies(text)
        # The dish is searched without a denial said in a part of its own,
        # and without the separator in front of it (or behind it, first):
        # "Pho Bo und habe keine Allergie und die Sommerrollen" keeps one
        # "und" (Codex PR #330).
        dropped = {n for first, last in denying for n in range(first, last + 1)}
        dropped |= {first - 1 if first else last + 1 for first, last in denying}
        dish_text = "".join(p for n, p in enumerate(parts) if n not in dropped)
        # Only a statement next to a dish: a question about the dish goes to
        # the team (Codex PR #178). Whether the allergy reached a position is
        # checked on the search result (`_after_tool`).
        own_allergy = (
            wants_pickup
            and mentioned
            and not denied
            and "?" not in text
            and _opening_dish(text) is not None
        )
        stems: tuple[str, ...] = OUT_OF_SCOPE_IN_ORDER if self._pickup else OUT_OF_SCOPE
        if state.get("intent") == "reservation" and mentioned and "?" not in text:
            # The guest's allergy for a table goes on its note, by the core's
            # safety net (`guards.unnoted_allergy`, Maxi 15.11.2026).
            stems = tuple(s for s in stems if s != ALLERGY_STEM)
        if wants_pickup:
            stems = OUT_OF_SCOPE_IN_ORDER + tuple(
                s
                for s in OUT_OF_SCOPE
                if not ((own_allergy or denied) and s == ALLERGY_STEM)
            )
        if _mentions_stem(text, stems) or self._out_of_scope_request:
            # Vor der Statusabfrage, sonst verschluckt der erste Zug den Sonderfall.
            # Und gemerkt, bis der Rückruf steht: der nächste Zug enthält oft nur noch
            # die Rufnummer und träfe kein Stichwort mehr (Codex-Review PR #104, P1).
            self._out_of_scope_request = self._out_of_scope_request or text
            return self._out_of_scope(slots, patch)

        started_pickup = False
        if wants_pickup:
            self._pickup = PickupScript(self._menu)
            self._pickup.delivery = wants_delivery
            self._opening_allergy = text if own_allergy else None
            started_pickup = True
            if wants_delivery:
                dish_text = _delivery_dish(dish_text)
            if not self._status_checked:
                self._opening_query = _opening_dish(dish_text)

        if not self._status_checked:
            # Öffnung und Erreichbarkeit kennt nur die Datenbank (CLAUDE.md §2 Regel 1),
            # deshalb steht der Status vor jeder Zusage am Anfang des Gesprächs.
            self._status_checked = True
            return LLMTurn(
                tool_call=ToolCall("get_service_status"), state_patch=patch or None
            )

        if self._pickup is not None:
            if started_pickup:
                # Abholung erst nach der Statusabfrage genannt ("Guten Tag", dann
                # "die 23 zum Abholen"): wie im ersten Satz nur das Gericht suchen,
                # "zum Abholen" verdeckte sonst die 23 (Codex PR #130, P2). Ohne
                # Gericht die Frage nach der Bestellung, das Gesagte (Name,
                # Nummer) bleibt im state_patch (Review PR #133).
                dish = _opening_dish(dish_text)
                if dish is None:
                    return self._pickup.start(patch=patch)
                text = dish
            asked = _ASKED_INGREDIENT.search(text)
            if asked and self._pickup.cart and not settings.allergen_answers:
                return self._pickup.note_question(asked.group(1), slots, patch)
            turn = self._pickup.on_customer(text, slots, patch)
            self._remember_query(turn)
            return turn

        return self._next_step(slots, patch=patch, understood=bool(patch))

    def _remember_query(self, turn: LLMTurn) -> None:
        if turn.tool_call and turn.tool_call.name == "search_menu":
            self._last_query = turn.tool_call.args["query"]

    def _after_readback(
        self,
        state: dict[str, Any],
        text: str,
        slots: dict[str, Any],
        patch: dict[str, Any],
    ) -> LLMTurn:
        """Vom Entwurf zur Buchung führt nur ein klares Ja (CLAUDE.md §2 Regel 3)."""
        reservation_id = state.get("reservation_id")
        zustimmung = _mentions_word(text, YES) and not _mentions_word(text, NO)
        if zustimmung and reservation_id:
            return LLMTurn(
                tool_call=ToolCall(
                    "confirm", {"entity": "reservation", "entity_id": reservation_id}
                ),
                state_patch=patch or None,
            )
        if patch:
            # Korrektur beim Vorlesen ("Nein, wir sind fünf"): der bestehende Entwurf
            # trägt noch die alte Zahl, und ein späteres Ja bestätigte genau die
            # (Codex-Review PR #104, P1). Deshalb ein neuer Entwurf mit neuem
            # Vorlesesatz; der alte bleibt als Entwurf liegen und wird nie bestätigt.
            return self._next_step(slots, patch=patch)
        return LLMTurn(say=SAY_ASK_AGAIN, state_patch=patch or None)

    def _out_of_scope(self, slots: dict[str, Any], patch: dict[str, Any]) -> LLMTurn:
        phone = slots.get("phone")
        if not phone:
            return LLMTurn(say=QUESTIONS["phone"], state_patch=patch or None)
        return LLMTurn(
            tool_call=ToolCall(
                "create_callback",
                {
                    "phone": phone,
                    "reason": "out_of_scope",
                    "summary": (
                        f"{SUMMARY_OUT_OF_SCOPE} "
                        f"Kunde sagte: {self._out_of_scope_request}"
                    ),
                },
            ),
            state_patch=patch or None,
        )

    # -- Tool-Ergebnis -----------------------------------------------------

    def _after_tool(self, state: dict[str, Any], result: dict[str, Any]) -> LLMTurn:
        name = result.get("tool")
        data = result.get("data") or {}
        say = result.get("say")
        slots = state.get("slots", {})

        if self._price_for:
            # A model reads the price off the hit (#928); a sold-out one has
            # the search's own sentence.
            number, self._price_for = self._price_for, None
            hits = data.get("results") or []
            if name == "search_menu" and hits and "price_cents" in hits[0]:
                # Two dishes found ("7" and "07"): the search asks which (rule 2).
                if (hits[0].get("sold_out") or len(hits) > 1) and say:
                    return LLMTurn(say=say)
                euros, cents = divmod(hits[0]["price_cents"], 100)
                return LLMTurn(say=f"Die {number} kostet {euros},{cents:02d} Euro.")

        if name == "search_menu" and self._opening_allergy:
            request, self._opening_allergy = self._opening_allergy, None
            if not _allergy_on_a_dish(result):
                # The allergy reached no position (no dish, not on the menu,
                # sold out, several to choose from): it must not get lost, the
                # team calls back as before the order (review PR #178).
                prefix, self._opening_prefix = self._opening_prefix, None
                self._out_of_scope_request = request
                turn = self._out_of_scope(slots, {})
                return replace(turn, say=_join(prefix, turn.say)) if turn.say else turn
        if name == "search_menu" and self._opening_prefix is not None:
            return self._after_opening_search(result, slots)
        if not result.get("ok") and str(result.get("hint")).startswith(
            (HINT_UNNOTED_ALLERGY, HINT_UNNOTED_LATER.partition("„")[0])
        ):
            # The core wants the guest's health on a note, or an allergen said
            # later on one (#929): the stand-in writes what the guest said
            # about it, from the state, onto the whole order or the table (a
            # real model words it, the prompt).
            note = _health_note(state)
            if self._pickup is not None:
                return self._pickup.draft_again(slots, note)
            return LLMTurn(
                tool_call=ToolCall(
                    "create_reservation", {**_draft(slots), "note": note}
                )
            )
        if not result.get("ok") and result.get("hint") in (
            HINT_ALLERGY_CALL,
            HINT_ALLERGY_DISH,
            HINT_ALLERGY_TURN,
            HINT_UNLICENSED_ALLERGEN,
        ):
            # In an allergy turn only the core's sentences reach the guest
            # (#798): the stand-in knows the three fixed ones. It reads no
            # allergens, so a question gets the offer.
            if self._pickup is not None and self._pickup.asks_allergy():
                return LLMTurn(say=SAY_ASK_ALLERGY)
            if state.get("allergy_said"):
                return LLMTurn(say=SAY_ALLERGY_NOTED)
            return LLMTurn(say=SAY_ALLERGENS_OFFER)
        if (
            not result.get("ok")
            and result.get("hint") == HINT_LATE_READBACK
            and self._pickup is not None
        ):
            # The core wants the draft, not a question (`guards.late_read_back`);
            # handing over on it, as on any unknown refusal, would lose the call.
            return self._pickup.draft_now(slots)
        if name == "decline_call":
            # Refused by the core: a guest's business stands in the call.
            return LLMTurn(say=SAY_WHAT_ABOUT)
        if not result.get("ok"):
            if self._pickup is not None:
                # The tool's sentence offers pickup, or asks for one more dish.
                self._pickup.on_order_refused(
                    name, result.get("error_code"), result.get("hint")
                )
            if name == "search_menu" and self._pickup is not None:
                # War es die Antwort auf eine Rueckfrage, gilt die Frage weiter.
                reopened = self._pickup.on_search_failed(say)
                if reopened is not None:
                    return reopened
                # Was vor einer nachgeholten Suche verstanden wurde, geht mit.
                say = _join(self._pickup.take_carry(), say)
            # The core refused the call for the guest's name or number, a
            # number without its area code for one (agent/guards.py): ask for
            # it again. Handing over instead ended outside the opening hours
            # with a promise and neither a transfer nor a callback (Codex
            # PR #244, P1). The hint says so, the state does not: with a
            # caller ID it always holds a number (review after it, P1).
            again = self._asked_again(result.get("hint"))
            if again is not None:
                return again
            # A transfer's own sentence promises the team (SAY_ON_FAILURE):
            # the core carries it out instead.
            return self._after_failure(None if name == "transfer_to_team" else say)
        if name == "create_callback":
            self._out_of_scope_request = None
            return LLMTurn(say=say or SAY_HANDOVER)
        if name == "get_service_status" and self._close_for:
            # Answered once, also when the call failed (the error turn below).
            asked, self._close_for = self._close_for, None
            if result.get("ok"):
                return LLMTurn(
                    say=_join(self._greeting_once(), _close_answer(asked, data, say))
                )
        if name == "get_service_status":
            if self._out_of_scope_request:
                return self._out_of_scope(slots, {})
            if self._pickup is not None:
                greeting = self._greeting_once()
                prefix = _join(greeting, say)
                if not data.get("pickup_enabled", True) and not data.get(
                    "delivery_enabled", True
                ):
                    # Neither pickup nor delivery takes an order now: the
                    # status says so, and no dish is asked for (docs/24, T-5.2).
                    # With delivery open the core's sentence at the draft
                    # offers it, so that order is still taken.
                    self._opening_query = self._opening_allergy = None
                    # Open for dining in, the status may speak of no pickup at
                    # all ("Lieferung ist gerade pausiert.").
                    named = say and ("Abholung" in say or not data.get("is_open"))
                    self._pickup.closed = (
                        say if named else _join(say, SAY_PICKUP_CLOSED)
                    )
                    return LLMTurn(say=_join(greeting, self._pickup.closed))
                if self._opening_query:
                    self._opening_prefix = prefix or ""
                    self._last_query, self._opening_query = self._opening_query, None
                    return LLMTurn(
                        tool_call=ToolCall("search_menu", {"query": self._last_query})
                    )
                return self._pickup.start(prefix)
            return self._next_step(slots, prefix=self._greeting_once(), extra=say)
        if self._pickup is not None:
            if name == "search_menu":
                return self._pickup.on_search(self._last_query, data, slots, say)
            if name == "draft_order":
                return self._pickup.on_draft(data)
            if name == "find_customer":
                return self._pickup.on_lookup(data, say, slots)
            if name == "check_delivery":
                return self._pickup.on_zone(slots)
        if name == "check_slot":
            if data.get("available"):
                # The state is what the core took. A detail this script read
                # from the sentence may be missing there: the core keeps no
                # name or number the guest did not say as such, a number
                # without its area code for one (agent/guest_details.py).
                missing = _missing(slots)
                if missing:
                    return LLMTurn(
                        say=QUESTIONS[missing], understanding_failure=missing
                    )
                return LLMTurn(tool_call=ToolCall("create_reservation", _draft(slots)))
            # Alternativen stehen im vorgeschriebenen Satz aus dem Code (docs/05 §5).
            return LLMTurn(say=say or "Zu der Zeit ist leider nichts frei.")
        if name == "create_reservation":
            return LLMTurn(say=data["readback"])
        if name == "transfer_to_team" and not data.get("available"):
            # Nobody there: as after a failed tool, the core carries it out.
            return self._after_failure(None)
        return LLMTurn(say=say or SAY_HANDOVER)

    def _after_opening_search(
        self, result: dict[str, Any], slots: dict[str, Any]
    ) -> LLMTurn:
        """Die Suche mit dem Gericht aus dem ersten Satz, die Begruessung davor.
        Gesucht wird nur, wenn der Satz ein Gericht nennt (`_opening_dish`); findet
        die Suche es nicht, hoert der Gast das ("Schnitzel" gibt es nicht), statt
        nur gefragt zu werden, was er bestellen moechte (Codex PR #133, P2)."""
        assert self._pickup is not None
        prefix, self._opening_prefix = self._opening_prefix or None, None
        if not result.get("ok"):
            say = result.get("say")
            if not say:
                return self._pickup.start(prefix)
            return LLMTurn(say=_join(prefix, say))
        turn = self._pickup.on_search(
            self._last_query, result.get("data") or {}, slots, result.get("say")
        )
        if turn.say:
            return replace(turn, say=_join(prefix, turn.say))
        return turn

    def _asked_again(self, hint: object) -> LLMTurn | None:
        if hint == HINT_GUEST_PHONE:
            return LLMTurn(say=SAY_PHONE_AGAIN, understanding_failure="phone")
        if hint == HINT_GUEST_NAME:
            question = SAY_NAME if self._pickup is not None else QUESTIONS["guest_name"]
            return LLMTurn(say=question, understanding_failure="guest_name")
        if hint == HINT_PARTY_SIZE:
            return LLMTurn(
                say=QUESTIONS["party_size"], understanding_failure="party_size"
            )
        return None

    def _after_failure(self, say: str | None) -> LLMTurn:
        """Ein Fehlschlag mit vorgeschriebenem Satz geht an den Kunden zurück, der
        dann etwas anderes vorschlagen kann. Ohne Satz bleibt nur die echte Übergabe
        an das Team, nie eine erfundene Auskunft (CLAUDE.md §2 Regeln 2 und 5).
        A failed transfer too: the core carries the new one out with the callback
        where nobody answers (`loop._handoff`); a handover sentence here promised
        the team with nothing behind it (Codex PR #244, P1)."""
        if say:
            return LLMTurn(say=say)
        return LLMTurn(
            tool_call=ToolCall("transfer_to_team", {"reason": "not_understood"})
        )

    # -- gemeinsamer Fortschritt ------------------------------------------

    def _next_step(
        self,
        slots: dict[str, Any],
        *,
        patch: dict[str, Any] | None = None,
        prefix: str | None = None,
        extra: str | None = None,
        understood: bool = True,
    ) -> LLMTurn:
        missing = _missing(slots)
        if missing:
            say = " ".join(p for p in (prefix, extra, QUESTIONS[missing]) if p)
            return LLMTurn(
                say=say,
                state_patch=patch or None,
                # Nichts verstanden, obwohl gefragt war: das zählt die Leiter
                # (docs/05 §2), nicht dieses Modul.
                understanding_failure=None if understood else missing,
            )
        return LLMTurn(
            tool_call=ToolCall(
                "check_slot",
                {
                    "reserved_for": slots["reserved_for"],
                    "party_size": slots["party_size"],
                },
            ),
            state_patch=patch or None,
        )

    def _greeting_once(self) -> str | None:
        """Die Pflicht-Offenlegung als KI steht im ersten Satz (prompts/system_v1.md),
        danach nie wieder."""
        if self._greeted:
            return None
        self._greeted = True
        return GREETING

    # -- Erkennung ---------------------------------------------------------

    def _extract(self, text: str, slots: dict[str, Any]) -> dict[str, Any]:
        patch: dict[str, Any] = {}
        party = _party_size(text)
        if party:
            patch["party_size"] = party
        when = self._reserved_for(text, slots)
        if when:
            patch["reserved_for"] = when
        name = _NAME.search(text)
        if name:
            patch["guest_name"] = name.group(1)
        phone = _phone(text)
        if phone:
            patch["phone"] = phone
        if self._pickup is not None or _mentions_stem(text, DELIVERY):
            patch |= _address_said(text)
            if self._pickup is not None and self._pickup.delivery:
                patch |= _labelled_address(text, patch)
            if self._pickup is not None and self._pickup.takes_address(slots):
                patch |= _address_answer(text, {**slots, **patch})
        return patch

    def _reserved_for(self, text: str, slots: dict[str, Any]) -> str | None:
        """Nur mit Uhrzeit: ein Tag allein reicht für keine Reservierung, und geraten
        wird nicht (CLAUDE.md §2 Regel 2). Ohne Tagesangabe gilt der schon genannte
        Tag - auf eine Alternative antwortet der Gast nur mit der Uhrzeit ("dann
        halb acht"), und ohne den gemerkten Tag buchte das den Abend auf heute um
        (Codex-Review PR #104, P1). Ist noch kein Tag genannt, gilt heute, sofern die
        Zeit noch kommt, sonst morgen."""
        clock = _clock(text)
        if clock is None:
            return None
        hour, minute = clock
        local_now = self._now.astimezone(self._zone)
        day = _day(text, local_now)
        if day is None and _DATE.search(text):
            # Ein genanntes, aber unmoegliches Datum ("am 31.02.") ist nicht
            # verstanden. Es stillschweigend durch den heutigen Tag zu ersetzen waere
            # geraten (CLAUDE.md §2 Regel 2), also gilt die Zeit als unverstanden.
            return None
        day = day or self._known_day(slots.get("reserved_for"))
        if day is None:
            candidate = local_now.replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
            if candidate <= local_now:
                candidate += timedelta(days=1)
            return candidate.isoformat()
        return datetime(
            day.year, day.month, day.day, hour, minute, tzinfo=self._zone
        ).isoformat()

    def _known_day(self, reserved_for: Any) -> date | None:
        """Der Tag aus einer bereits genannten Wunschzeit, in der Zeitzone des Betriebs."""
        if not isinstance(reserved_for, str):
            return None
        try:
            return datetime.fromisoformat(reserved_for).astimezone(self._zone).date()
        except ValueError:
            return None


def _missing(slots: dict[str, Any]) -> str | None:
    """The first detail of a reservation that is still open."""
    return next((field for field in SLOT_ORDER if not slots.get(field)), None)


def _draft(slots: dict[str, Any]) -> dict[str, Any]:
    return {field: slots[field] for field in SLOT_ORDER}


def _as_tool_result(text: str) -> dict[str, Any] | None:
    """`agent/loop.py` gibt Tool-Ergebnisse als JSON-Zeile zurück statt als Kundenzug."""
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None
    if isinstance(parsed, dict) and "tool" in parsed:
        return parsed
    return None


def _allergy_on_a_dish(result: dict[str, Any]) -> bool:
    """Did the search put the guest's allergy on one dish that can be ordered?
    Several hits are not enough: the choice can still be rejected, and the
    allergy would go with it (Codex PR #178)."""
    data = result.get("data") or {}
    return bool(result.get("ok")) and any(
        (part.get("wish") or {}).get("kind") == "allergy"
        and part.get("match_type") in CLEAR_MATCHES
        and any(not hit.get("sold_out") for hit in (part.get("results") or [])[:1])
        for part in data.get("positions") or [data]
    )


def _mentions_stem(text: str, stems: tuple[str, ...]) -> bool:
    """Teilstueck-Treffer, gewollt: "liefer" deckt Lieferung, liefern, geliefert ab."""
    lowered = text.lower()
    return any(stem in lowered for stem in stems)


def _health_note(state: dict[str, Any]) -> str:
    """The note the stand-in writes for the guest's health: their own words
    (`allergy_said`), as the prompt asks, "WICHTIG !!!" in front."""
    said = " ".join(state.get("allergy_said", [])).rstrip(" .")
    return f"WICHTIG !!! {said}"


def _mentions_word(text: str, words: tuple[str, ...]) -> bool:
    """Ganze Woerter: "ja" darf nicht in "Januar" oder "Jana" treffen, sonst gilt ein
    Nachdenken als Zustimmung und bucht den Entwurf (Codex-Review PR #104, P1)."""
    lowered = text.lower()
    return any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in words)


def _number_before(text: str, noun: re.Pattern[str]) -> int | None:
    """Die Zahl unmittelbar vor einem Wort wie "Personen". Geprüft werden die
    letzten drei Wörter davor, weil eine Zahl auch auseinandergeschrieben kommt
    ("drei und zwanzig"); `parse_cardinal` verlangt, dass der ganze Ausschnitt
    eine Zahl ist, und lehnt "wir sind" von selbst ab."""
    match = noun.search(text)
    if match is None:
        return None
    davor = text[: match.start()].split()
    for anzahl in (3, 2, 1):
        if len(davor) >= anzahl:
            value = parse_cardinal(" ".join(davor[-anzahl:]))
            if value is not None:
                return value
    return None


def _party_size(text: str) -> int | None:
    match = _PARTY_TABLE.search(text)
    if match:
        value = parse_cardinal(match.group(1))
        if value is not None:
            return value
    return _number_before(text, _PARTY_NOUN)


def _address_said(text: str) -> dict[str, str]:
    """An address in plain digits, wherever it is said."""
    said: dict[str, str] = {}
    if postal := _POSTAL.search(text):
        said["postal_code"], said["city"] = postal.groups()
    if street := _STREET.search(text):
        said["street"], said["house_number"] = street.groups()
        if again := _HOUSE_AGAIN.search(text, street.end()):
            said["house_number"] = again[1]
    return said


def _labelled_address(text: str, found: dict[str, str]) -> dict[str, str]:
    """What the guest names by its label, also as a correction of the read-back
    ("Nein, die Hausnummer ist 41"), and the number behind a street in words."""
    said: dict[str, str] = {}
    code = _LABELLED_POSTAL.search(text)
    if code and "postal_code" not in found and (digits := _digits_said(code[1])):
        said["postal_code"] = digits
        if code[2]:
            said["city"] = code[2]
    mark = _LABELLED_HOUSE.search(text) or _STREET_ALONE.search(text)
    if (
        mark
        and "house_number" not in found
        and (number := _house_number(text[mark.end() :]))
    ):
        said["house_number"] = number
    return said


def _address_answer(text: str, slots: dict[str, Any]) -> dict[str, str]:
    """The answer while the address is asked for and not accepted: a spelled
    street, a street without its number, a city, a bare number. Keys on the
    phone reach the core as bare digits (`telephony/handler.py` `on_dtmf`). A
    bare number is the house number the street still lacks, else the code."""
    said: dict[str, str] = {}
    if spelled := _SPELLED.search(text):
        letters = "".join(char for char in spelled[1] if char.isalpha())
        said["street"] = letters.capitalize() + (spelled[2] or "").lower()
        if number := _house_number(text[spelled.end() :]):
            said["house_number"] = number
    elif street := _STREET_ALONE.search(text):
        said["street"] = street[1]
    if city := _CITY.search(text):
        said["city"] = city[1]
    digits = _digits_said(text)
    if digits and len(digits) <= _MAX_ADDRESS_DIGITS:
        wanted = "postal_code"
        if slots.get("street") and not slots.get("house_number"):
            wanted = "house_number"
        said[wanted] = digits
    return said


def _house_number(text: str) -> str | None:
    """The words `text` starts with as a house number: "7b", "7 b", "sieben b"."""
    match = _HOUSE.match(text)
    if match is None:
        return None
    number = match[1] if match[1].isdigit() else parse_cardinal(match[1])
    return f"{number}{(match[2] or '').lower()}" if number else None


def _digits_said(text: str) -> str | None:
    """A sentence of digits and number words as digits, or None: "12345", "eins
    zwei drei vier fuenf", "zwoelf drei fuenfundvierzig"."""
    words = re.findall(r"[^\W_]+", text)
    parts = [w if w.isdigit() else parse_cardinal(w) for w in words]
    if not parts or None in parts:
        return None
    return "".join(str(part) for part in parts)


def _phone(text: str) -> str | None:
    for match in _PHONE.finditer(text):
        raw = match.group(1).strip()
        if sum(character.isdigit() for character in raw) >= 7:
            # Normalisiert wird in domain/customers/phone.py, nicht hier.
            return raw
    return None


def _clock(text: str) -> tuple[int, int] | None:
    for pattern in (_TIME_COLON, _TIME_DOT):
        match = pattern.search(text)
        if match:
            return _valid_clock(int(match.group(1)), int(match.group(2)))
    match = _TIME_HOUR.search(text)
    if match:
        return _valid_clock(int(match.group(1)), int(match.group(2) or 0))
    match = _TIME_HALF.search(text)
    if match:
        hour = parse_cardinal(match.group(1))
        # "halb acht" ist 19:30, nicht 20:30 - und am Telefon abends gemeint.
        return _valid_clock((hour - 1) % 24, 30) if hour else None
    return None


# Unter dieser Stunde ist die Abendangabe gemeint: "um sieben" heißt 19 Uhr, "halb
# acht" 19:30. Ab elf bleibt die Zahl stehen, sonst würde aus dem Mittagstisch um
# 11:30 die Nacht um 23:30.
PM_BELOW_HOUR = 11


def _valid_clock(hour: int, minute: int) -> tuple[int, int] | None:
    if hour < PM_BELOW_HOUR:
        hour += 12
    return (hour, minute) if hour < 24 and minute < 60 else None


def _day(text: str, local_now: datetime) -> date | None:
    lowered = text.lower()
    match = _DATE.search(text)
    if match:
        year = int(match.group(3)) if match.group(3) else local_now.year
        try:
            return date(year, int(match.group(2)), int(match.group(1)))
        except ValueError:
            # "am 31.02." ist ein zu erwartender Erkennungsfehler: nicht verstanden,
            # kein Absturz mitten im Gespräch (Codex-Review PR #104, P2).
            return None
    if "übermorgen" in lowered:
        return (local_now + timedelta(days=2)).date()
    if "morgen" in lowered:
        return (local_now + timedelta(days=1)).date()
    if "heute" in lowered:
        return local_now.date()
    for name, index in WEEKDAYS.items():
        if name in lowered:
            ahead = (index - local_now.weekday()) % 7 or 7
            return (local_now + timedelta(days=ahead)).date()
    return None


# Was im ersten Satz nur die Abholung ankuendigt, nicht das Gericht. Ein echtes
# Modell gaebe search_menu nur das Gericht; das Skript streicht den Rest.
_PICKUP_WORDS = re.compile(
    r"\b(?:zu[mr]\s+)?(?:abholen|mitnehmen)\b|\bbestell\w*|\b(?:et)?was\b|\bgerne?\b|\b(?:guten\s+(?:tag|abend|morgen)|hallo|moin)\b",
    re.IGNORECASE,
)


def _wants_pickup(text: str) -> bool:
    if _mentions_stem(text, PICKUP):
        return True
    return _mentions_stem(text, ORDER_WORD) and not _mentions_stem(
        text, RESERVATION_WORDS
    )


def _delivery_dish(text: str) -> str:
    """The sentence that announces a delivery without the address and the word
    for it, and with no dish in it unless a number says so: "liefern Sie heute
    noch?" names none."""
    rest = _STREET.sub(" ", _POSTAL.sub(" ", text))
    rest = _DELIVERY_WORDS.sub(" ", rest)
    return rest if re.search(r"\d", rest) else ""


def _opening_dish(text: str) -> str | None:
    """Das Gericht aus dem Satz, der die Abholung ankuendigt ("Ich moechte die 23
    zum Abholen" -> "Ich moechte die 23"), oder None, wenn er keins nennt. Name
    und Rufnummer im selben Satz sind kein Gericht: sie kommen in den
    state_patch, nicht in die Suche (Review PR #133)."""
    rest = _PICKUP_WORDS.sub(" ", text)
    rest = _PHONE.sub(_drop_phone, _NAME_CLAUSE.sub(" ", rest)).strip(" .,!?")
    return rest if normalize_query(rest) or re.search(r"\d", rest) else None


def _drop_phone(match: re.Match[str]) -> str:
    """Nur eine echte Rufnummer (sieben Ziffern, wie in `_phone`) faellt weg. Nach
    dem Streichen von "zum Abholen bestellen" stehen Leerzeichen hinter der 13, und
    "13    " sah sonst aus wie eine Nummer (Eval-Suite T-5.2)."""
    raw = match.group(1)
    return " " if sum(c.isdigit() for c in raw) >= 7 else match.group(0)


def _asks_a_close(text: str) -> bool:
    """A close question, judged on its own clause: "bis wann kann ich
    reservieren" asks a table, "bis wann kann es fertig sein" a wait."""
    found = _CLOSE_QUESTION.search(text)
    if found is None:
        return False
    clause = re.split(r"[.?!]", text[found.start() :])[0]
    return not _mentions_stem(clause, (*RESERVATION_WORDS, "fertig"))


def _close_answer(asked: str, data: dict[str, Any], say: str | None) -> str:
    """The closes asked about, as the model gets them, in local time: an order
    question names pickup and delivery, and so does an open question while
    the tables are closed (tools_v3). None open: the core's sentence, which
    names the next opening."""
    closes = data.get("closes") or {}
    if asked == "order" or (asked == "dinein" and not closes.get("dinein")):
        services: tuple[str, ...] = ORDER_SERVICES
    else:
        services = (asked,)
    said = [
        CLOSE_ANSWERS[s].format(_spoken_clock(closes[s]))
        for s in services
        if closes.get(s)
    ]
    if said:
        return " ".join(said)
    if not data.get("is_open") and say:
        return say
    # Open, but not for this: the core's sentence is only a side note then.
    return _join(SAY_CLOSED_NOW, say) or SAY_CLOSED_NOW


def _spoken_clock(moment: str) -> str:
    local = datetime.fromisoformat(moment)
    minute = "" if local.minute == 0 else f":{local.minute:02d}"
    return f"{local.hour}{minute} Uhr"


def _join(*parts: str | None) -> str | None:
    joined = " ".join(p for p in parts if p)
    return joined or None
