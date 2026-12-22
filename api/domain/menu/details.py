"""get_item_details: options, description and allergens of a dish (T-4.4, docs/04).

The allergen rule is the hard part: **unknown is not "none"**. Without a
maintained row in `item_allergens` there is no information, but the sentence
from the code and the callback by the team (docs/05 §3 Allergie, CLAUDE.md §9).
The agent phrases nothing itself here. The sentence depends on
`allergen_question`: the same tool also answers questions about options, and
those must not end in a callback.

The dish comes via the `menu_item_id` that `search_menu` delivered - no other
way into the menu exists for the agent (CLAUDE.md §2 rule 2). This tool does
not return inactive dishes either, sold-out ones it does, with the same
sentence as the search.
"""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.core.errors import NotFound
from api.core.time import tz, utcnow
from api.domain.menu.items import is_sold_out, option_groups
from api.domain.menu.search import SAY_SOLD_OUT
from api.models import ItemAllergen, MenuItem, Tenant
from api.models.menu import ALLERGEN_CODES
from api.schemas.menu import Allergens, ItemDetails

SAY_ALLERGENS_UNKNOWN = (
    "Das kann ich Ihnen nicht sicher sagen. Das Team ruft Sie dazu zurück."
)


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

    allergens = _allergens(session, tenant_id, item.id)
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
    """The missing allergen information outweighs "sold out today".

    But only if allergens were asked about at all: the same tool also answers
    questions about options and description (docs/04). Without this distinction
    "Welche Saucen gibt es zur Wan-Tan-Suppe?" would get the callback sentence
    instead of an answer - and the team a callback nobody wanted. Only the
    caller can know the intent, so it is in the request and not here.
    """
    if allergen_question and not allergens.known:
        return SAY_ALLERGENS_UNKNOWN
    if sold_out:
        return SAY_SOLD_OUT.format(name=item.name)
    return None


def _allergens(
    session: Session, tenant_id: uuid.UUID, menu_item_id: uuid.UUID
) -> Allergens:
    rows = session.scalars(
        select(ItemAllergen).where(ItemAllergen.menu_item_id == menu_item_id)
    ).all()
    if not rows:
        return Allergens(known=False)
    # Order of the LMIV list, not that of the import: it is always read out the same.
    codes = sorted(
        (row.allergen_code for row in rows), key=lambda code: ALLERGEN_CODES.index(code)
    )
    # Local date, not UTC date (CLAUDE.md §8): a proof from 19.09. at 00:30 local
    # time is stored as 18.09. 22:30 UTC in the row and would otherwise be
    # reported one day too old.
    tenant = session.get(Tenant, tenant_id)
    zone = tz(tenant.timezone if tenant else None)
    return Allergens(
        known=True,
        codes=codes,
        confirmed_at=max(row.confirmed_at for row in rows).astimezone(zone).date(),
    )
