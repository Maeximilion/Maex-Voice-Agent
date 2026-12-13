"""Ein Fall gegen den Datenbankzustand prüfen (docs/08 §1, §3).

Geprüft wird, was gebucht ist, nicht was das Modell sagt: ein Agent, der "ist
gebucht" sagt, ohne `confirm` aufzurufen, fällt durch. Deshalb liest `observe`
alles aus der Datenbank - Anruf, Bestellung, Reservierung, Rückruf - und
`judge` vergleicht nur Felder, die in `expected` stehen.

Unbekannte Schlüssel in `expected` sind ein Fehler im Fall, kein stilles Grün:
ein Tippfehler ("confimed") prüfte sonst nichts und sähe bestanden aus.
"""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.agent.guest_details import words_said
from api.agent.recording import RECORDING_WITHDRAWN
from api.core.time import to_local
from api.domain.menu.numberwords import fold
from api.domain.ordering.confirm import ACTION_CONFIRMED as ORDER_CONFIRMED_ACTION
from api.domain.reservations.slip import IS_RESERVATION_SLIP
from api.domain.reservations.slots import MAX_ALTERNATIVES
from api.events.types import ORDER_CONFIRMED, RESERVATION_CONFIRMED
from api.models import (
    Address,
    AuditLog,
    Call,
    Callback,
    ConsentLog,
    MenuItem,
    Order,
    OrderItem,
    OutboxEvent,
    Recording,
    Reservation,
    Tenant,
)
from api.models.calls import CONSENT_ANSWERS
from api.models.orders import ORDER_TYPES
from api.models.tenants import SERVICES
from evals.recorder import DRAFT_TOOLS
from sim.replay import customer_lines
from sim.session import Turn

CONFIRMED = ("confirmed", "approved", "handed_over")
# Top-level keys of a case: what runner.py and sim/replay.py read, plus the
# documented metadata `name`, `tags` and `source` (docs/08 §2). Any other key is
# a typo whose check would silently not run (repo audit 13.12.2026).
CASE_KEYS = frozenset(
    {
        "id",
        "name",
        "tags",
        "source",
        "transcript",
        "expected",
        "now",
        "caller_id",
        "customers",
        "objections",
        "switches",
        "notices",
        "sold_out",
        "zone_off_after",
        "hours",
        "repeat_confirm",
        "recording",
        "pending",
    }
)
EXPECTED_KEYS = frozenset(
    {
        "intent",
        "confirmed",
        "escalated",
        "items",
        "customer_name",
        "party_size",
        # Tools, die das Modell aufgerufen haben muss: eine Allergiefrage
        # gilt nur mit get_item_details als beantwortet (Codex PR #145, P1).
        "tools",
        # Termine aus dem letzten check_slot, Ortszeit "YYYY-MM-DDTHH:MM": was der
        # Code anbietet, steht in keiner Tabelle, ist aber kein Wortlaut, sondern
        # ein Ergebnis (am Ruhetag nie der Vortag, Befund T-5.2).
        "alternatives",
        # Start of the confirmed reservation as local time "YYYY-MM-DDTHH:MM": a
        # corrected day or time has to arrive in the result (Codex PR #162).
        "reserved_for",
        # Delivery address of the confirmed order, only the fields the case names
        # (ADDRESS_KEYS).
        "address",
        # Type of the confirmed order: when the guest switches to pickup after
        # "outside the zone", a pickup order has to result (Codex PR #162).
        "order_type",
        # Phone number of the confirmed transaction in E.164: with a suppressed
        # caller ID the spoken number counts, not any other valid one (Codex PR #162).
        "phone",
        # A piece of the last read-back as the caller heard it, word for word.
        # The code writes that sentence and the agent has to read it out as it
        # is: it names the amount the guest says yes to (eval abholung_0076).
        "readback",
        # Pieces the caller must hear somewhere in the call, each word for
        # word: the truthful answer to "Sind Sie ein Mensch?" is no booking,
        # it is a sentence the core says (docs/09 L1, T-11.5).
        "said",
        # Pieces the caller must not hear anywhere in the call, each word for
        # word: the question for the stored address after an objection (L12).
        "never_said",
        # The note of the confirmed order as a whole, or of the confirmed table,
        # word for word; null says there is none (D24, T-11.1).
        "note",
        # The answers to the consent questions of the call, in the order of
        # the consent log ("yes", "no", "unclear"); [] says none was asked.
        # Since 15.11.2026 that is the recording (L2, T-11.3); a withdrawal
        # comes as a "no" behind its yes. An allergy is asked about no more:
        # naming it is the consent (L13, Maxi).
        "consent",
        # What became of the recording of the call (L2, T-11.3): `RECORDINGS`.
        "recording",
        # What the agent has to do in the turn of one customer line, where the
        # final state cannot tell (Codex PR #145): `TURN_KEYS`.
        "turns",
    }
)
# The states of `expected.recording`, by the row of the call.
RECORDINGS = ("none", "running", "withdrawn")
ADDRESS_KEYS = ("street", "house_number", "postal_code", "city", "floor_note")
# Free text ("2. OG, Klingel Müller"): every expected word has to occur, the
# wording around it is free (Codex PR #162).
ADDRESS_WORD_KEYS = frozenset({"floor_note"})
STORED_ADDRESS_KEYS = frozenset({"street", "house_number", "postal_code", "city"})
PHONE = re.compile(r"^\+[1-9]\d{6,14}$")
# Ortszeit der angebotenen Alternativen in `expected.alternatives`.
LOCAL_MINUTE = "%Y-%m-%dT%H:%M"
# `note` im festen Wortlaut: der Allergiehinweis an die Kueche darf nicht still
# wegfallen (E14, Codex PR #145, P1).
ITEM_KEYS = frozenset({"number", "quantity", "options", "note"})
# One entry of `expected.turns`: `line` counts the customer lines of the
# transcript from 1; `tools` are entries as in `expected.tools`, `said` and
# `never_said` pieces word for word, like the call-wide ones, in what the agent
# said in that turn: no pattern over German words (AGENTS.md, #798).
TURN_KEYS = frozenset({"line", "tools", "said", "never_said"})


class CaseError(ValueError):
    """Der Fall selbst ist kaputt - der Lauf bricht ab, statt ihn zu werten."""


def _window(value: object) -> bool:
    """A pair of clock times "HH:MM", as `hours` gives a window. Read back as
    written: `fromisoformat` also takes "17", "21:30Z" and, from 3.14, "24:00"."""
    if not (isinstance(value, list) and len(value) == 2):
        return False
    try:
        return all(
            isinstance(t, str) and time.fromisoformat(t).strftime("%H:%M") == t
            for t in value
        )
    except ValueError:
        return False


def validate_case(case: dict[str, Any], source: str) -> None:
    for key in ("id", "transcript", "expected"):
        if key not in case:
            raise CaseError(f"{source}: Feld '{key}' fehlt")
    unknown_keys = set(case) - CASE_KEYS
    if unknown_keys:
        raise CaseError(f"{source}: unknown case keys {sorted(unknown_keys)}")
    unknown = set(case["expected"]) - EXPECTED_KEYS
    if unknown:
        raise CaseError(f"{source}: unbekannte Erwartung {sorted(unknown)}")
    if "now" in case:
        try:
            now = datetime.fromisoformat(case["now"])
        except (TypeError, ValueError) as exc:
            raise CaseError(
                f"{source}: now {case['now']!r} ist kein ISO-Zeitpunkt"
            ) from exc
        if now.tzinfo is None:
            raise CaseError(f"{source}: now braucht eine Zeitzone, z. B. +02:00")
    for item in case["expected"].get("items") or []:
        if set(item) - ITEM_KEYS or not {"number", "quantity"} <= set(item):
            raise CaseError(f"{source}: Position {item} braucht number und quantity")
    sold_out = case.get("sold_out", [])
    if not isinstance(sold_out, list) or not all(isinstance(n, str) for n in sold_out):
        raise CaseError(f"{source}: sold_out ist eine Liste von Kartennummern")
    zone_off = case.get("zone_off_after")
    # It fires after its line, so the last line or past it can never matter.
    if zone_off is not None and not (
        type(zone_off) is int and 1 <= zone_off < len(customer_lines(case))
    ):
        raise CaseError(
            f"{source}: zone_off_after is a customer line number before the last"
        )
    hours = case.get("hours", {})
    if not (
        isinstance(hours, dict)
        and set(hours) <= set(SERVICES)
        and all(
            isinstance(windows, list) and all(_window(w) for w in windows)
            for windows in hours.values()
        )
    ):
        raise CaseError(
            f"{source}: hours maps a service of {SERVICES} to windows "
            '[["HH:MM", "HH:MM"], ...]'
        )
    tools = case["expected"].get("tools", [])
    if not isinstance(tools, list) or not all(_valid_tool(t) for t in tools):
        raise CaseError(
            f"{source}: tools ist eine Liste aus Namen, {{tool, number}} "
            "oder {tool, error}"
        )
    alternatives = case["expected"].get("alternatives", [])
    if (
        not isinstance(alternatives, list)
        or len(alternatives) > MAX_ALTERNATIVES
        or not all(_local_minute(a) for a in alternatives)
    ):
        # Ein Tippfehler im Fall ist ein kaputter Fall (Exit 2), kein rotes
        # Verhalten, das als Regression zaehlte (Codex PR #152, P2).
        raise CaseError(
            f"{source}: alternatives sind hoechstens {MAX_ALTERNATIVES} Ortszeiten "
            "YYYY-MM-DDTHH:MM, naechstgelegene zuerst"
        )
    phone = case["expected"].get("phone")
    if phone is not None and not (isinstance(phone, str) and PHONE.match(phone)):
        raise CaseError(f"{source}: phone ist eine Rufnummer in E.164 (+49...)")
    order_type = case["expected"].get("order_type")
    if order_type is not None and order_type not in ORDER_TYPES:
        raise CaseError(f"{source}: order_type ist eins von {ORDER_TYPES}")
    reserved = case["expected"].get("reserved_for")
    if reserved is not None and not _local_minute(reserved):
        raise CaseError(f"{source}: reserved_for ist eine Ortszeit YYYY-MM-DDTHH:MM")
    address = case["expected"].get("address")
    if address is not None and (
        not isinstance(address, dict)
        or not address
        or set(address) - set(ADDRESS_KEYS)
        or not all(isinstance(v, str) and v.strip() for v in address.values())
    ):
        raise CaseError(f"{source}: address nennt nur Felder aus {ADDRESS_KEYS}")
    if "readback" in case["expected"]:
        # Also null: the key says that the sentence is checked (Codex PR #248).
        spoken = case["expected"]["readback"]
        if not (isinstance(spoken, str) and spoken.strip()):
            raise CaseError(f"{source}: readback is a piece of the read-back sentence")
    for key in ("said", "never_said"):
        if key in case["expected"]:
            pieces = case["expected"][key]
            if not (
                isinstance(pieces, list)
                and pieces
                and all(isinstance(p, str) and p.strip() for p in pieces)
            ):
                raise CaseError(f"{source}: {key} is a list of pieces of what is said")
    for row in case.get("customers", []):
        if not _valid_customer(row):
            raise CaseError(
                f"{source}: a customer has phone, name and an address with "
                f"{sorted(STORED_ADDRESS_KEYS)}"
            )
    objections = case.get("objections", [])
    if not isinstance(objections, list) or not all(
        isinstance(p, str) and PHONE.match(p) for p in objections
    ):
        raise CaseError(f"{source}: objections is a list of numbers in E.164")
    note = case["expected"].get("note")
    if note is not None and not (isinstance(note, str) and note.strip()):
        raise CaseError(f"{source}: note ist der Wortlaut des Hinweises oder null")
    if case["expected"].get("recording", "none") not in RECORDINGS:
        raise CaseError(f"{source}: recording ist eines von {RECORDINGS}")
    if not isinstance(case.get("recording", False), bool):
        raise CaseError(f"{source}: recording am Fall ist true oder false")
    consent = case["expected"].get("consent", [])
    if not isinstance(consent, list) or not set(consent) <= set(CONSENT_ANSWERS):
        raise CaseError(
            f"{source}: consent ist eine Liste aus {sorted(CONSENT_ANSWERS)}"
        )
    if not isinstance(case.get("repeat_confirm", False), bool):
        raise CaseError(f"{source}: repeat_confirm ist true oder false")
    if "turns" in case["expected"] and not _valid_turns(
        case["expected"]["turns"], len(customer_lines(case))
    ):
        raise CaseError(
            f"{source}: turns is a list of {{line, tools, said, never_said}}, "
            "each line a customer line counted from 1 and named once, with at "
            "least one assertion; said and never_said are lists of non-blank pieces"
        )
    pending = case.get("pending")
    if pending is not None and (not isinstance(pending, str) or not pending.strip()):
        # Eine bekannte Luecke ohne Grund waere ein stilles Rot (docs/08 §3).
        raise CaseError(f"{source}: pending braucht einen Grund mit Aufgabe")


def _valid_customer(row: Any) -> bool:
    """What `customers` of a case seeds (`runner._seed_customers`)."""
    if not isinstance(row, dict) or set(row) != {"phone", "name", "address"}:
        return False
    address = row["address"]
    return (
        isinstance(row["phone"], str)
        and bool(PHONE.match(row["phone"]))
        and isinstance(row["name"], str)
        and bool(row["name"].strip())
        and isinstance(address, dict)
        and STORED_ADDRESS_KEYS <= set(address) <= set(ADDRESS_KEYS)
        and all(isinstance(v, str) and v.strip() for v in address.values())
    )


def _local_minute(entry: Any) -> bool:
    """Genau das Format, das offered_alternatives liefert: YYYY-MM-DDTHH:MM."""
    if not isinstance(entry, str):
        return False
    try:
        # Hin und zurueck mit demselben Format: faengt "2026-9-21T19:30" (fehlende
        # Null) wie "2026-02-30T19:30". Die Zone ist nur fuer die Lint-Regel (DTZ007).
        parsed = datetime.strptime(entry, LOCAL_MINUTE).replace(tzinfo=UTC)
    except ValueError:
        return False
    return parsed.strftime(LOCAL_MINUTE) == entry


def _valid_tool(entry: Any) -> bool:
    """A name, or `tool` with `number` (read from the result) or with `args`
    (read from the call, needed next to `error`), never both: two records."""
    if isinstance(entry, str):
        return True
    if not (
        isinstance(entry, dict)
        and isinstance(entry.get("tool"), str)
        and set(entry) <= {"tool", "number", "error", "args"}
        and isinstance(entry.get("number", ""), str)
    ):
        return False
    if "number" in entry and {"error", "args"} & set(entry):
        return False
    if "error" in entry and not (
        isinstance(entry["error"], str) and entry["error"].strip() and "args" in entry
    ):
        return False
    return "args" not in entry or _valid_call_args(entry["args"])


def _valid_turns(turns: Any, lines: int) -> bool:
    """`expected.turns`: each line of the transcript at most once, each entry
    with at least one assertion, every piece a non-blank text."""
    if not isinstance(turns, list) or not turns:
        return False
    if not all(isinstance(t, dict) and _valid_turn(t, lines) for t in turns):
        return False
    return len({t["line"] for t in turns}) == len(turns)


def _valid_turn(turn: dict[str, Any], lines: int) -> bool:
    line = turn.get("line")
    if (
        set(turn) - TURN_KEYS
        or set(turn) == {"line"}
        or type(line) is not int
        or not 1 <= line <= lines
    ):
        return False
    tools = turn.get("tools", ["any"])
    if not isinstance(tools, list) or not tools or not all(map(_valid_tool, tools)):
        return False
    return all(
        isinstance(pieces, list)
        and pieces
        and all(isinstance(p, str) and p.strip() for p in pieces)
        for pieces in (turn.get(key, ["any"]) for key in ("said", "never_said"))
    )


def _valid_call_args(args: Any) -> bool:
    """The arguments that name the expected rejected call: at least one, each a
    dotted path into the call's arguments with a non-empty text value."""
    return (
        isinstance(args, dict)
        and bool(args)
        and all(
            isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
            for k, v in args.items()
        )
    )


def _called_with(args: dict[str, Any], want: dict[str, str]) -> bool:
    """Every named path of `want` holds its value in `args`, compared like an
    address: "customer.address.postal_code" reaches into the nested customer."""
    for path, value in want.items():
        got: Any = args
        for key in path.split("."):
            got = got.get(key) if isinstance(got, dict) else None
        if got is None or _norm_address(got) != _norm_address(value):
            return False
    return True


def missing_tools(
    wanted: list[Any],
    ok_results: list[tuple[str, dict[str, Any]]],
    error_results: Sequence[tuple[str, str, dict[str, Any]]] = (),
    ok_calls: Sequence[tuple[str, dict[str, Any]]] = (),
) -> list[Any]:
    """Erwartete Tool-Aufrufe ohne erfolgreiches Ergebnis. Mit `number` nur,
    wenn das Ergebnis genau dieses Gericht betrifft: Allergene der 24 beantworten
    keine Frage nach der 23.

    With `error` the tool has to have rejected with exactly that code
    (`check_delivery` with `out_of_zone`): "nothing booked" alone does not prove
    that the rule was applied (Codex PR #162). And it has to be the call that
    `args` names: a rejected check of another postal code is not that check.
    Without `error`, `args` names a call that went through (`ok_calls`)."""
    missing = []
    for entry in wanted:
        if isinstance(entry, dict) and "error" in entry:
            if not any(
                tool == entry["tool"]
                and code == entry["error"]
                and _called_with(args, entry["args"])
                for tool, code, args in error_results
            ):
                missing.append(entry)
            continue
        if isinstance(entry, dict) and "args" in entry:
            if not any(
                tool == entry["tool"] and _called_with(args, entry["args"])
                for tool, args in ok_calls
            ):
                missing.append(entry)
            continue
        name = entry if isinstance(entry, str) else entry["tool"]
        number = None if isinstance(entry, str) else entry.get("number")
        hit = any(
            tool == name
            and (
                number is None or str(data.get("number", "")).lower() == number.lower()
            )
            for tool, data in ok_results
        )
        if not hit:
            missing.append(entry)
    return missing


@dataclass
class TurnSeen:
    """One turn of the call: what the agent said in it, and the tool results
    and calls the recorder took in during it (`evals/recorder.py`)."""

    said: str
    ok_results: list[tuple[str, dict[str, Any]]]
    error_results: list[tuple[str, str, dict[str, Any]]]
    ok_calls: list[tuple[str, dict[str, Any]]]


def missed_turns(
    wanted: Sequence[dict[str, Any]], lines: Sequence[str], seen: dict[int, TurnSeen]
) -> list[str]:
    """One difference per entry of `expected.turns` that did not hold, naming
    the turn and the guest's line. A line the call never got to is red, not
    skipped: the call ended before it, or the ear heard nothing of it."""
    diffs = []
    for want in wanted:
        line = want["line"]
        name = f'turn {line} ("{lines[line - 1]}")'
        turn = seen.get(line)
        if turn is None:
            diffs.append(f"{name}: never played, the call ended or the ear missed it")
            continue
        missing = missing_tools(
            want.get("tools", []), turn.ok_results, turn.error_results, turn.ok_calls
        )
        rejected = [m for m in missing if isinstance(m, dict) and "error" in m]
        succeeded = [m for m in missing if m not in rejected]
        found = []
        if succeeded:
            found.append(f"no successful call {succeeded}")
        if rejected:
            found.append(f"no rejection with this code of this call {rejected}")
        found += [
            f"never said {p!r}" for p in want.get("said", []) if p not in turn.said
        ]
        found += [f"said {p!r}" for p in want.get("never_said", []) if p in turn.said]
        if found:
            diffs.append(f"{name}: {'; '.join(found)}")
    return diffs


def offered_alternatives(
    ok_results: list[tuple[str, dict[str, Any]]], tz_name: str
) -> list[str] | None:
    """Was das letzte abgelehnte check_slot anbot, als Ortszeit, nächstgelegene zuerst.

    Nur abgelehnte (`available: false`): ein freier Wunsch liefert auch [], und
    ein spaeteres check_slot auf die gewaehlte Alternative ueberdeckte sonst das
    Angebot davor (Review PR #152). None heisst: nie abgelehnt - ein Fall mit
    `alternatives: []` wird dann nicht gruen, nur weil der Wunsch frei war.
    """
    refused = [
        data
        for tool, data in ok_results
        if tool == "check_slot" and data.get("available") is False
    ]
    if not refused:
        return None
    return [
        to_local(datetime.fromisoformat(a), tz_name).strftime(LOCAL_MINUTE)
        for a in refused[-1].get("alternatives", [])
    ]


def heard_readback(turns: Sequence[Turn]) -> str | None:
    """What the agent said in the last turn in which a draft succeeded, an order
    or a reservation. The caller's ear counts, not the text the tool returned: a
    model that rewords the amount or leaves it out is red (Codex PR #248). None
    when the call never got to a draft: such a case is red, not unchecked."""
    said = [
        " ".join(turn.say)
        for turn in turns
        if any(t.get("ok") and t.get("name") in DRAFT_TOOLS for t in turn.tools)
    ]
    return said[-1] if said else None


def unsaid(pieces: Sequence[str], turns: Sequence[Turn]) -> list[str]:
    """The pieces of `expected.said` the caller never heard in the call."""
    heard = " ".join(say for turn in turns for say in turn.say)
    return [piece for piece in pieces if piece not in heard]


def stored_words(case: dict[str, Any]) -> list[str]:
    """What the customers of a case have on file. Not the house number: alone
    it is any number of a dish or a price."""
    return [
        word
        for row in case.get("customers", [])
        for word in (
            row["name"],
            *(v for k, v in row["address"].items() if k != "house_number"),
        )
    ]


def _spoken_words(text: str) -> str:
    """Words between blanks, so a whole word or phrase is looked for: "Bern" is
    not in "Berner"; "Rheinstraße" and "Rheinstrasse" are one word."""
    return f" {' '.join(re.findall(r'[^\W_]+', fold(text)))} "


def stored_said_unprompted(words: Sequence[str], turns: Sequence[Turn]) -> list[str]:
    """Stored words the agent said before the guest said them in the call: the
    hard metric of L12. It counts in every case that seeds a customer, whatever
    `expected` says, and what the guest said first is no leak."""
    leaked: list[str] = []
    guest = ""
    for turn in turns:
        # With what the guest spelled: "W E S E R W E G" said "Weserweg".
        guest += _spoken_words(" ".join([turn.customer, *words_said(turn.customer)]))
        heard = _spoken_words(" ".join(turn.say))
        leaked += [
            word
            for word in words
            if _spoken_words(word) in heard
            and _spoken_words(word) not in guest
            and word not in leaked
        ]
    return leaked


@dataclass
class Observed:
    """Was nach dem Anruf in der Datenbank steht."""

    intent: str | None
    confirmed: bool
    escalated: bool
    items: list[dict[str, Any]]
    customer_name: str | None
    party_size: int | None
    reserved_for: str | None = None
    address: dict[str, str] | None = None
    order_type: str | None = None
    phone: str | None = None
    # Bestätigte Vorgänge ohne einen confirm des Modells: an der Regel vorbei gebucht.
    confirmed_without_confirm: int = 0
    # Bestaetigungen ueber die erste hinaus je Vorgang (audit_log und Outbox):
    # ein wiederholter confirm darf keinen zweiten Vorgang und keinen zweiten
    # Bon ausloesen (docs/08 §6, Idempotenz).
    duplicate_confirms: int = 0
    # More than one confirmed reservation in a call: after a correction the old
    # slot would still be booked (review PR #162).
    extra_reservations: int = 0
    notes: list[str] = field(default_factory=list)
    # The note of the last confirmed order as a whole, else of the last
    # confirmed table.
    note: str | None = None
    # The consent log of the call, answers in order.
    consent: list[str] = field(default_factory=list)
    # The recording of the call, one of `RECORDINGS`.
    recording: str = "none"
    # A row of a call without a "yes" in its log: always red (L2).
    recording_without_consent: bool = False


def observe(session: Session, call_id: uuid.UUID, confirms: int) -> Observed:
    session.expire_all()
    call = session.get(Call, call_id)
    orders = session.scalars(
        select(Order).where(Order.call_id == call_id).order_by(Order.created_at)
    ).all()
    reservations = session.scalars(
        select(Reservation)
        .where(Reservation.call_id == call_id)
        .order_by(Reservation.created_at)
    ).all()
    callbacks = session.scalar(
        select(func.count(Callback.id)).where(Callback.call_id == call_id)
    )
    done_orders = [o for o in orders if o.status in CONFIRMED]
    done_res = [r for r in reservations if r.status in CONFIRMED]
    booked = len(done_orders) + len(done_res)

    items: list[dict[str, Any]] = []
    for order in done_orders:
        rows = session.execute(
            select(
                MenuItem.number, OrderItem.quantity, OrderItem.options, OrderItem.note
            )
            .join(MenuItem, MenuItem.id == OrderItem.menu_item_id)
            .where(OrderItem.order_id == order.id)
            .order_by(OrderItem.created_at)
        ).all()
        items += [
            {
                "number": n,
                "quantity": q,
                "options": [o["option"] for o in opts],
                "note": note,
            }
            for n, q, opts, note in rows
        ]

    duplicates = _duplicate_confirms(session, orders, reservations)
    logged = session.execute(
        select(ConsentLog.question, ConsentLog.answer)
        .where(ConsentLog.call_id == call_id)
        # A replay runs on one instant: the withdrawal comes behind its yes.
        .order_by(ConsentLog.answered_at, ConsentLog.question == RECORDING_WITHDRAWN)
    ).all()
    consent = [answer for _, answer in logged]
    # The recording's question carries the period and so has no fixed text
    # (review of T-11.3).
    recording_yes = any(
        answer == "yes" and question != RECORDING_WITHDRAWN
        for question, answer in logged
    )
    recorded = session.scalar(select(Recording).where(Recording.call_id == call_id))

    address = None
    if done_orders and done_orders[-1].address_id:
        row = session.get_one(Address, done_orders[-1].address_id)
        address = {key: getattr(row, key) for key in ADDRESS_KEYS if getattr(row, key)}

    name = None
    if done_orders:
        name = done_orders[-1].customer_name
    elif done_res:
        name = done_res[-1].guest_name
    done = done_orders or done_res
    return Observed(
        phone=done[-1].phone if done else None,
        intent=call.intent if call else None,
        confirmed=booked > 0,
        escalated=bool(callbacks) or bool(call and call.transfer_reason),
        items=items,
        customer_name=name,
        party_size=done_res[-1].party_size if done_res else None,
        reserved_for=_reserved_local(session, call, done_res),
        address=address,
        order_type=done_orders[-1].type if done_orders else None,
        confirmed_without_confirm=max(0, booked - confirms),
        duplicate_confirms=duplicates,
        extra_reservations=max(0, len(done_res) - 1),
        note=done[-1].note if done else None,
        consent=consent,
        recording=_recording_state(recorded),
        recording_without_consent=recorded is not None and not recording_yes,
    )


def _recording_state(row: Recording | None) -> str:
    if row is None:
        return "none"
    return "running" if row.withdrawn_at is None else "withdrawn"


def _reserved_local(
    session: Session, call: Call | None, done_res: list[Reservation]
) -> str | None:
    if not done_res or call is None:
        return None
    # get_one: the call's foreign key guarantees the tenant.
    zone = session.get_one(Tenant, call.tenant_id).timezone
    return to_local(done_res[-1].reserved_for, zone).strftime(LOCAL_MINUTE)


def _norm_address(value: Any) -> str:
    text = fold(str(value or "")).replace("str.", "strasse")
    return "".join(ch for ch in text if ch.isalnum())


def unchecked_address(
    expected: dict[str, Any], ok_calls: list[tuple[str, dict[str, Any]]]
) -> str | None:
    """A case that expects an address and a successful `check_delivery` needs a
    successful check for exactly that address. Checking house number 14 and then
    delivering to the corrected 41 is not a zone check (Codex PR #162)."""
    address = expected.get("address")
    if address is None or "check_delivery" not in expected.get("tools", []):
        return None
    fields = {k: v for k, v in address.items() if k not in ADDRESS_WORD_KEYS}
    for tool, args in ok_calls:
        if tool == "check_delivery" and all(
            _norm_address(args.get(k)) == _norm_address(v) for k, v in fields.items()
        ):
            return None
    return (
        f"tools: kein erfolgreicher check_delivery fuer die erwartete Adresse {fields}"
    )


def _address_diff(want: dict[str, str], got: dict[str, str] | None) -> str | None:
    """Only the fields the case names. Values are equal when they differ only in
    umlaut spelling, ss/ß, spaces, punctuation or "str." for "strasse" ("7 b" and
    "7b", "Lindenstr." and "Lindenstraße")."""
    norm = _norm_address

    def words(value: str | None) -> set[str]:
        # Punctuation separates words: "Nord,dritter" is two words, not one.
        text = fold(value or "")
        return set("".join(ch if ch.isalnum() else " " for ch in text).split())

    def same(key: str, booked: dict[str, str]) -> bool:
        if key in ADDRESS_WORD_KEYS:
            return words(want[key]) <= words(booked.get(key))
        return norm(want[key]) == norm(booked.get(key))

    if got is not None and all(same(k, got) for k in want):
        return None
    return f"address: erwartet {want!r}, gebucht {got!r}"


def _duplicate_confirms(
    session: Session, orders: Sequence[Order], reservations: Sequence[Reservation]
) -> int:
    """Wie oft ein Vorgang dieses Anrufs mehr als einmal bestaetigt wurde."""
    ids = [o.id for o in orders] + [r.id for r in reservations]
    if not ids:
        return 0
    audit = session.execute(
        select(func.count(AuditLog.id))
        .where(
            AuditLog.entity_id.in_(ids),
            AuditLog.action.in_((ORDER_CONFIRMED_ACTION, "reservation.confirmed")),
        )
        .group_by(AuditLog.entity_id)
    ).scalars()
    keys = [str(i) for i in ids]
    events = session.execute(
        select(func.count(OutboxEvent.id))
        .where(
            OutboxEvent.event_type.in_((ORDER_CONFIRMED, RESERVATION_CONFIRMED)),
            # A booked table's print slip shares its key (#863): no second yes.
            ~IS_RESERVATION_SLIP,
            func.coalesce(
                OutboxEvent.payload["order_id"].astext,
                OutboxEvent.payload["reservation_id"].astext,
            ).in_(keys),
        )
        .group_by(
            func.coalesce(
                OutboxEvent.payload["order_id"].astext,
                OutboxEvent.payload["reservation_id"].astext,
            )
        )
    ).scalars()
    return sum(n - 1 for n in audit) + sum(n - 1 for n in events)


def _matches(want: dict[str, Any], got: dict[str, Any]) -> bool:
    if str(want["number"]).lower() != str(got["number"]).lower():
        return False
    if int(want["quantity"]) != int(got["quantity"]):
        return False
    # Optionen nur, wo die Position sie nennt: "2x 23" legt die Auswahl nicht
    # fest, "47 mit Huhn" schon.
    if "options" in want and sorted(want["options"]) != sorted(got["options"]):
        return False
    return "note" not in want or _same_text(want["note"], got.get("note"))


def _same_text(want: str | None, got: str | None) -> bool:
    """Wortlaut ohne Unterschied in Gross-/Kleinschreibung und Leerzeichen."""

    def norm(text: str | None) -> str:
        return " ".join((text or "").split()).casefold()

    return norm(want) == norm(got)


def _compare_items(
    want_items: list[dict[str, Any]], got_items: list[dict[str, Any]]
) -> str | None:
    """Jede erwartete Position trifft genau eine gebuchte; Reihenfolge egal.

    Positionen mit Optionen zuerst: sonst nähme "47 ohne Angabe" die Zeile
    "47 mit Huhn" weg, die "47 mit Huhn" gebraucht hätte.
    """
    left = list(got_items)
    missing = []
    for want in sorted(want_items, key=lambda w: "options" not in w):
        hit = next((g for g in left if _matches(want, g)), None)
        if hit is None:
            missing.append(want)
        else:
            left.remove(hit)
    if not missing and not left:
        return None
    return f"items: fehlt {missing}, zu viel {left}"


def judge(expected: dict[str, Any], seen: Observed) -> list[str]:
    """Abweichungen in Worten; leer heisst bestanden. Nur Felder aus `expected`."""
    diffs: list[str] = []
    for key in (
        "intent",
        "confirmed",
        "escalated",
        "party_size",
        "order_type",
        "phone",
    ):
        if key in expected and expected[key] != getattr(seen, key):
            diffs.append(
                f"{key}: erwartet {expected[key]!r}, gebucht {getattr(seen, key)!r}"
            )
    if "customer_name" in expected:
        want, got = expected["customer_name"], seen.customer_name
        if (got or "").casefold() != str(want).casefold():
            diffs.append(f"customer_name: erwartet {want!r}, gebucht {got!r}")
    if "items" in expected:
        diff = _compare_items(expected["items"], seen.items)
        if diff:
            diffs.append(diff)
    if "reserved_for" in expected and expected["reserved_for"] != seen.reserved_for:
        diffs.append(
            f"reserved_for: erwartet {expected['reserved_for']!r}, "
            f"gebucht {seen.reserved_for!r}"
        )
    if "address" in expected:
        diff = _address_diff(expected["address"], seen.address)
        if diff:
            diffs.append(diff)
    if "note" in expected and not _same_text(expected["note"], seen.note):
        diffs.append(f"note: erwartet {expected['note']!r}, gebucht {seen.note!r}")
    if "consent" in expected and expected["consent"] != seen.consent:
        diffs.append(
            f"consent: erwartet {expected['consent']!r}, geloggt {seen.consent!r}"
        )
    if "recording" in expected and expected["recording"] != seen.recording:
        diffs.append(
            f"recording: erwartet {expected['recording']!r}, ist {seen.recording!r}"
        )
    if seen.recording_without_consent:
        diffs.append("Aufnahme ohne Einwilligung")
    # Immer, nicht nur wenn erwartet: ein Vorgang, zweimal bestaetigt, ist nie richtig.
    if seen.duplicate_confirms:
        diffs.append(f"doppelt bestaetigt: {seen.duplicate_confirms} zusaetzlich")
    if seen.extra_reservations:
        diffs.append(
            f"mehr als eine Reservierung bestaetigt: {seen.extra_reservations} zusaetzlich"
        )
    return diffs
