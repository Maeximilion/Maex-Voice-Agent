"""Display of the key figures (T-8.4, docs/06 §4): German words and numbers.

The numbers come from `domain/calls/figures.py`; this file only formats them.
"""

from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from api.core.time import business_day
from api.domain.calls.figures import Figures, span_figures
from api.gui.orders_view import euro
from api.gui.text import say, text
from api.models import Tenant

WEEK_DAYS = 7
HISTORY_DAYS = 14
DASH = "\N{EN DASH}"
# The German names, for the pages that still index them; `weekday` follows the
# display language.
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
LABELS = (
    say("figures.l_accuracy"),
    say("figures.l_cost"),
    say("figures.l_handed"),
    say("figures.l_missed"),
)


def weekday(number: int) -> str:
    """The short name of a weekday (0 is Monday) in this request's language."""
    return text(f"figures.wd_{number}")


def _percent(value: int | None) -> str:
    return DASH if value is None else f"{value} %"


def values(figures: Figures) -> list[str]:
    """The four values as text, in the order of LABELS (docs/06 §4)."""
    return [
        _percent(figures.accuracy_percent),
        DASH if (cost := figures.cost_per_order_cents) is None else euro(cost),
        _percent(figures.handed_over_percent),
        str(figures.missed),
    ]


def bar(session: Session, tenant: Tenant) -> dict[str, Any]:
    """The four values of the last 7 days: the bar every admin page shows
    (docs/06 §4, "immer sichtbar, in jedem Bereich")."""
    today = business_day(tz_name=tenant.timezone)
    week = span_figures(session, tenant, today - timedelta(days=WEEK_DAYS - 1), today)
    return {
        "week": list(zip(LABELS, values(week), strict=True)),
        "week_unknown_cost": week.unknown_cost_calls,
    }


def page(session: Session, tenant: Tenant) -> dict[str, Any]:
    today = business_day(tz_name=tenant.timezone)
    history = []
    for back in range(HISTORY_DAYS):
        day = today - timedelta(days=back)
        figures = span_figures(session, tenant, day, day)
        history.append(
            {
                "day": f"{weekday(day.weekday())} {day:%d.%m.}",
                "calls": figures.calls,
                "orders": figures.orders,
                "values": values(figures),
                "unknown_cost": figures.unknown_cost_calls,
            }
        )
    return {**bar(session, tenant), "labels": LABELS, "history": history}
