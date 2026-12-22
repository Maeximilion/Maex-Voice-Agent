"""Number and name per item, as they were read out to the guest or corrected by the team.

The menu of now is the wrong source for that: a dish may have been renamed
since the call, but ticket and tablet show what was read out. The state is
therefore in audit_log, at creation (`order.draft_created`) and after every
correction on the tablet (`order.corrected`, T-4.7). The most recent row counts.

The list matches `order_items` item by item in the order of `created_at`.
Whoever changes items writes a new list in the same transaction - otherwise
ticket and replay count the items against the wrong names.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.core.logging import get_logger
from api.models import AuditLog, MenuItem, OrderItem

ACTION_DRAFT_CREATED = "order.draft_created"
ACTION_CORRECTED = "order.corrected"
LABEL_ACTIONS = (ACTION_DRAFT_CREATED, ACTION_CORRECTED)

logger = get_logger("api.domain.ordering.labels")


def current_labels_many(
    session: Session, order_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[list[str]]]:
    """Most recent list per order, all in one query (column "Neue Bestellungen")."""
    if not order_ids:
        return {}
    rows = session.execute(
        select(AuditLog.entity_id, AuditLog.payload)
        .where(
            AuditLog.entity == "order",
            AuditLog.entity_id.in_(order_ids),
            AuditLog.action.in_(LABEL_ACTIONS),
        )
        # id is sequential: the later row overwrites the earlier one.
        .order_by(AuditLog.id)
    ).all()
    labels: dict[uuid.UUID, list[list[str]]] = {}
    for entity_id, payload in rows:
        labels[entity_id] = payload["labels"]
    return labels


def current_labels(session: Session, order_id: uuid.UUID) -> list[list[str]] | None:
    """Most recent list of an order, `None` without an audit row."""
    return current_labels_many(session, [order_id]).get(order_id)


def menu_labels(session: Session, rows: Sequence[OrderItem]) -> list[list[str]]:
    """Number and name from the menu of now - only the stopgap, see below."""
    menu = {
        m.id: m
        for m in session.scalars(
            select(MenuItem).where(MenuItem.id.in_([r.menu_item_id for r in rows]))
        )
    }
    return [[menu[r.menu_item_id].number, menu[r.menu_item_id].name] for r in rows]


def labels_for_rows(
    session: Session,
    order_id: uuid.UUID,
    rows: Sequence[OrderItem],
    known: list[list[str]] | None = None,
) -> list[list[str]]:
    """List of names that is sure to match `rows`.

    If the stored list does not match (must not happen: draft, correction and
    list are created in one transaction), a broken order should neither empty the
    column nor abort the correction with an error 500. Then the names of the
    menu of now it is, with an entry in the log.
    """
    labels = known if known is not None else current_labels(session, order_id)
    if labels is not None and len(labels) == len(rows):
        return labels
    logger.error("Positionen ohne passende Namensliste: Bestellung %s", order_id)
    return menu_labels(session, rows)
