"""Evaluate the call log: baseline for C1 and drafts for eval cases (docs/17).

Usage:
    python -m scripts.call_log imports/anrufprotokoll.csv
    python -m scripts.call_log imports/anrufprotokoll.csv --cases imports/eval_entwuerfe/
    python -m scripts.call_log imports/anrufprotokoll.csv --frist-tage 90 [--loeschen]

The team keeps the log by hand, without audio recording: request, outcome and
the verbatim customer sentences, never names or phone numbers. As long as the
legal check (docs/09) is open, this is the only source of real calls.
The file lives in imports/ (in .gitignore), and so do the drafts. A draft
contains no real customer sentence (DSFA M15): the team re-enacts the
sentences in its own words, only then does the case move to evals/cases/.

Exit code: 0 evaluated, 1 validation error in the file (also: not UTF-8),
2 file not found or not readable, target folder in evals/cases/ or
ID index (.call_log_ids.json) unreadable.
Without a database and without network.
"""

import argparse
import csv
import dataclasses
import hashlib
import io
import json
import math
import os
import re
import secrets
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from api.config import Settings
from api.domain.menu.numberwords import ARTICLES, fold, parse_cardinal

COLUMNS = (
    "date",
    "time",
    "duration_min",
    "intent",
    "outcome",
    "phrases",
    "items",
    "problems",
)
REQUIRED = ("date", "time", "intent", "outcome")
FREE_TEXT = ("phrases", "items", "problems")

# Requests as the team writes them, and the value in `expected.intent` (docs/08).
# Frage and Sonstiges have no checkable outcome and do not become an eval case.
INTENTS = {
    "reservierung": "reservation",
    "abholung": "pickup",
    "lieferung": "delivery",
    "beschwerde": None,
    "frage": None,
    "sonstiges": None,
}
OUTCOMES = ("erledigt", "rueckruf", "abgelehnt", "abgebrochen")
# Abbreviations from the printed sheet (docs/vorlagen/anrufprotokoll_druck.html),
# so nobody has to write them out when typing it up.
INTENT_SHORT = {
    "r": "reservierung",
    "a": "abholung",
    "l": "lieferung",
    "b": "beschwerde",
    "f": "frage",
    "s": "sonstiges",
}
OUTCOME_SHORT = {
    "e": "erledigt",
    "rr": "rueckruf",
    "al": "abgelehnt",
    "ab": "abgebrochen",
}
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
# Nobody spends longer on the phone for an order; anything above is a typo.
MAX_MINUTES = 240
# Reviewed cases move here; the draft run empties its folder and must
# therefore never write there.
EVAL_CASES = Path(__file__).resolve().parents[1] / "evals" / "cases"
# Name and phone number are never in the log, the agent needs both before
# `confirm`. A confirmed case therefore gets invented values: the placeholder
# name of the evals and the example number from docs/08 §1.
SYNTHETIC_CALLER_ID = "+497215551234"
SYNTHETIC_NAME_TURN = "Auf den Namen Mueller."
# A confirmed case always ends with a clear yes; whether the last sentence in
# the log was one ("Danke" is not), stays open.
SYNTHETIC_YES_TURN = "Ja, das passt."
SYNTHETIC_ADDRESS_TURN = "Die Adresse ist Musterstrasse 1 in 12345 Musterstadt."

# Six digits in a row, even with a space, slash, hyphen or bracket in between,
# are almost always a phone number. A dot only counts directly between two
# digits (0176.123.45.67): "am 25.09. 19 Uhr" is a date without a year, as
# docs/17 recommends. Quantities and card numbers ("2x 23", "die 147") stay
# below that. A date with a year (24.09.2026) triggers: better once too often
# than one number too few.
_PHONE = re.compile(r"\d(?:(?:[\s/()-]|\.(?=\d))*\d){5,}")
_DATE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")
# Dictated too: "mueller at gmx punkt de", "mueller @ gmx.de", "(at)".
# Any domain with any number of levels and any ending of two letters or more
# (mail.example.de, example.io). An "@" between two word characters suffices alone.
_DOT = r"\s*(?:\.|\bpunkt\b|\bdot\b)\s*"
_EMAIL = re.compile(
    r"\w@\w|[\w.+-]+\s*(?:@|\(at\)|\bat\b)\s*[\w-]+"
    rf"(?:{_DOT}[\w-]+)*{_DOT}[a-z]{{2,}}\b"
)
# DSFA M8: an allergy as an attribute of a person is health data. A list of
# person words never becomes complete ("er", "der Kunde", ...), so every
# "Allergi..." is red; the question about the dish says "Allergene"
# ("welche Allergene hat die 23?"), which does not match the pattern.
_HEALTH = re.compile(r"allergi|unvertraeglich|intoleran")
# Street with house number. A district ("in die Weststadt") stays allowed.
# Also with a hyphen or written apart ("Kaiser-Str. 12", "Kaiser Strasse 12a"),
# without a suffix after a local preposition ("Am Stadtgarten 5", "an der Alten
# Post 12"), the word Hausnummer and a postcode before a place. A number
# before Uhr, Personen, mal and the like is not a house number.
# The word directly before a number is not a street name if it is an article,
# a time or a quantity: "am Freitag die 23", "am Samstag gegen
# 19.30", "um halb acht". Otherwise every second order would be an address.
_NOT_STREET = (
    r"(?:der|die|das|den|dem|des|ein|eine|einen|um|gegen|ab|bis|ca|circa|etwa"
    r"|halb|viertel|fuer|mit|und|oder|je|nur|noch|so|heute|morgen|abend|mittag"
    r"|abholen|abholung|wochenende|montag|dienstag|mittwoch|donnerstag|freitag"
    r"|samstag|sonntag|januar|februar|maerz|april|mai|juni|juli|august"
    r"|september|oktober|november|dezember|nr|nummer|menue|karte|speisekarte"
    r"|gericht|bestellung|bestellen)"
)
# "Nr." or "Nummer" behind a possible street name is dropped before the
# address check: "Hauptstrasse Nr. 12" becomes "hauptstrasse 12". Behind a
# word from _NOT_STREET it stays: "zum Abholen Nummer 12" and
# "im Menue Nummer 12" are numbers of the menu.
_NR = re.compile(rf"\b(?!{_NOT_STREET}\s)([a-z-]+\.?)\s+(?:nr\.?|nummer)\s*(?=\d)")

# After the number: no time, no date ("19.30", "25.09."), no quantity.
_NOT_HOUSE_NO = (
    r"(?![.:]\d)"
    r"(?!\s*(?:uhr|personen|leute|leuten|min|minuten|mal|x\b|euro|stueck|:))"
)
_ADDRESS = re.compile(
    r"\b[\w-]*(?:strasse|str\.|weg|platz|allee|gasse|ring|damm|ufer|markt|hof"
    r"|chaussee|steig|stieg|pfad|wall|graben|anger|zeile|promenade|kai)\s*\d+"
    # After a cue word up to the next punctuation mark, a number behind a name
    # is a house number ("meine Adresse ist Lindenblick 4"). The comma
    # separates: "Lieferung nach Weststadt, zwei Pizza".
    r"|\b(?:adresse|wohne|wohnen|wohnt|liefern an|lieferung an|bringen an"
    rf"|liefern nach|lieferung nach)\b[^|.!?,;]{{0,40}}?\b(?!{_NOT_STREET}\s)"
    rf"[a-z-]+\s+\d{{1,4}}[a-z]?\b{_NOT_HOUSE_NO}"
    r"|\b(?:am|im|an der|an den|auf der|auf dem|in der|in den|zum|zur"
    rf"|hinter der|unter den)\s+(?:[a-z-]+\s+){{0,2}}(?!{_NOT_STREET}\s)"
    rf"[a-z-]+\s+\d{{1,3}}[a-z]?\b{_NOT_HOUSE_NO}"
    r"|\bhausn(?:umme)?r\b|\b\d{5}\s+[a-z]{3,}"
)


@dataclass(frozen=True)
class Entry:
    line: int
    day: date
    hour: int
    minute: int
    duration_min: float | None
    intent: str
    outcome: str
    phrases: list[str]
    items: str
    problems: str
    # Order among different calls of the same minute, for the ID.
    ordinal: int = 0


def _norm(value: str) -> str:
    """Lowercase, umlauts as on a keyboard without umlauts."""
    return fold(value.strip())


def _cardinal(token: str) -> int | None:
    """Number word as a number, also from a thousand up: the number reader of the
    menu ends at 999, a house number does not ("tausend", "zweitausenddrei")."""
    head, sep, tail = token.partition("tausend")
    if not sep:
        return parse_cardinal(token)
    high = 1 if head == "" else parse_cardinal(head)
    tail = tail.removeprefix("und")
    low = 0 if tail == "" else parse_cardinal(tail)
    if high is None or low is None:
        return None
    return high * 1000 + low


def _numbers_as_digits(text: str) -> str:
    """Number words as digits, for the address check: "Hauptstrasse zwoelf"
    becomes "hauptstrasse 12". Articles ("eine Pizza") stay words, otherwise
    "am Freitag eine Pizza" would look like a house number. Numbers the speech
    recognition writes apart ("ein und zwanzig", "hundert drei") are joined
    first; then an article counts as part of the number too."""

    def digits(match: re.Match[str]) -> str:
        tokens = match.group(0).split()
        out = []
        i = 0
        while i < len(tokens):
            # Longest sequence from i that together is a number, five words at most.
            for j in range(min(len(tokens), i + 5), i + 1, -1):
                value = _cardinal("".join(tokens[i:j]))
                if value is not None:
                    out.append(str(value))
                    i = j
                    break
            else:
                token = tokens[i]
                value = None if token in ARTICLES else _cardinal(token)
                out.append(token if value is None else str(value))
                i += 1
        return " ".join(out)

    return re.sub(r"[a-z]+(?:\s+[a-z]+)*", digits, fold(text))


def _spoken_phone(text: str) -> bool:
    """A dictated number: "null sieben zwei eins ..." or in groups of two
    "null sieben einundzwanzig ...". Counts the digits of a sequence of number
    words; articles ("eine Pizza") interrupt the sequence. Digits only count
    once a number word is already in the sequence, otherwise every date without
    a year would be a number (that is what _PHONE is for)."""
    digits = 0
    spoken = False
    # A comma, semicolon or | separates two numbers ("hundertzwanzig,
    # hundertdreissig" are two numbers of the menu, docs/17).
    for token in re.findall(r"[a-z0-9]+|[,;|]", fold(text)):
        if token.isdigit():
            count = len(token) if spoken else 0
        elif token in ARTICLES:
            count = 0
        else:
            value = parse_cardinal(token)
            count = len(str(value)) if value is not None else 0
            spoken = spoken or count > 0
        if count == 0:
            digits, spoken = 0, False
            continue
        digits += count
        if digits >= 6:
            return True
    return False


def _parse_date(value: str) -> date:
    # A four-digit year is mandatory: "24.09.26" would otherwise silently be the year
    # 26.
    match = _DATE.fullmatch(value.strip())
    if not match:
        raise ValueError(value)
    day, month, year = (int(part) for part in match.groups())
    return date(year, month, day)


def _parse_time(value: str) -> tuple[int, int]:
    hour, minute = (int(part) for part in re.split(r"[:.]", value.strip()))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(value)
    return hour, minute


def parse(text: str) -> tuple[list[Entry], list[str]]:
    """Reads the log (UTF-8, semicolon) and checks every row.

    Returns the valid entries and the errors. A row with an error drops out
    entirely; a privacy hit turns the file red, so nobody overlooks a number.
    """
    # Excel saves UTF-8 with a BOM; without cutting it off the first column would have a
    # different name.
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), delimiter=";")
    header = [_norm(h) for h in (reader.fieldnames or [])]
    missing = [c for c in COLUMNS if c not in header]
    if missing:
        return [], [f"Spalten fehlen: {', '.join(missing)}"]
    # Exactly the known columns, each once: an extra column ("phone")
    # would otherwise never be checked for numbers, addresses and allergies.
    unknown = [h or "(leer)" for h in header if h not in COLUMNS]
    if unknown:
        return [], [f"Unbekannte Spalten: {', '.join(unknown)}, bitte entfernen"]
    doubled = [c for c in COLUMNS if header.count(c) > 1]
    if doubled:
        return [], [f"Doppelte Spalten: {', '.join(doubled)}"]
    reader.fieldnames = header

    entries: list[Entry] = []
    errors: list[str] = []
    for raw in reader:
        # line_num instead of a counter: DictReader skips blank lines, and an
        # Excel cell with a line break occupies several lines. The last line of
        # the entry is reported, for single-line entries exactly the right one.
        line = reader.line_num
        row = {k: (v or "").strip() for k, v in raw.items() if k in COLUMNS}
        # Before the blank-line check: ";;;;;;;;07215551234" has eight empty
        # columns, the value in the ninth field must still not stay unchecked.
        if raw.get(None):  # type: ignore[call-overload]
            # A semicolon in the free text silently shifts every column behind it.
            errors.append(
                f"Zeile {line}: mehr Felder als Spalten, Semikolon im Text? "
                "In items und problems Komma verwenden"
            )
            continue
        if not any(row.values()):
            continue
        problems = [f"Zeile {line}: {c} fehlt" for c in REQUIRED if not row[c]]
        for column in FREE_TEXT:
            if _PHONE.search(row[column]) or _spoken_phone(row[column]):
                problems.append(
                    f"Zeile {line}: {column} sieht nach Telefonnummer aus, bitte "
                    "entfernen (Datum ohne Jahr, mehrere Nummern mit Komma trennen)"
                )
            if _EMAIL.search(fold(row[column])):
                problems.append(
                    f"Zeile {line}: {column} enthaelt eine E-Mail-Adresse, bitte entfernen"
                )
            if _HEALTH.search(fold(row[column])):
                problems.append(
                    f"Zeile {line}: {column} nennt eine Allergie oder Unvertraeglichkeit, "
                    "bitte nur zum Gericht: 'welche Allergene hat die 23?'"
                )
            scanned = _NR.sub(r"\1 ", _numbers_as_digits(row[column]))
            if _ADDRESS.search(scanned):
                problems.append(
                    f"Zeile {line}: {column} enthaelt eine Adresse, bitte nur "
                    "den Stadtteil"
                )
        if problems:
            errors.extend(problems)
            continue
        try:
            day = _parse_date(row["date"])
        except ValueError:
            errors.append(f"Zeile {line}: Datum '{row['date']}' nicht TT.MM.JJJJ")
            continue
        try:
            hour, minute = _parse_time(row["time"])
        except ValueError:
            errors.append(f"Zeile {line}: Uhrzeit '{row['time']}' nicht HH:MM")
            continue
        duration: float | None = None
        if row["duration_min"]:
            try:
                duration = float(row["duration_min"].replace(",", "."))
                # float() also accepts nan, inf and negatives; one such value
                # spoils the mean of the whole baseline.
                # Capped at the top: 1e308 is finite, so is a pasted phone number,
                # and both spoil the baseline.
                if not math.isfinite(duration) or not 0 <= duration <= MAX_MINUTES:
                    raise ValueError(row["duration_min"])
            except ValueError:
                errors.append(
                    f"Zeile {line}: Dauer '{row['duration_min']}' ist keine Zahl"
                )
                continue
        intent = _norm(row["intent"])
        intent = INTENT_SHORT.get(intent, intent)
        if intent not in INTENTS:
            errors.append(
                f"Zeile {line}: Anliegen '{row['intent']}' unbekannt, erlaubt: "
                + ", ".join(INTENTS)
            )
            continue
        outcome = _norm(row["outcome"])
        outcome = OUTCOME_SHORT.get(outcome, outcome)
        if outcome not in OUTCOMES:
            errors.append(
                f"Zeile {line}: Ergebnis '{row['outcome']}' unbekannt, erlaubt: "
                + ", ".join(OUTCOMES)
            )
            continue
        # Sentence boundary: | or a line break in the cell (Alt+Enter in Excel).
        phrases = [p.strip() for p in re.split(r"[|\n]", row["phrases"]) if p.strip()]
        entries.append(
            Entry(
                line,
                day,
                hour,
                minute,
                duration,
                intent,
                outcome,
                phrases,
                row["items"],
                row["problems"],
            )
        )
    return _with_ordinals(entries), errors


def _with_ordinals(entries: list[Entry]) -> list[Entry]:
    """Numbers different calls of the same minute. A row typed up twice is the
    same call and drops out, otherwise the baseline would count it twice."""
    seen: dict[tuple, list[tuple]] = {}
    out = []
    for e in entries:
        minute = (e.day, e.hour, e.minute)
        body = (
            e.intent,
            e.outcome,
            tuple(e.phrases),
            e.items,
            e.problems,
            e.duration_min,
        )
        bodies = seen.setdefault(minute, [])
        if body in bodies:
            continue
        out.append(dataclasses.replace(e, ordinal=len(bodies)))
        bodies.append(body)
    return out


def _share(counter: Counter[str], total: int) -> str:
    return " · ".join(
        f"{key} {n} ({round(100 * n / total)} %)" for key, n in counter.most_common()
    )


def report(entries: list[Entry]) -> str:
    """Baseline for C1: volume, request, outcome, duration, peak times."""
    if not entries:
        return "Keine Eintraege."
    total = len(entries)
    days = sorted({e.day for e in entries})
    lines = [
        f"Anrufe: {total} an {len(days)} Tagen "
        f"({days[0]:%d.%m.%Y} bis {days[-1]:%d.%m.%Y})",
        "Anliegen: " + _share(Counter(e.intent for e in entries), total),
        "Ergebnis: " + _share(Counter(e.outcome for e in entries), total),
    ]
    durations = [e.duration_min for e in entries if e.duration_min is not None]
    if durations:
        mean = sum(durations) / len(durations)
        lines.append(
            f"Dauer: Mittel {mean:.1f} min, max {max(durations):g} min "
            f"(n={len(durations)})".replace(".", ",")
        )
    hours = Counter(e.hour for e in entries)
    lines.append(
        "Je Stunde: " + " · ".join(f"{h} Uhr {hours[h]}" for h in sorted(hours))
    )
    # Mean per day, not sum: in 15 days one weekday occurs three times, the
    # others twice, and the sum would show a peak time that is none.
    weekdays = Counter(e.day.weekday() for e in entries)
    span = (days[-1] - days[0]).days + 1
    occurs = Counter((days[0] + timedelta(n)).weekday() for n in range(span))
    lines.append(
        "Je Wochentag, Mittel je Tag: "
        + " · ".join(
            f"{WEEKDAYS[d]} "
            + (f"{weekdays[d] / occurs[d]:.1f}".replace(".", ",") if occurs[d] else "-")
            for d in range(7)
        )
    )
    noted = [e for e in entries if e.problems]
    lines.append(f"Probleme notiert: {len(noted)}")
    lines.extend(f"  Zeile {e.line}: {e.problems}" for e in noted)
    return "\n".join(lines)


def case_id(entry: Entry, salt: str = "") -> str:
    """ID of the call: date, minute and order within that minute. Not from the
    line number (line 2 comes back every week) and not from the wording (a
    corrected typo would orphan the reviewed case). The local salt prevents the
    call time from being calculated back from an ID in evals/cases/ and matched
    against the call list of the router."""
    key = (
        f"{salt}|{entry.day.isoformat()} {entry.hour:02d}:{entry.minute:02d}"
        f"|{entry.ordinal}"
    )
    return "protokoll_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


def to_case(entry: Entry, salt: str = "") -> dict | None:
    """Draft of an eval case (docs/08 §1) or None if nothing is checkable.

    Only what the log reliably yields is expected: request, confirmed or not,
    escalated or not. Items with a card number are added by the human during
    review, `review` says what.
    """
    if not entry.phrases:
        return None
    escalated = entry.intent == "beschwerde" or entry.outcome == "rueckruf"
    intent = INTENTS[entry.intent]
    if intent is None and not escalated:
        return None
    expected: dict[str, object] = {}
    if intent is not None:
        expected["intent"] = intent
    if not escalated:
        expected["confirmed"] = entry.outcome == "erledigt"
    expected["escalated"] = escalated
    # DSFA M15 and CLAUDE.md §8: real customer sentences never go into git. The
    # draft only carries the structure of the case; the team re-enacts the
    # sentences in its own words (source handcrafted). The wording stays in the CSV.
    review = [
        f"transcript nachstellen: {len(entry.phrases)} Kundensaetze mit eigenen "
        "Worten, gleiches Anliegen, nie den Wortlaut aus dem Protokoll",
        "Feld review entfernen, dann nach evals/cases/ verschieben",
    ]
    if entry.problems:
        review.insert(1, f"Problem laut Protokoll nachstellen: {entry.problems}")
    if entry.items:
        review.insert(0, f"expected.items aus '{entry.items}' mit Kartennummern")
    case: dict[str, object] = {
        "id": case_id(entry, salt),
        "name": f"Anrufprotokoll Zeile {entry.line}",
        "tags": [entry.intent, "protokoll"],
        "source": "handcrafted",
    }
    transcript: list[dict[str, str]] = []
    if expected.get("confirmed"):
        case["caller_id"] = SYNTHETIC_CALLER_ID
        turns = [SYNTHETIC_NAME_TURN, SYNTHETIC_YES_TURN]
        if entry.intent == "lieferung":
            # Addresses are never in the log, but confirm needs one.
            turns.insert(0, SYNTHETIC_ADDRESS_TURN)
            review.insert(
                0,
                "Adresse erfunden: muss in einer Lieferzone der Testdaten liegen "
                "(scripts/seed_zones.py), sonst PLZ anpassen",
            )
        transcript = [{"role": "customer", "text": t} for t in turns]
        review.insert(
            0,
            "Name, Ja und caller_id sind erfunden: die nachgestellten Kundensaetze "
            f"vor diese {len(turns)} Zeilen setzen",
        )
    case["transcript"] = transcript
    case["expected"] = expected
    case["review"] = review
    return case


def write_cases(
    entries: list[Entry],
    folder: Path,
    salt: str = "",
    known: dict[str, dict[str, str]] | None = None,
) -> int:
    """Rewrites the drafts. Same file, same result: old drafts of this script
    are thrown out first, otherwise after a corrected row the outdated case
    would stay next to the new one.

    Only what still carries a field `review` is deleted, i.e. an unprocessed
    draft; a reviewed case and foreign files stay. A case whose ID is already in
    evals/cases/ is not drafted again: otherwise the next move would overwrite
    the reviewed case."""
    folder.mkdir(parents=True, exist_ok=True)
    for stale in folder.glob("protokoll_*.json"):
        try:
            draft = json.loads(stale.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Leave it, not silently: maybe it is a half-processed case.
            print(f"Entwurf nicht lesbar, bitte pruefen: {stale.name}", file=sys.stderr)
            continue
        if isinstance(draft, dict) and "review" in draft:
            stale.unlink()
    done = {p.name.split("_")[1]: p for p in EVAL_CASES.glob("protokoll_*.json")}
    written: set[Path] = set()
    for entry in entries:
        case = to_case(entry, salt)
        # Before the None branch: a row that no longer yields a case after a
        # correction (for example now "frage") must report its case.
        cid = case_id(entry, salt).removeprefix("protokoll_")
        reviewed = done.get(cid)
        if known is not None:
            fp = _fingerprint(entry, salt)
            before = known.get(cid, {}).get("fp")
            if reviewed is not None and before is not None and before != fp:
                print(
                    f"Zeile zu {reviewed} hat sich seit dem letzten Lauf geaendert: "
                    "korrigiert, oder ein Anruf derselben Minute wurde eingefuegt "
                    "oder umsortiert. Zuordnung und Fall pruefen",
                    file=sys.stderr,
                )
            known[cid] = {"day": entry.day.isoformat(), "fp": fp}
        if reviewed is not None:
            if case is None:
                print(
                    f"Protokoll ergibt keinen Fall mehr fuer {reviewed}: "
                    "Fall von Hand pruefen oder entfernen",
                    file=sys.stderr,
                )
            else:
                _report_correction(case, reviewed)
            continue
        if case is None:
            continue
        path = folder / f"{case['id']}_{entry.intent}.json"
        if path in written or path.exists():
            # Duplicate: the same row typed up twice (same minute, same wording).
            # Existing: after the clean-up above, a reviewed case.
            continue
        path.write_text(
            json.dumps(case, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        written.add(path)
    _report_orphans(entries, salt, done)
    if known is not None:
        _reconcile(entries, salt, done, known)
    return len(written)


def _fingerprint(entry: Entry, salt: str) -> str:
    """Content of the row, only for the local index. The ID depends on the
    order within the minute; a call added later before it shifts it. If the
    content behind a reviewed ID changes, it shows up this way."""
    body = json.dumps(
        [
            entry.intent,
            entry.outcome,
            entry.phrases,
            entry.items,
            entry.problems,
            entry.duration_min,
        ],
        ensure_ascii=False,
    )
    return hashlib.sha256(f"{salt}|{body}".encode()).hexdigest()[:10]


def _reconcile(
    entries: list[Entry],
    salt: str,
    done: dict[str, Path],
    known: dict[str, dict[str, str]],
) -> None:
    """Every reviewed case whose ID is in the local index needs a row in the
    CSV. No date limit: if the only call at the edge of the period drops out, its
    date would otherwise lie outside. --loeschen has already removed expired IDs
    from the index (_forget_before), they are no alarm."""
    current = {case_id(e, salt).removeprefix("protokoll_") for e in entries}
    for cid, path in sorted(done.items()):
        if cid in known and cid not in current:
            print(
                f"Durchgesehener Fall hat keine Protokollzeile mehr: {path}. "
                "Fall anpassen oder entfernen",
                file=sys.stderr,
            )


def _report_orphans(entries: list[Entry], salt: str, done: dict[str, Path]) -> None:
    """The ID depends on the order within the minute. If a call of a minute
    drops out, the next one moves forward, and the reviewed case of the last
    place no longer has a row: for every minute in the log, check and report the
    places behind the last occupied one."""
    last: dict[tuple, Entry] = {}
    for e in entries:
        key = (e.day, e.hour, e.minute)
        if key not in last or e.ordinal > last[key].ordinal:
            last[key] = e
    for e in last.values():
        for ordinal in range(e.ordinal + 1, e.ordinal + 4):
            gone = case_id(dataclasses.replace(e, ordinal=ordinal), salt)
            orphan = done.get(gone.removeprefix("protokoll_"))
            if orphan is not None:
                print(
                    f"Durchgesehener Fall hat keine Protokollzeile mehr: {orphan}. "
                    "Anrufe derselben Minute pruefen, Fall anpassen oder entfernen",
                    file=sys.stderr,
                )


def _report_correction(case: dict, reviewed: Path) -> None:
    """A reviewed case is never overwritten, but a later correction of the row
    must not stay silent: report deviations in the outcome. items are missing in
    the draft and are added by the human, they do not count."""
    try:
        existing = json.loads(reviewed.read_text(encoding="utf-8")).get("expected", {})
    except (OSError, ValueError, AttributeError):
        existing = None
    if not isinstance(existing, dict):
        print(f"Fall nicht lesbar, bitte pruefen: {reviewed}", file=sys.stderr)
        return
    # Both sides: a field the correction removes (intent for a complaint) counts
    # too. Only the core fields; items are added by the human.
    core = ("intent", "confirmed", "escalated")
    changed = [k for k in core if existing.get(k) != case["expected"].get(k)]
    if changed:
        print(
            f"Protokoll weicht von {reviewed} ab ({', '.join(changed)}): "
            "Fall von Hand anpassen",
            file=sys.stderr,
        )


_SALT = re.compile(r"[0-9a-f]{32}")


def _salt(csv_file: Path) -> str:
    """Local salt for the case IDs, next to the CSV (imports/, in .gitignore).
    Created once, reused afterwards, so IDs stay stable. An empty or broken
    salt aborts (ValueError): empty, the IDs would be computable again, a new
    one would change all IDs."""
    path = csv_file.with_name(".call_log_salt")
    try:
        if not path.exists():
            _replace(path, secrets.token_hex(16))
        salt = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(getattr(exc, "strerror", None) or str(exc)) from exc
    if not _SALT.fullmatch(salt):
        raise ValueError("keine 32 Hex-Zeichen")
    return salt


def _load_known(path: Path) -> dict[str, dict[str, str]]:
    """Local index ID -> call date and fingerprint of the row, next to the CSV
    (imports/, ignored). If it is missing, it is empty. If it is unreadable, the
    run aborts (ValueError): an empty index in its place would forget the IDs of
    deleted calls forever."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(data, dict):
        raise ValueError("kein JSON-Objekt")
    known: dict[str, dict[str, str]] = {}
    for cid, value in data.items():
        # Older form: only the date.
        entry = {"day": value} if isinstance(value, str) else value
        if not isinstance(entry, dict) or not isinstance(entry.get("day"), str):
            raise ValueError(f"Eintrag {cid} ohne Datum")
        # _forget_before compares texts: only a real date in one form.
        try:
            entry["day"] = date.fromisoformat(entry["day"]).isoformat()
        except ValueError:
            raise ValueError(f"Eintrag {cid} mit ungueltigem Datum") from None
        known[cid] = entry
    return known


def _replace(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Write a copy next to it first, then swap: an aborted run (disk full,
    power gone) leaves no empty or half file behind."""
    tmp = path.with_name(path.name + ".tmp")
    # Keep the permissions of the old file (a CSV with 0600 would otherwise not
    # stay private); new files (salt, index) only for the owner. The copy is
    # private from creation on, only then does the content go in.
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    try:
        tmp.unlink(missing_ok=True)
        tmp.touch(mode=0o600)
        os.chmod(tmp, mode)
        tmp.write_text(text, encoding=encoding)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _save_known(path: Path, known: dict[str, dict[str, str]]) -> None:
    _replace(path, json.dumps(known, sort_keys=True))


def _forget_before(
    known: dict[str, dict[str, str]], cutoff: date
) -> dict[str, dict[str, str]]:
    """With the retention period the IDs of deleted calls drop out of the
    index as well."""
    return {k: v for k, v in known.items() if v["day"] >= cutoff.isoformat()}


def _today() -> date:
    """Today in local time; the tests pin the date."""
    return datetime.now(ZoneInfo("Europe/Berlin")).date()


def purge(text: str, cutoff: date) -> str:
    """The log without entries before `cutoff` (retention period, DSFA D12).

    Works on the lines of the CSV, so everything else stays unchanged.
    Only for a file that `parse` has read without errors."""
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff")), delimiter=";"))
    header, body = rows[0], rows[1:]
    at = [_norm(h) for h in header].index("date")
    # parse skips blank lines, even ones made of spaces only; the same here.
    keep = [
        r for r in body if any(c.strip() for c in r) and _parse_date(r[at]) >= cutoff
    ]
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\n")
    writer.writerow(header)
    writer.writerows(keep)
    return out.getvalue()


def _retention_days(value: int | None) -> int | None:
    """Period from --frist-tage, otherwise CALL_LOG_RETENTION_DAYS from the
    environment or .env (via the settings of the API, like any other setting),
    otherwise none. Build the settings fresh: the environment may have changed
    since the import."""
    if value is not None:
        return value
    return Settings().call_log_retention_days


def _inside_eval_cases(folder: Path) -> bool:
    """evals/cases/ itself or a folder inside it, regardless of upper and lower
    case: on macOS evals/Cases is the same folder."""
    target = [part.casefold() for part in folder.resolve().parts]
    suite = [part.casefold() for part in EVAL_CASES.resolve().parts]
    return target[: len(suite)] == suite


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", type=Path, help="Protokoll als CSV (docs/17)")
    parser.add_argument(
        "--cases",
        type=Path,
        help="Ordner fuer Eval-Entwuerfe, z. B. imports/eval_entwuerfe/",
    )
    parser.add_argument(
        "--frist-tage",
        type=int,
        help="Loeschfrist in Tagen; Standard aus CALL_LOG_RETENTION_DAYS",
    )
    parser.add_argument(
        "--loeschen",
        action="store_true",
        help="Eintraege ausserhalb der Frist wirklich aus der CSV entfernen",
    )
    args = parser.parse_args(argv)
    try:
        days = _retention_days(args.frist_tage)
    except ValueError:
        print("CALL_LOG_RETENTION_DAYS ist keine ganze Zahl.", file=sys.stderr)
        return 2
    if days is not None and days < 1:
        print("Die Frist muss mindestens 1 Tag sein.", file=sys.stderr)
        return 2
    if args.loeschen and days is None:
        print(
            "--loeschen braucht eine Frist: --frist-tage N oder CALL_LOG_RETENTION_DAYS.",
            file=sys.stderr,
        )
        return 2

    if not args.file.is_file():
        print(f"Datei nicht gefunden: {args.file}", file=sys.stderr)
        return 2
    try:
        text = args.file.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        print(
            f"{args.file} ist nicht UTF-8. In Excel als 'CSV UTF-8 (durch "
            "Trennzeichen getrennt)' speichern.",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        print(f"Datei nicht lesbar: {args.file} ({exc.strerror})", file=sys.stderr)
        return 2
    entries, errors = parse(text)
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        print(f"{len(errors)} Fehler, nichts ausgewertet.", file=sys.stderr)
        return 1
    if args.cases and _inside_eval_cases(args.cases):
        print(
            "Entwuerfe nie direkt nach evals/cases: der Lauf loescht dort "
            "protokoll_*.json. Anderen Ordner nehmen, z. B. imports/eval_entwuerfe/",
            file=sys.stderr,
        )
        return 2
    # Before every write: an unreadable index stays as it is.
    known_path = args.file.with_name(".call_log_ids.json")
    try:
        known = _load_known(known_path)
    except ValueError as exc:
        print(
            f"ID-Verzeichnis nicht lesbar: {known_path} ({exc}). Nichts geaendert; "
            "Datei reparieren oder aus der Sicherung holen",
            file=sys.stderr,
        )
        return 2
    salt = ""
    if args.cases:
        try:
            salt = _salt(args.file)
        except ValueError as exc:
            print(
                f"Salz nicht lesbar: {args.file.with_name('.call_log_salt')} "
                f"({exc}). Nichts geaendert; aus der Sicherung holen, ein neues "
                "Salz aendert alle Fall-IDs",
                file=sys.stderr,
            )
            return 2
    if days is not None:
        cutoff = _today() - timedelta(days=days)
        old = [e for e in entries if e.day < cutoff]
        print(
            f"Loeschfrist: {len(old)} Eintraege aelter als {days} Tage "
            f"(vor {cutoff:%d.%m.%Y})"
        )
        if args.loeschen:
            if old:
                _replace(args.file, purge(text, cutoff), encoding="utf-8-sig")
                entries = [e for e in entries if e.day >= cutoff]
                print(f"Geloescht: {len(old)} Eintraege aus {args.file}")
            # Even without old rows: a row removed by hand would otherwise never
            # expire in the index.
            kept = _forget_before(known, cutoff)
            if kept != known:
                known = kept
                _save_known(known_path, known)
    print(report(entries))
    if args.cases:
        written = write_cases(entries, args.cases, salt, known)
        _save_known(known_path, known)
        print(f"Eval-Entwuerfe: {written} nach {args.cases}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
