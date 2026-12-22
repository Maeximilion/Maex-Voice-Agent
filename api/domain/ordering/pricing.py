"""Total from items and options. Integer cents, nothing else (CLAUDE.md §8).

The flat fee for delivery is added with T-6.5.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from api.models import MenuItem


@dataclass(frozen=True)
class Line:
    """One checked item. `options` in the shape of order_items.options."""

    item: MenuItem
    quantity: int
    options: list[dict]
    note: str | None


def row_cents(unit_price_cents: int, options: Sequence[dict]) -> int:
    """Unit price of an item: base price plus options.

    `order_items.unit_price_cents` holds only the base price, the options carry
    their difference themselves. Whoever calculates a stored item uses this
    function and never the menu price of now (correction on the tablet, T-4.7).
    """
    return unit_price_cents + sum(o["price_delta_cents"] for o in options)


def unit_cents(line: Line) -> int:
    return row_cents(line.item.price_cents, line.options)


def items_total_cents(lines: Sequence[Line]) -> int:
    return sum(unit_cents(line) * line.quantity for line in lines)
