"""confirm fuer Bestellungen: draft -> confirmed, Abholcode, Uebergabe je Modus (docs/04 §confirm).

Wie bei Reservierungen traegt der Zustand die Idempotenz, nicht der Schluessel:
ein zweiter Aufruf liest `confirmed` und antwortet gleich, ohne zweites
Ereignis.

Wohin die Bestellung danach geht, haengt am Modus (docs/02 §Modus): nur im
Primaerbetrieb geht sie sofort an die Kueche (`order.confirmed` in die Outbox,
`handover_state` pending). In jedem anderen Modus braucht sie die Freigabe im
Tablet (T-4.7); bis dahin entsteht kein Ereignis, und die Antwort sagt
`awaiting_approval`. Die Entscheidung haengt an der Zeile, nicht am Modus
von jetzt: ein spaeterer Moduswechsel aendert die Antwort auf einen Replay nicht.

Since #252 the amount holds a ticket back as well: an order above
`service_config.order_approval_above_cents` waits for "Passt" in every mode,
the direct one included (`_waits_for`). The guest's yes still confirms it.
"""

import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from api.core.errors import (
    SAY_ON_FAILURE,
    SAY_TO_THE_TEAM,
    Conflict,
    DishGone,
    NotFound,
)
from api.core.time import business_day, business_day_bounds_utc, tz, utcnow
from api.domain.customers.contact import note_order
from api.domain.delivery.zones import check_delivery
from api.domain.menu.items import is_sold_out, option_key
from api.domain.menu.search import SAY_SOLD_OUT
from api.domain.ordering.draft import draft_labels
from api.domain.ordering.labels import current_labels, labels_for_rows
from api.domain.ordering.validation import (
    SAY_OPTION_MISSING,
    SAY_OPTION_TWICE,
    delivery_closed_say,
    pickup_closed_say,
)
from api.domain.status.mode import mode_at
from api.domain.status.service import (
    DELIVERY,
    PICKUP,
    pickup_open,
    service_open_at,
)
from api.events import enqueue
from api.events.types import ORDER_CONFIRMED
from api.models import (
    Address,
    AuditLog,
    ItemOption,
    MenuItem,
    Order,
    OrderItem,
    ServiceConfig,
    Tenant,
)
from api.schemas.confirm import Confirmation, ConfirmRequest

ACTOR_AGENT = "agent"
ACTION_CONFIRMED = "order.confirmed"
# Nur hier geht eine KI-Bestellung ohne Freigabe an die Kueche (docs/02).
DIRECT_MODE = "primary"
# Buchstabe vor der Zahl: am Tresen nicht mit einer Kartennummer zu verwechseln
# ("A17" ist der Abholcode, "Nummer 17" ein Gericht). Format wie im Mockup.
PICKUP_PREFIX = "A"

SAY_CANCELLED = f"Diese Bestellung wurde bereits storniert. {SAY_TO_THE_TEAM}"
# A dish gone at the yes (#1126): which one, that nothing is ordered yet, and a
# question on, as the refusals of the switches ask on (delivery_closed_say).
# The model speaks it, so none of the core's booking words (`guards._BOOKING_CLAIM`
# refuses "aufgegeben" even negated).
SAY_OFF_MENU = "{name} gibt es leider nicht mehr."
SAY_NOT_PLACED = "Bestellt ist damit noch nichts."
ASK_WITHOUT = "Möchten Sie ohne {name} bestellen, oder etwas anderes dafür?"
ASK_OTHER_DISH = "Möchten Sie stattdessen etwas anderes?"
# A chosen option gone at the yes (#1186): a menu import dropped or renamed it.
# One question for a required choice (the meat) and an extra (the sauce) alike.
SAY_OPTION_GONE = "{option} gibt es zu {name} leider nicht mehr."
ASK_OTHER_OPTION = "Was möchten Sie stattdessen zu {name}?"
# The whole sentences at the yes, `name` filled in last: a choice gone, a
# required one missing, or two in a group made required since the read-back.
OPTION_GONE_AT_YES = f"{SAY_OPTION_GONE} {SAY_NOT_PLACED} {ASK_OTHER_OPTION}"
OPTION_MISSING_AT_YES = f"{SAY_NOT_PLACED} {SAY_OPTION_MISSING}"
OPTION_TWICE_AT_YES = f"{SAY_NOT_PLACED} {SAY_OPTION_TWICE}"
ALREADY_CONFIRMED = ("confirmed", "approved", "handed_over")


def confirm_order(
    session: Session, req: ConfirmRequest, now: datetime | None = None
) -> Confirmation:
    # Zeilensperre bis zum Ende der Transaktion: zwei gleichzeitige Aufrufe auf
    # dieselbe Bestellung vergeben keinen zweiten Code und kein zweites Ereignis.
    order = session.execute(
        select(Order).where(Order.id == req.entity_id).with_for_update(key_share=True),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()

    # Derselbe Anruf wie beim Entwurf: das Ja gehoert dem Gast in der Leitung
    # (CLAUDE.md §2 Regel 3).
    if (
        order is None
        or order.tenant_id != req.tenant_id
        or order.call_id != req.call_id
        or order.deleted_at is not None
    ):
        raise NotFound("Bestellung unbekannt", say=SAY_ON_FAILURE)

    if order.status == "cancelled":
        raise Conflict("Bestellung ist storniert", say=SAY_CANCELLED)

    if order.status in ALREADY_CONFIRMED:
        # Nichts zu schreiben; commit gibt nur die Sperre frei.
        session.commit()
        return _answer(order)

    # Gemeinsame Sperre auf die Konfiguration: ein laufender Not-Aus (pause_ai
    # sperrt die Zeile FOR UPDATE) wird abgewartet, danach gilt sein Modus.
    # Ein einfacher Lesezugriff saehe noch primary und schickte an die Kueche,
    # obwohl die KI im selben Moment angehalten wird (Codex PR #125, P1).
    # FOR SHARE statt FOR UPDATE: gleichzeitige Bestaetigungen warten nicht
    # aufeinander, nur auf Aenderungen am Modus.
    config = session.execute(
        select(ServiceConfig)
        .where(ServiceConfig.tenant_id == req.tenant_id)
        .with_for_update(read=True),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()
    tenant = session.get(Tenant, req.tenant_id)
    if config is None or tenant is None:
        raise NotFound("Mandant ohne service_config", say=SAY_ON_FAILURE)

    at = now or utcnow()
    local = tz(tenant.timezone)
    # What the draft was taken on is read again at the yes: the team's switch
    # and the hours of the service (#1186), a closed special day saved or the
    # window over since the read-back. The emergency stop is no refusal here:
    # `mode_at` below holds such an order for "Passt" (docs/02 section 4).
    # A conflict: this draft can never be confirmed (`state._refused_for_good`),
    # and the guest hears the sentence of the draft's own refusal.
    if order.type == DELIVERY and not (
        config.delivery_enabled
        and service_open_at(session, req.tenant_id, at, local, DELIVERY)
    ):
        raise Conflict(
            "delivery closed since the draft",
            say=delivery_closed_say(session, req.tenant_id, config, at, local),
        )
    if order.type == PICKUP and not pickup_open(
        session, req.tenant_id, config, at, local
    ):
        raise Conflict(
            "pickup closed since the draft",
            say=pickup_closed_say(
                session, req.tenant_id, config, at, local, req.call_id
            ),
        )
    if order.type == DELIVERY:
        _require_zone(session, order, at)

    # A dish went sold out or off the menu between the read-back and the yes
    # (#1126). A conflict like the switches above: the guest hears which dish
    # is gone and the draft is dropped (`state._refused_for_good`).
    _refuse_a_gone_dish(session, order, at)
    gone = _gone_option_say(session, order)
    if gone is not None:
        # A chosen option left the menu, or a required choice is missing, since
        # the read-back (#1186): refused the same way.
        raise Conflict("option unavailable since the draft", say=gone)

    # The mode that holds now, a window of `call_mode_windows` included (T-8.1).
    mode = mode_at(session, tenant, config, at).mode
    waits_for = _waits_for(order, mode, config)
    direct = waits_for is None
    order.status = "confirmed"
    order.pickup_code = _next_pickup_code(session, order, tenant.timezone)
    order.handover_state = "pending" if direct else None
    note_order(session, order, at)

    session.add(
        AuditLog(
            tenant_id=req.tenant_id,
            actor=ACTOR_AGENT,
            action=ACTION_CONFIRMED,
            entity="order",
            entity_id=order.id,
            payload={
                "call_id": str(req.call_id),
                "idempotency_key": req.idempotency_key,
                "pickup_code": order.pickup_code,
                "call_mode": mode,
                "waits_for": waits_for,
            },
        )
    )
    if direct:
        enqueue(
            session,
            tenant_id=req.tenant_id,
            event_type=ORDER_CONFIRMED,
            payload=order_event_payload(session, order),
        )
    session.commit()
    return _answer(order)


def _refuse_a_gone_dish(session: Session, order: Order, now: datetime) -> None:
    """Raises `DishGone` for the first dish of the order that is sold out or
    off the menu now, with what the guest hears about it. Read from the menu
    rows at the yes, never from the draft (CLAUDE.md §2 rule 1). No row lock:
    a "Gericht aus" that commits after this read counts as after the yes,
    which the team sees on the ticket. The dish is named as it was read back (`current_labels`), not
    as a menu import may have renamed it since.
    """
    dishes = session.scalars(
        select(MenuItem)
        .join(OrderItem, OrderItem.menu_item_id == MenuItem.id)
        .where(OrderItem.order_id == order.id)
        .order_by(OrderItem.created_at),
        execution_options={"populate_existing": True},
    ).all()
    for index, dish in enumerate(dishes):
        if dish.active and not is_sold_out(dish, now):
            continue
        labels = current_labels(session, order.id)
        name = labels[index][1] if labels and len(labels) == len(dishes) else dish.name
        gone = (SAY_SOLD_OUT if dish.active else SAY_OFF_MENU).format(name=name)
        # "Without it" only when another dish is left: lines of the same dish
        # with other options go with it.
        rest = any(other.id != dish.id for other in dishes)
        ask = ASK_WITHOUT.format(name=name) if rest else ASK_OTHER_DISH
        raise DishGone(
            "dish unavailable since the draft",
            say=f"{gone} {SAY_NOT_PLACED} {ask}",
            menu_item_id=dish.id,
        )


def _require_zone(session: Session, order: Order, now: datetime) -> None:
    """The delivery address still lies in an active zone (#1186): the team may
    have deactivated the zone or taken the postal code out of it since the
    read-back. Read from the zones at the yes, as `draft_order` reads them,
    and refused the same way: `out_of_zone` with its sentence, which the call
    log keeps so that no later sentence offers delivery there again (#524);
    the conversation drops the draft as for a conflict
    (`state._refused_for_good`). Two zones for the code go to the team there
    and here. A new fee or minimum of a zone that still delivers there refuses
    nothing: the yes takes the total the guest was read, as for a dish's price.
    """
    address = session.get(Address, order.address_id) if order.address_id else None
    if address is None:
        # Erased with its customer in the middle of the call (`address_id` is
        # SET NULL): no postal code to check, and nothing the guest could fix.
        return
    check_delivery(session, order.tenant_id, address.postal_code, now)


# The options of one dish by group (`option_key` of the group's name).
Groups = dict[str, list[ItemOption]]


def _gone_option_say(session: Session, order: Order) -> str | None:
    """What the guest hears about the first line whose choices the menu no
    longer takes, or None (#1186): a menu import dropped or renamed a chosen
    option, or added or tightened a required group, since the read-back. The
    choices are held to the rules `draft_order` holds them to (`option_key`,
    one choice in each required group); the price the guest was read stays,
    as with a dish.
    """
    rows = session.scalars(
        select(OrderItem)
        .where(OrderItem.order_id == order.id)
        .order_by(OrderItem.created_at)
    ).all()
    groups: dict[uuid.UUID, Groups] = defaultdict(lambda: defaultdict(list))
    for opt in session.scalars(
        select(ItemOption).where(
            ItemOption.menu_item_id.in_({row.menu_item_id for row in rows})
        ),
        # The call's session keeps what it loaded across commits (`api/db.py`):
        # a rename since must not be read from such a copy.
        execution_options={"populate_existing": True},
    ):
        groups[opt.menu_item_id][option_key(opt.group_name)].append(opt)
    for index, row in enumerate(rows):
        problem = _choice_problem(groups[row.menu_item_id], row.options or [])
        if problem is not None:
            sentence, values = problem
            # Named as it was read back, not as a menu import renamed it since.
            name = labels_for_rows(session, order.id, rows)[index][1]
            return sentence.format(name=name, **values)
    return None


def _choice_problem(
    offered: Groups, chosen: list[dict[str, Any]]
) -> tuple[str, dict[str, str]] | None:
    """The sentence and its values for the first thing wrong with one line's
    choices against the menu of now, or None."""
    matched = []
    for choice in chosen:
        now = _offered_now(offered, choice)
        if now is None:
            return OPTION_GONE_AT_YES, {"option": choice["option"]}
        matched.append(now)
    for key, options in offered.items():
        if not any(opt.required for opt in options):
            continue
        count = sum(1 for opt in matched if option_key(opt.group_name) == key)
        if count != 1:
            sentence = OPTION_MISSING_AT_YES if count == 0 else OPTION_TWICE_AT_YES
            return sentence, {"group": options[0].group_name}
    return None


def _offered_now(offered: Groups, choice: dict[str, Any]) -> ItemOption | None:
    """The menu's option for a stored choice: by group and name as
    `draft_order` matches them, else by its name alone where one option of
    the dish has it (the importer re-adds the rows of a renamed group)."""
    name = option_key(choice["option"])
    group = offered.get(option_key(choice["group"]), [])
    same = [opt for opt in group if option_key(opt.option_name) == name]
    if same:
        return same[0]
    anywhere = [
        opt
        for options in offered.values()
        for opt in options
        if option_key(opt.option_name) == name
    ]
    return anywhere[0] if len(anywhere) == 1 else None


def _waits_for(order: Order, mode: str, config: ServiceConfig) -> str | None:
    """Why the kitchen ticket waits for "Passt" on the tablet, or None: it goes now.

    Two reasons. The mode: outside the direct one no order of the agent reaches
    the kitchen unseen (docs/02), unless the restaurant switched the approval
    step of `overflow` off after G5 (`overflow_needs_approval`, T-8.2). And the
    amount, whatever the mode (#252, Maxi 12.10.2026): an order above the
    restaurant's limit is one the team looks at before anyone cooks it. The
    limit is `service_config.order_approval_above_cents`, never a number here
    (CLAUDE.md §2 rule 1); what counts is the total the guest was read, items
    and delivery fee. Above the limit, not from it; a limit of zero holds every
    order.
    """
    unseen = mode == DIRECT_MODE or (
        mode == "overflow" and not config.overflow_needs_approval
    )
    if not unseen:
        return "mode"
    limit = config.order_approval_above_cents
    # Zero is the setting "the team sees every order", so it also holds the one
    # that costs nothing (a dish priced at zero), which no amount is above.
    if limit == 0 or order.total_cents > limit:
        return "amount"
    return None


def _answer(order: Order) -> Confirmation:
    return Confirmation(
        status="confirmed",
        handover="queued" if order.handover_state is not None else "awaiting_approval",
        pickup_code=order.pickup_code,
    )


def _next_pickup_code(session: Session, order: Order, tz_name: str) -> str:
    """Laufende Nummer je Mandant und Betriebstag: A1, A2, ...

    Der Tag kommt aus dem Anlagezeitpunkt der Bestellung, nicht aus der Uhr:
    so zaehlen Vergabe und Zaehlung ueber dasselbe Fenster, auch wenn ein
    Entwurf kurz vor 05:00 angelegt und danach bestaetigt wird. Die Sperre je
    Mandant und Tag laesst zwei gleichzeitige Bestaetigungen nacheinander
    zaehlen, sonst bekaemen beide denselben Code.
    """
    day = business_day(order.created_at, tz_name)
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key)::bigint)"),
        {"key": f"pickup_code:{order.tenant_id}:{day.isoformat()}"},
    )
    start, end = business_day_bounds_utc(day, tz_name)
    # scalar_one: a count without GROUP BY is always exactly one row.
    issued = session.execute(
        select(func.count())
        .select_from(Order)
        .where(
            Order.tenant_id == order.tenant_id,
            Order.pickup_code.is_not(None),
            Order.created_at >= start,
            Order.created_at < end,
        )
    ).scalar_one()
    return f"{PICKUP_PREFIX}{issued + 1}"


def _address(session: Session, order: Order) -> dict[str, Any] | None:
    address = session.get(Address, order.address_id) if order.address_id else None
    if address is None:
        return None
    return {
        "street": address.street,
        "house_number": address.house_number,
        "postal_code": address.postal_code,
        "city": address.city,
        "floor_note": address.floor_note,
    }


def order_event_payload(
    session: Session,
    order: Order,
    revision: int = 0,
    correction_reason: str | None = None,
) -> dict[str, Any]:
    """Vollstaendig, damit der kalte Pfad den Bon ohne zweite Abfrage druckt.

    Nummer und Name kommen aus dem Schnappschuss des Entwurfs, nicht aus der
    Karte von jetzt: auf dem Bon steht, was dem Gast vorgelesen wurde. Nach
    einer Korrektur im Tablet ist es der korrigierte Stand (domain/ordering/labels.py).

    `revision` zaehlt die Korrekturen: 0 ist der erste Bon, jede hoehere Zahl
    ersetzt den vorigen (docs/04 §confirm). `correction_reason` steht nur, wenn
    die Kueche schon einen Bon hatte (domain/ordering/ticket.py). Die Freigabe
    im Tablet (T-4.7) schickt denselben Inhalt wie confirm im Primaerbetrieb.
    """
    rows = session.scalars(
        select(OrderItem)
        .where(OrderItem.order_id == order.id)
        .order_by(OrderItem.created_at)
    ).all()
    labels = draft_labels(session, order.id)
    return {
        "order_id": str(order.id),
        "call_id": str(order.call_id),
        "type": order.type,
        "pickup_code": order.pickup_code,
        "customer_name": order.customer_name,
        "phone": order.phone,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        # The input slip is the only way a delivery reaches the register and
        # the driver (printbridge/escpos.py).
        "address": _address(session, order),
        # The note of the whole order (D24), such as the guest's allergy.
        "note": order.note,
        "revision": revision,
        "correction_reason": correction_reason,
        "items_total_cents": order.items_total_cents,
        "delivery_fee_cents": order.delivery_fee_cents,
        "total_cents": order.total_cents,
        "items": [
            {
                "number": number,
                "name": name,
                "quantity": row.quantity,
                "unit_price_cents": row.unit_price_cents,
                "options": row.options,
                "note": row.note,
            }
            for row, (number, name) in zip(rows, labels, strict=True)
        ],
    }
