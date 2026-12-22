"""Kitchen ticket as ESC/POS bytes for Epson receipt printers (tested against the TM-T20II command set).

Standard library only: the bridge runs on a machine in the restaurant, where
nothing but Python should be needed.

Content following data minimization: pickup code, time, name, items with
options and note, total. No phone number - the kitchen does not need it.
"""

import textwrap
import unicodedata
from datetime import UTC, datetime
from typing import Any

ESC = b"\x1b"
GS = b"\x1d"

INIT = ESC + b"@"
# Character table PC858: umlauts, sharp S and euro.
CODEPAGE = ESC + b"t\x13"
ENCODING = "cp858"
BOLD_ON, BOLD_OFF = ESC + b"E\x01", ESC + b"E\x00"
BIG_ON, BIG_OFF = ESC + b"!\x30", ESC + b"!\x00"  # double height and width
INVERT_ON, INVERT_OFF = GS + b"B\x01", GS + b"B\x00"
FEED = ESC + b"d\x04"
CUT = GS + b"V\x42\x00"  # feed and partial cut

# 80 mm paper, font A: 48 characters per line.
DEFAULT_WIDTH = 48

TYPES = {"pickup": "ABHOLUNG", "delivery": "LIEFERUNG"}
REASONS = {
    "wrong_item": "falsches Gericht",
    "wrong_quantity": "falsche Menge",
    "wrong_address": "falsche Adresse",
    "other": "sonstiges",
}


def printable(text: str) -> str:
    """Map to PC858. What the table does not know loses its accents.

    "Phở Bò" becomes "Pho Bo" instead of "Ph? B?": the kitchen should be able to
    read the name. Umlauts stay, PC858 knows them.
    """
    out = []
    for char in text:
        try:
            char.encode(ENCODING)
            out.append(char)
            continue
        except UnicodeEncodeError:
            pass
        base = "".join(
            c
            for c in unicodedata.normalize("NFKD", char)
            if not unicodedata.combining(c)
        )
        try:
            base.encode(ENCODING)
            out.append(base)
        except UnicodeEncodeError:
            out.append("?")
    return "".join(out)


def _line(text: str) -> bytes:
    return printable(text).encode(ENCODING) + b"\n"


def _wrapped(text: str, width: int, indent: str = "") -> bytes:
    lines = textwrap.wrap(
        text, width=width, initial_indent=indent, subsequent_indent=indent + "  "
    ) or [indent]
    return b"".join(_line(line) for line in lines)


def _euro(cents: int | None) -> str:
    cents = cents or 0
    return f"{cents // 100},{cents % 100:02d} EUR"


def local_now() -> datetime:
    """Now in the local time of the machine in the restaurant (it is right there without time zone data)."""
    return datetime.now(UTC).astimezone()


def _clock(iso: str | None) -> str | None:
    if not iso:
        return None
    # Local time of the machine in the restaurant: also on Windows without time zone
    # data.
    return datetime.fromisoformat(iso).astimezone().strftime("%H:%M")


def _option(option: Any) -> str:
    if isinstance(option, dict):
        return str(option.get("option") or option.get("name") or "")
    return str(option)


def render(
    ticket: dict[str, Any],
    width: int = DEFAULT_WIDTH,
    printed_at: datetime | None = None,
) -> bytes:
    """A hand-entry slip from the event `order.confirmed` (docs/04 §confirm).

    Not a kitchen ticket and not a receipt: the till prints receipt and kitchen
    ticket (TSE, D2, docs/02 §2a). The slip lies at the main receipt printer
    until someone has typed the order into the till, which is why that is at the
    very top.
    """
    out = [INIT, CODEPAGE]
    # Reset large and inverted before the line ends: otherwise the control
    # characters are at the start of the next line.
    banner = printable(" NICHT IN KASSE ").encode(ENCODING)
    out += [BIG_ON, INVERT_ON, banner, INVERT_OFF, BIG_OFF, b"\n"]
    out.append(_line("Bitte in die Kasse eingeben."))
    reason = ticket.get("correction_reason")
    if reason:
        out += [BIG_ON, INVERT_ON, _line(" KORREKTUR "), INVERT_OFF, BIG_OFF]
        out.append(_line(f"Grund: {REASONS.get(reason, reason)}"))
        out.append(_line("Ersetzt den vorigen Bon dieser Bestellung."))
    kind = TYPES.get(ticket.get("type") or "", str(ticket.get("type") or "").upper())
    code = ticket.get("pickup_code") or ""
    out += [BIG_ON, _wrapped(f"{kind} {code}".strip(), width // 2), BIG_OFF]
    # The server supplies the times in the tenant's local time; only
    # without them (test ticket) does the bridge use the clock of its machine.
    ready = ticket.get("ready_time") or _clock(ticket.get("ready_at"))
    if ready:
        out += [BOLD_ON, _line(f"Fertig um {ready}"), BOLD_OFF]
    if ticket.get("customer_name"):
        out.append(_wrapped(f"Name: {ticket['customer_name']}", width))
    out.append(_line("-" * width))
    for item in ticket.get("items") or []:
        label = f"{item.get('quantity', 1)}x {item.get('number') or ''} {item.get('name') or ''}"
        out += [BOLD_ON, _wrapped(" ".join(label.split()), width), BOLD_OFF]
        for option in item.get("options") or []:
            text = _option(option)
            if text:
                out.append(_wrapped(f"+ {text}", width, indent="   "))
        if item.get("note"):
            # Notes (such as an allergy) in bold: the kitchen must not overlook them.
            out += [
                BOLD_ON,
                _wrapped(f"! {item['note']}", width, indent="   "),
                BOLD_OFF,
            ]
    out.append(_line("-" * width))
    out.append(_line(f"Summe {_euro(ticket.get('total_cents'))}".rjust(width)))
    stamp = ticket.get("print_time") or (printed_at or local_now()).strftime("%H:%M")
    revision = int(ticket.get("revision") or 0)
    footer = f"Gedruckt {stamp}" + (f" - Stand {revision}" if revision else "")
    out.append(_line(footer))
    out += [FEED, CUT]
    return b"".join(out)
