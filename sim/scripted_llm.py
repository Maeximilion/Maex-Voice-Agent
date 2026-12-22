"""Rule-based stand-in for the model until T-2.4 connects a real one.

`api/agent/llm.py` provides the interface (`LLMClient`) and a test double for
the loop unit tests; this is the scriptable fake for `sim/` that its
docstring announces. It understands the flows from `prompts/system_v2.md`:
query the status, then either collect the reservation details, `check_slot`,
`create_reservation`, read back, `confirm` on a yes - or a pickup
(`sim/scripted_order.py`).

It is explicitly **not** a language model: it guesses nothing, it recognizes
patterns. Where it recognizes nothing, it reports a failed attempt
(`understanding_failure`) and leaves the ladder to `agent/ladder.py`.
Business data (opening, capacity, read-back sentence) comes exclusively from
the tool results here too, never from this module (CLAUDE.md §2 rule 1).
"""

import json
import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from api.agent.llm import LLMTurn, ToolCall
from api.domain.menu.normalize import normalize_query
from api.domain.menu.numberwords import parse_cardinal
from sim.scripted_order import PickupScript

# Order in which the questions are asked. Matches the required fields of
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
    "Ich kann einen Tisch für Sie reservieren oder eine Bestellung zum Abholen aufnehmen."
)
SAY_CONFIRMED = "Ist notiert. Vielen Dank für den Anruf und bis dann."
SAY_ASK_AGAIN = "Was soll ich ändern?"
SAY_HANDOVER = "Ich gebe an das Team weiter."

# Requests this script cannot handle itself: delivery (not yet in version 2),
# allergens and reading out the menu (that needs a real model).
OUT_OF_SCOPE = ("speisekarte", "liefer", "allergi", "karte")
# During an order "Karte" comes up naturally ("die 23 von der Karte").
# The question about allergens goes to the team; an own allergy ("ich habe
# eine Erdnussallergie") is a note on the item (E14, Codex PR #139).
OUT_OF_SCOPE_IN_ORDER = ("liefer", "allergen", "allergiefrei")
PICKUP = ("abhol", "mitnehmen")
# "bestellen" alone is not a pickup: "einen Tisch bestellen" is a
# reservation (Codex PR #130, P1). Only without a word from the reservation.
ORDER_WORD = ("bestell",)
RESERVATION_WORDS = ("tisch", "reserv", "platz", "personen")
SUMMARY_OUT_OF_SCOPE = "Anliegen außerhalb dessen, was die KI selbst kann."

YES = ("ja", "genau", "passt", "richtig", "stimmt", "gerne", "jawohl", "okay", "ok")
NO = ("nein", "nicht", "falsch", "doch nicht", "anders")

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
# Ignore upper and lower case only for the lead-in: the name itself must
# start with a capital, otherwise "auf morgen" would yield the name "morgen".
_NAME = re.compile(
    r"(?i:auf den namen|mein name ist|name ist|ich heiße|ich heisse|auf)\s+"
    r"([A-ZÄÖÜ][^\s,.;!?]{1,40})"
)
# At least seven digits, so a time ("19:30") and a date ("22.09.") do not pass
# as a phone number. That is why the dot is deliberately missing from the
# character class.
# Only the unambiguous lead-ins of a name. The bare "auf" of _NAME is a
# preposition in a dish name ("Ente auf Reis") (Codex PR #133, P2).
_NAME_CLAUSE = re.compile(
    r"(?i:auf den namen|mein name ist|name ist|ich heiße|ich heisse)\s+"
    r"[A-ZÄÖÜ][^\s,.;!?]{1,40}"
)
_PHONE = re.compile(r"(\+?\d[\d\s/()-]{5,})")
_TIME_COLON = re.compile(r"\b(\d{1,2}):(\d{2})\b")
_TIME_DOT = re.compile(r"\b(\d{1,2})\.(\d{2})\s*uhr\b", re.IGNORECASE)
_TIME_HOUR = re.compile(r"\b(\d{1,2})\s*uhr(?:\s+(\d{1,2}))?\b", re.IGNORECASE)
_TIME_HALF = re.compile(r"\bhalb\s+([\wäöüß]+)", re.IGNORECASE)
_DATE = re.compile(r"\b(\d{1,2})\.\s*(\d{1,2})\.(\d{4})?")


class ScriptedLLM:
    """One object per call: `sim/` builds it together with the conversation state.

    `now` and `timezone` come from outside, so a replay understands the same
    sentence the same way twice ("morgen um 19 Uhr" otherwise depends on the
    calendar of the machine).
    """

    def __init__(self, *, now: datetime, timezone: str):
        self._now = now
        self._zone = ZoneInfo(timezone)
        self._status_checked = False
        self._greeted = False
        # The request outside version 1 heard last, until the callback is in
        # place (Codex review PR #104, P1).
        self._out_of_scope_request: str | None = None
        # Pickup as soon as the guest mentions it; the last search query, because
        # the tool result does not carry it.
        self._pickup: PickupScript | None = None
        self._last_query = ""
        # "Ich moechte die 23 zum Abholen": the first sentence already names a dish.
        # It is searched after the status query, the greeting is spoken before it
        # (Codex PR #130, P2).
        self._opening_query: str | None = None
        self._opening_prefix: str | None = None

    def next_turn(
        self, system_prompt: str, state_json: dict[str, Any], input_text: str
    ) -> LLMTurn:
        result = _as_tool_result(input_text)
        if result is not None:
            return self._after_tool(state_json, result)
        return self._after_customer(state_json, input_text)

    # -- Kundenzug ---------------------------------------------------------

    def _after_customer(self, state: dict[str, Any], text: str) -> LLMTurn:
        patch = self._extract(text, state.get("slots", {}))
        slots = {**state.get("slots", {}), **patch}

        if self._pickup is not None and self._pickup.readback_for:
            yes = _mentions_word(text, YES) and not _mentions_word(text, NO)
            return self._pickup.on_readback(yes)
        if state.get("stage") == "readback_pending" and self._pickup is None:
            return self._after_readback(state, text, slots, patch)

        stems = OUT_OF_SCOPE_IN_ORDER if self._pickup else OUT_OF_SCOPE
        if _mentions_stem(text, stems) or self._out_of_scope_request:
            # Before the status query, otherwise the first turn swallows the special
            # case.
            # And remembered until the callback is in place: the next turn often
            # contains
            # only the phone number and would hit no keyword any more (Codex review PR
            # #104, P1).
            self._out_of_scope_request = self._out_of_scope_request or text
            return self._out_of_scope(slots, patch)

        started_pickup = False
        if self._pickup is None and _wants_pickup(text):
            self._pickup = PickupScript()
            started_pickup = True
            if not self._status_checked:
                self._opening_query = _opening_dish(text)

        if not self._status_checked:
            # Only the database knows opening and availability (CLAUDE.md §2 rule 1),
            # which is why the status comes at the start of the conversation, before any
            # promise.
            self._status_checked = True
            return LLMTurn(
                tool_call=ToolCall("get_service_status"), state_patch=patch or None
            )

        if self._pickup is not None:
            if started_pickup:
                # Pickup only mentioned after the status query ("Guten Tag", then
                # "die 23 zum Abholen"): as in the first sentence search only the
                # dish, "zum Abholen" would otherwise hide the 23 (Codex PR #130,
                # P2). Without a dish the question about the order, what was said
                # (name, number) stays in the state_patch (review PR #133).
                dish = _opening_dish(text)
                if dish is None:
                    return self._pickup.start(patch=patch)
                text = dish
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
        """Only a clear yes leads from the draft to the booking (CLAUDE.md §2 rule
        3)."""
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
            # Correction during the read-back ("Nein, wir sind fünf"): the existing
            # draft still carries the old number, and a later yes would confirm exactly
            # that (Codex review PR #104, P1). Hence a new draft with a new read-back
            # sentence; the old one stays behind as a draft and is never confirmed.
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

        if name == "search_menu" and self._opening_prefix is not None:
            return self._after_opening_search(result, slots)
        if not result.get("ok"):
            if name == "search_menu" and self._pickup is not None:
                # If it was the answer to a question back, the question still applies.
                reopened = self._pickup.on_search_failed(say)
                if reopened is not None:
                    return reopened
                # What was understood before a search made up later goes along.
                say = _join(self._pickup.take_carry(), say)
            return self._after_failure(name, say)
        if name == "create_callback":
            self._out_of_scope_request = None
            return LLMTurn(say=say or SAY_HANDOVER)
        if name == "get_service_status":
            if self._out_of_scope_request:
                return self._out_of_scope(slots, {})
            if self._pickup is not None:
                prefix = _join(self._greeting_once(), say)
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
            if name == "confirm" and "pickup_code" in data:
                return self._pickup.on_confirmed(data)
        if name == "check_slot":
            if data.get("available"):
                return LLMTurn(tool_call=ToolCall("create_reservation", _draft(slots)))
            # Alternatives are in the prescribed sentence from the code (docs/05 §5).
            return LLMTurn(say=say or "Zu der Zeit ist leider nichts frei.")
        if name == "create_reservation":
            return LLMTurn(say=data["readback"])
        if name == "confirm":
            return LLMTurn(say=SAY_CONFIRMED)
        return LLMTurn(say=say or SAY_HANDOVER)

    def _after_opening_search(
        self, result: dict[str, Any], slots: dict[str, Any]
    ) -> LLMTurn:
        """The search with the dish from the first sentence, the greeting before it.
        A search only happens if the sentence names a dish (`_opening_dish`); if the
        search does not find it, the guest hears that ("Schnitzel" does not exist)
        instead of only being asked what they would like to order (Codex PR #133,
        P2)."""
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

    def _after_failure(self, name: str | None, say: str | None) -> LLMTurn:
        """A failure with a prescribed sentence goes back to the customer, who can
        then suggest something else. Without a sentence only the real handover to the
        team remains, never invented information (CLAUDE.md §2 rules 2 and 5)."""
        if say:
            return LLMTurn(say=say)
        if name == "transfer_to_team":
            return LLMTurn(say=SAY_HANDOVER)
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
        missing = next((f for f in SLOT_ORDER if not slots.get(f)), None)
        if missing:
            say = " ".join(p for p in (prefix, extra, QUESTIONS[missing]) if p)
            return LLMTurn(
                say=say,
                state_patch=patch or None,
                # Nothing understood although a question was asked: the ladder
                # counts that (docs/05 §2), not this module.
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
        """The mandatory disclosure as an AI is in the first sentence
        (prompts/system_v1.md), never again after that."""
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
        return patch

    def _reserved_for(self, text: str, slots: dict[str, Any]) -> str | None:
        """Only with a time: a day alone is not enough for a reservation, and there
        is no guessing (CLAUDE.md §2 rule 2). Without a day the day already named
        applies - to an alternative the guest answers with the time only ("dann halb
        acht"), and without the remembered day that would rebook the evening onto
        today (Codex review PR #104, P1). If no day has been named yet, today
        applies if the time is still ahead, otherwise tomorrow."""
        clock = _clock(text)
        if clock is None:
            return None
        hour, minute = clock
        local_now = self._now.astimezone(self._zone)
        day = _day(text, local_now)
        if day is None and _DATE.search(text):
            # A date that was named but is impossible ("am 31.02.") is not
            # understood. Silently replacing it with today would be a guess
            # (CLAUDE.md §2 rule 2), so the time counts as not understood.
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
        """The day from a requested time already named, in the tenant's time zone."""
        if not isinstance(reserved_for, str):
            return None
        try:
            return datetime.fromisoformat(reserved_for).astimezone(self._zone).date()
        except ValueError:
            return None


def _draft(slots: dict[str, Any]) -> dict[str, Any]:
    return {field: slots[field] for field in SLOT_ORDER}


def _as_tool_result(text: str) -> dict[str, Any] | None:
    """`agent/loop.py` returns tool results as a JSON line instead of a customer turn."""
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None
    if isinstance(parsed, dict) and "tool" in parsed:
        return parsed
    return None


def _mentions_stem(text: str, stems: tuple[str, ...]) -> bool:
    """Substring match, intended: "liefer" covers Lieferung, liefern, geliefert."""
    lowered = text.lower()
    return any(stem in lowered for stem in stems)


def _mentions_word(text: str, words: tuple[str, ...]) -> bool:
    """Whole words: "ja" must not match in "Januar" or "Jana", otherwise thinking
    aloud counts as consent and books the draft (Codex review PR #104, P1)."""
    lowered = text.lower()
    return any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in words)


def _number_before(text: str, noun: re.Pattern[str]) -> int | None:
    """The number directly before a word like "Personen". The last three words
    before it are checked, because a number also comes written apart ("drei und
    zwanzig"); `parse_cardinal` requires the whole excerpt to be a number and
    rejects "wir sind" by itself."""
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


def _phone(text: str) -> str | None:
    for match in _PHONE.finditer(text):
        raw = match.group(1).strip()
        if sum(character.isdigit() for character in raw) >= 7:
            # Normalization happens in domain/customers/phone.py, not here.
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
        # "halb acht" is 19:30, not 20:30 - and on the phone the evening is meant.
        return _valid_clock((hour - 1) % 24, 30) if hour else None
    return None


# Below this hour the evening is meant: "um sieben" means 19:00, "halb acht"
# 19:30. From eleven on the number stands, otherwise the lunch table at
# 11:30 would become the night at 23:30.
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
            # "am 31.02." is a recognition error to be expected: not understood,
            # no crash in the middle of the conversation (Codex review PR #104, P2).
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


# What in the first sentence only announces the pickup, not the dish. A real
# model would give search_menu only the dish; the script strikes the rest.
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


def _opening_dish(text: str) -> str | None:
    """The dish from the sentence that announces the pickup ("Ich moechte die 23
    zum Abholen" -> "Ich moechte die 23"), or None if it names none. Name and
    phone number in the same sentence are not a dish: they go into the
    state_patch, not into the search (review PR #133)."""
    rest = _PICKUP_WORDS.sub(" ", text)
    rest = _PHONE.sub(_drop_phone, _NAME_CLAUSE.sub(" ", rest)).strip(" .,!?")
    return rest if normalize_query(rest) or re.search(r"\d", rest) else None


def _drop_phone(match: re.Match[str]) -> str:
    """Only a real phone number (seven digits, as in `_phone`) is dropped. After
    striking "zum Abholen bestellen" there are spaces behind the 13, and "13    "
    otherwise looked like a number (eval suite T-5.2)."""
    raw = match.group(1)
    return " " if sum(c.isdigit() for c in raw) >= 7 else match.group(0)


def _join(*parts: str | None) -> str | None:
    joined = " ".join(p for p in parts if p)
    return joined or None
