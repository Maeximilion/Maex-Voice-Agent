"""The operator dashboard's text, German (the default) and English.

One module per page group, each with `DE` and `EN`, keys prefixed by the
module's name. The dashboard reads the merged `CATALOG`; the English text of a
key is what the page said before the second language existed.
"""

from __future__ import annotations

from api.core.i18n import Catalog
from api.dashboard.text import (
    common,
    customer,
    dev,
    factors,
    manage,
    menu,
    notes,
    problems,
    review,
    shell,
)

PARTS = (common, shell, customer, dev, factors, manage, menu, notes, problems, review)

DE: dict[str, str] = {}
EN: dict[str, str] = {}
for _part in PARTS:
    _clash = (DE.keys() | EN.keys()) & (_part.DE.keys() | _part.EN.keys())
    if _clash:
        raise RuntimeError(f"text keys in two parts: {sorted(_clash)}")
    DE.update(_part.DE)
    EN.update(_part.EN)

CATALOG = Catalog(DE, EN)
t = CATALOG.t
say = CATALOG.say
text = CATALOG.text
