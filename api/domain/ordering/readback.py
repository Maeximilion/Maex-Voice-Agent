"""The read-back text, deterministic from the draft. The agent reads it out verbatim."""

from collections.abc import Sequence
from dataclasses import dataclass

from api.domain.reservations.spoken import COUNTS
from api.models import Order


@dataclass(frozen=True)
class SpokenLine:
    """What is read out of an item.

    Number and name are the state of the menu at creation, not the current one:
    a replay after an import says the same dish (Codex PR #124).
    """

    number: str
    name: str
    quantity: int
    options: list[dict]
    note: str | None


def readback(order: Order, lines: Sequence[SpokenLine]) -> str:
    """The reference for "in etwa N Minuten" is the creation time, not the clock:
    the same key yields the same sentence."""
    satz = " ".join(_spoken_line(line) for line in lines)
    satz += f" Macht {spoken_euro(order.total_cents)}"
    if order.ready_at is not None:
        # Round down: ready_at is rounded up, the difference lies in
        # [wait time, wait time + 1 minute) and thus yields exactly the wait time.
        minutes = int((order.ready_at - order.created_at).total_seconds() // 60)
        satz += f", abholbereit in etwa {minutes} Minuten"
    return satz + f", auf den Namen {order.customer_name}. Passt das so?"


def _spoken_line(line: SpokenLine) -> str:
    text = (
        f"{spoken_times(line.quantity).capitalize()} Nummer {line.number} {line.name}"
    )
    if line.options:
        text += " mit " + " und ".join(o["option"] for o in line.options)
    if line.note:
        text += f", {line.note}"
    return text + "."


def spoken_times(n: int) -> str:
    """1 → "einmal", 2 → "zweimal". Above twelve as digits, the voice reads that cleanly."""
    if n == 1:
        return "einmal"
    word = COUNTS.get(n)
    return f"{word}mal" if word else f"{n} mal"


def spoken_euro(cents: int) -> str:
    """1730 → "17,30 Euro", 700 → "7 Euro"."""
    euros, rest = divmod(cents, 100)
    return f"{euros} Euro" if rest == 0 else f"{euros},{rest:02d} Euro"
