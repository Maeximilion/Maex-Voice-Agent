"""Der Vorlesetext, deterministisch aus dem Entwurf. Der Agent liest ihn wörtlich vor."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from api.domain.menu.numberwords import spoken_card
from api.domain.menu.wishes import names_a_removal
from api.domain.reservations.spoken import COUNTS
from api.models import Address, Order

SAME_ADDRESS = "an dieselbe Adresse wie beim letzten Mal"
# Every read-back ends asking for the guest's confirmation (Maxi, #1120 (d),
# 2026-12-11: "ja", "passt" or "jup" books it).
CONFIRM_QUESTION = "Passt das so?"
# The time an order's read-back states before its question (#678).
_STATED_TIME = re.compile(
    r"(?:^|[.!?] )(?:Es|Das Ganze) dauert so ungefähr \d+ Minuten\."
    r"(?: Passt das so\?)?$"
)


@dataclass(frozen=True)
class SpokenLine:
    """Was von einer Position vorgelesen wird.

    Nummer und Name sind der Stand der Karte beim Anlegen, nicht der aktuelle:
    ein Replay nach einem Import sagt dasselbe Gericht (Codex PR #124).
    """

    number: str
    name: str
    quantity: int
    options: list[dict[str, Any]]
    note: str | None


def readback(
    order: Order,
    lines: Sequence[SpokenLine],
    address: Address | None = None,
    name_heard: bool = True,
) -> str:
    """Bezug für "so ungefähr N Minuten" ist der Anlagezeitpunkt, nicht die Uhr:
    derselbe Schlüssel liefert denselben Satz.

    A delivery names the total with its fee before the yes (N2, distance
    contract). `address` is the one the guest said in this call. None on a
    delivery means a stored one, and `name_heard` False a stored name: neither
    is said aloud, the guest only hears the question (L12)."""
    satz = " ".join(spoken_line(line) for line in lines)
    if order.note:
        # The note of the whole order after its dishes (D24), repeated like
        # the note of a line, and named as the guest's: "keine Erdnüsse" is
        # heard as the wish it is, never as a fact about a dish (#798).
        satz += f" Ihr Hinweis für die ganze Bestellung: {order.note}."
    satz += f" Macht {spoken_euro(order.total_cents)}"
    if order.delivery_fee_cents:
        satz += f" inklusive {spoken_euro(order.delivery_fee_cents)} Liefergebühr"
    if order.type == "delivery":
        where = _spoken_address(address) if address else SAME_ADDRESS
        satz += f", Lieferung {where}"
    else:
        # The time no longer says "abholbereit": the way is named (#678 review).
        satz += ", zur Abholung"
    if name_heard:
        satz += f", auf den Namen {order.customer_name}"
    if order.ready_at is None:
        return f"{satz}. {CONFIRM_QUESTION}"
    # Abrunden: ready_at ist aufgerundet, die Differenz liegt in
    # [Wartezeit, Wartezeit + 1 Minute) und ergibt so genau die Wartezeit.
    minutes = int((order.ready_at - order.created_at).total_seconds() // 60)
    # The time comes before the question (Maxi, #678, 23.11.2026; the question
    # behind it since #1120 (d)): an "okay" to it is still the yes
    # (`consent.answers_the_read_back`), an objection ("So lange?") comes before
    # anything is booked.
    whole = "Das Ganze dauert" if order.type == "delivery" else "Es dauert"
    return satz + f". {whole} so ungefähr {minutes} Minuten. {CONFIRM_QUESTION}"


def states_the_time(readback: str) -> bool:
    """Does the read-back state an order's time at its end, with or without the
    question behind it (a draft read back before #1120 (d) had none)?"""
    return _STATED_TIME.search(readback.rstrip()) is not None


def _spoken_address(address: Address) -> str:
    """With the postal code: it decided the fee. "die Adresse" holds for every
    street name ("Am Markt 3")."""
    text = (
        f"an die Adresse {address.street} {address.house_number}, "
        f"{address.postal_code} {address.city}"
    )
    return f"{text}, {address.floor_note}" if address.floor_note else text


def spoken_line(line: SpokenLine) -> str:
    text = (
        f"{spoken_times(line.quantity).capitalize()} Nummer {spoken_card(line.number)} "
        f"{line.name}"
    )
    names = [o["option"] for o in line.options]
    added = [name for name in names if not names_a_removal(name)]
    if added:
        text += " mit " + " und ".join(added)
    # The register's deductions ("Ohne Fleisch") are read back as they are.
    for name in names:
        if names_a_removal(name):
            text += f", {name}"
    if line.note:
        # The guest's note, named as theirs (#798).
        text += f", Ihr Hinweis: {line.note}"
    return text + "."


def spoken_times(n: int) -> str:
    """1 → "einmal", 2 → "zweimal". Über zwölf als Ziffer, das liest die Stimme sauber."""
    if n == 1:
        return "einmal"
    word = COUNTS.get(n)
    return f"{word}mal" if word else f"{n} mal"


def spoken_euro(cents: int) -> str:
    """1730 → "17 Euro 30", 700 → "7 Euro", 50 → "50 Cent".

    Two plain numbers and no decimal comma: a voice that does not know prices
    reads "17,30 Euro" as "siebzehn Komma drei null Euro" (eval abholung_0076).
    Single cents behind euros carry their unit, "17 Euro 5 Cent": a bare "5"
    is easily taken for "50" on the phone.
    """
    euros, rest = divmod(cents, 100)
    if rest == 0:
        return f"{_count(euros)} Euro"
    if euros == 0:
        return f"{_count(rest)} Cent"
    if rest >= 10:
        return f"{_count(euros)} Euro {rest}"
    return f"{_count(euros)} Euro {_count(rest)} Cent"


def _count(n: int) -> str:
    """A lone 1 as a word: the test-phase voice reads "1 Euro" as "eins Euro"."""
    return "ein" if n == 1 else str(n)
