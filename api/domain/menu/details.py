"""get_item_details: Optionen, Beschreibung und Allergene zu einem Gericht (T-4.4, docs/04).

Die Allergen-Regel ist die harte Stelle: **unbekannt ist nicht "keine"**. Ohne
gepflegte Zeile in `item_allergens` gibt es keine Auskunft, sondern den Satz aus
dem Code und den Rueckruf durch das Team (docs/05 §3 Allergie, CLAUDE.md §9).
Der Agent formuliert hier nichts selbst. Der Satz haengt an `allergen_question`:
dasselbe Tool beantwortet auch Fragen nach Optionen, und die duerfen nicht mit
einem Rueckruf enden.

Das Gericht kommt ueber die `menu_item_id`, die `search_menu` geliefert hat -
ein anderer Weg in die Karte existiert fuer den Agenten nicht (CLAUDE.md §2
Regel 2). Inaktive Gerichte liefert auch dieses Tool nicht, ausverkaufte schon,
mit demselben Satz wie die Suche.
"""

import uuid
from datetime import datetime

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from api.config import settings
from api.core.errors import NotFound
from api.core.time import tz, utcnow
from api.domain.menu.items import is_sold_out, option_groups
from api.domain.menu.numberwords import spoken_card
from api.domain.menu.search import SAY_ALLERGY_NOTED, SAY_SOLD_OUT
from api.models import ItemAllergen, MenuItem, Tenant
from api.models.menu import ALLERGEN_CODES
from api.schemas.menu import Allergens, ItemDetails

# Says what is missing and promises no next step: the own core hands the call
# to the team or sets a callback after it and says so (`agent/loop.py`, L17).
SAY_ALLERGENS_UNKNOWN = (
    "Das kann ich Ihnen nicht sicher sagen, dazu ist bei uns nichts hinterlegt."
)
SAY_ALLERGENS_LEAD = "Laut unseren Angaben enthält"
SAY_ALLERGENS_KNOWN = SAY_ALLERGENS_LEAD + " Nummer {number} {name}: {names}."
# The 14 allergens of the LMIV (Annex II) by the letter the database stores
# (`ALLERGEN_CODES`): the law's names, so neither the model nor a common menu
# key ("n" for molluscs) names them (#669, rule 1).
ALLERGEN_SPOKEN = {
    "A": "glutenhaltiges Getreide",
    "B": "Krebstiere",
    "C": "Eier",
    "D": "Fisch",
    "E": "Erdnüsse",
    "F": "Soja",
    "G": "Milch",
    "H": "Schalenfrüchte",
    "L": "Sellerie",
    "M": "Senf",
    "N": "Sesam",
    "O": "Schwefeldioxid und Sulfite",
    "P": "Lupinen",
    "R": "Weichtiere",
}


def get_item_details(
    session: Session,
    tenant_id: uuid.UUID,
    menu_item_id: uuid.UUID,
    allergen_question: bool,
    now: datetime | None = None,
) -> ItemDetails:
    now = now or utcnow()
    item = session.scalar(
        select(MenuItem).where(
            MenuItem.tenant_id == tenant_id,
            MenuItem.id == menu_item_id,
            MenuItem.active.is_(True),
        )
    )
    if item is None:
        raise NotFound("Gericht unbekannt")

    # Kitchen notes only (`settings.allergen_answers` off, Maxi 01.12.2026):
    # no allergen leaves the database, for the agent nor the HTTP tool.
    allergens = (
        _allergens(session, tenant_id, item.id)
        if settings.allergen_answers
        else Allergens(known=False)
    )
    sold_out = is_sold_out(item, now)
    return ItemDetails(
        menu_item_id=item.id,
        number=item.number,
        name=item.name,
        price_cents=item.price_cents,
        sold_out=sold_out,
        description=item.description,
        allergens=allergens,
        option_groups=option_groups(session, [item.id]).get(item.id, []),
        say=_say(allergens, item, sold_out, allergen_question),
    )


def _say(
    allergens: Allergens, item: MenuItem, sold_out: bool, allergen_question: bool
) -> str | None:
    """Die fehlende Allergen-Auskunft wiegt schwerer als "heute aus".

    Aber nur, wenn ueberhaupt nach Allergenen gefragt wurde: dasselbe Tool
    beantwortet auch Fragen nach Optionen und Beschreibung (docs/04). Ohne diese
    Unterscheidung bekaeme "Welche Saucen gibt es zur Wan-Tan-Suppe?" den Satz
    zum Rueckruf statt einer Antwort - und das Team einen Rueckruf, den niemand
    wollte. Die Absicht kann nur der Anrufer kennen, deshalb steht sie im
    Request und nicht hier.
    """
    said = []
    if allergen_question and not settings.allergen_answers:
        # Kitchen notes only: the guest hears that the kitchen is told.
        said.append(SAY_ALLERGY_NOTED)
    elif allergen_question and not allergens.known:
        return SAY_ALLERGENS_UNKNOWN
    elif allergen_question:
        said.append(say_allergens(item.number, item.name, allergens.names))
    if sold_out:
        said.append(SAY_SOLD_OUT.format(name=item.name))
    return " ".join(said) or None


def say_allergens(number: str, name: str, names: list[str]) -> str:
    """The sentence of a dish's maintained allergens, from the table of the
    14 names (`ALLERGEN_SPOKEN`). Also what the own core says after a lookup
    the model sent without the flag, when its answer names allergens (#764)."""
    *rest, last = names
    spoken = f"{', '.join(rest)} und {last}" if rest else last
    return SAY_ALLERGENS_KNOWN.format(
        number=spoken_card(number), name=name, names=spoken
    )


def _allergens(
    session: Session, tenant_id: uuid.UUID, menu_item_id: uuid.UUID
) -> Allergens:
    rows = session.scalars(
        select(ItemAllergen).where(ItemAllergen.menu_item_id == menu_item_id)
    ).all()
    if not rows:
        # The same rule over the whole menu: `without_allergens`, below.
        return Allergens(known=False)
    # Reihenfolge der LMIV-Liste, nicht die des Imports: vorgelesen wird immer gleich.
    codes = sorted(
        (row.allergen_code for row in rows), key=lambda code: ALLERGEN_CODES.index(code)
    )
    # Ortsdatum, nicht UTC-Datum (CLAUDE.md §8): ein Nachweis vom 19.09. um
    # 00:30 Ortszeit steht als 18.09. 22:30 UTC in der Zeile und waere sonst
    # einen Tag zu alt gemeldet.
    tenant = session.get(Tenant, tenant_id)
    zone = tz(tenant.timezone if tenant else None)
    return Allergens(
        known=True,
        codes=codes,
        names=[ALLERGEN_SPOKEN[code] for code in codes],
        confirmed_at=max(row.confirmed_at for row in rows).astimezone(zone).date(),
    )


def without_allergens(session: Session, tenant_id: uuid.UUID) -> set[uuid.UUID]:
    """The active dishes for which `_allergens` has nothing to say: no
    maintained row, so the agent answers `SAY_ALLERGENS_UNKNOWN`.

    The rule of `_allergens` over the whole menu, for the tab "Menü"
    (`listing.py`) and the operator's count (`domain/status/overview.py`).
    Whoever changes what counts as allergen information changes both."""
    return set(
        session.scalars(
            select(MenuItem.id).where(
                MenuItem.tenant_id == tenant_id,
                MenuItem.active.is_(True),
                ~exists().where(ItemAllergen.menu_item_id == MenuItem.id),
            )
        )
    )
