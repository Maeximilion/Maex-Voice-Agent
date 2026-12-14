"""The operations view's text, German (the default) and English.

One module per page group, each with `DE` and `EN`, keys prefixed by the
module's name. German is the reference (the pilot restaurant's team works in
German); a key missing in English shows German, a key missing in German fails
`api/tests/test_i18n_gui.py`.
"""

from __future__ import annotations

from api.core.i18n import Catalog
from api.gui.text import (
    access,
    board,
    calls,
    data,
    delivery,
    dev,
    devices,
    figures,
    hours,
    js,
    kopf,
    menu,
    orders,
    plan,
    reserv,
    settings,
    shell,
    team,
)

PARTS = (
    access,
    board,
    calls,
    data,
    delivery,
    dev,
    devices,
    figures,
    hours,
    js,
    kopf,
    menu,
    orders,
    plan,
    reserv,
    settings,
    shell,
    team,
)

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


def prefixed(prefix: str) -> dict[str, str]:
    """The texts of one key prefix in this request's language, plain: what a
    page hands a browser script (`<body data-texts>`)."""
    return {key: text(key) for key in DE if key.startswith(prefix)}
