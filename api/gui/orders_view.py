"""Darstellung der Spalte "Neue Bestellungen" und Zustand der Korrektur im Tablet (T-4.7).

Nur Auswahl und Darstellung (docs/11 §1): was eine Bestellung kostet und was
gespeichert werden darf, rechnet `domain/ordering/`. Hier entsteht die Karte in
Worten des Teams und der Bearbeitungsstand, den das Tablet zwischen zwei Taps
als JSON in einem versteckten Feld mitschickt.

Der Stand ist Eingabe, keine Wahrheit: Preise und Summen kommen bei jedem Tap
neu aus der Datenbank, und beim Speichern prueft die Domain alles noch einmal.
"""

import json
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from api.core import i18n
from api.core.errors import InvalidInput
from api.core.time import business_day, to_local
from api.domain.ordering.board import MARKABLE, BoardOrder
from api.domain.ordering.correction import (
    NO_CHANGE,
    REASONS,
    AddEdit,
    AddressEdit,
    Choice,
    CorrectionPlan,
    CorrectionRequest,
    PlannedLine,
    RowEdit,
)
from api.domain.ordering.ticket import CANCELLED
from api.gui.text import DE, say, text
from api.models import Address
from api.schemas.orders import MAX_QUANTITY

# German words for code that lists them in German (`data_view`); the board's own
# cards use `TYPE_SAYS`, which follow the display language.
TYPE_LABELS = {"pickup": "Abholung", "delivery": "Lieferung"}
TYPE_SAYS = {
    "pickup": say("orders.type_pickup"),
    "delivery": say("orders.type_delivery"),
}
BAD_STATE = say("orders.bad_state")
ADDRESS_TAKEN = say("orders.address_taken")
# The fields of the address in the correction (#525): form name and label.
ADDRESS_FIELDS = (
    ("postal_code", say("orders.field_postal_code")),
    ("street", say("orders.field_street")),
    ("house_number", say("orders.field_house_number")),
    ("city", say("orders.field_city")),
    ("floor_note", say("orders.field_floor_note")),
)


def euro(cents: int) -> str:
    """1380 -> "13,80 €" (German) or "€13.80" (English). Only for display;
    the sums are in cents."""
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    if i18n.current() == "de":
        return f"{sign}{cents // 100},{cents % 100:02d} €"
    return f"{sign}€{cents // 100}.{cents % 100:02d}"


def clock(value: datetime, tz_name: str) -> str:
    return to_local(value, tz_name).strftime("%H:%M")


def card(order: BoardOrder, tz_name: str) -> dict[str, Any]:
    """Eine Karte der Spalte. Zustand immer mit Text, nie nur Farbe (docs/06 §1 Regel 4).

    Die Bruecke druckt einen Eingabezettel an der Kasse, die Kasse erst den
    Kuechenbon (D2, docs/02 §2a): die Karte sagt, wo der Zettel ist, nicht "Kueche".
    """
    cancelled = order.status == CANCELLED
    if order.handover_state == "failed":
        tone = "danger"
        state = say(
            "orders.state_cancel_slip_failed"
            if cancelled
            else "orders.state_slip_failed"
        )
    elif order.overdue and order.waiting_since is not None:
        # Nobody has tapped "Passt" within the restaurant's minutes (#252). The
        # clock time of the guest's yes, not a count of minutes: the card is
        # redrawn when something changes, and a count would stand still.
        since = clock(order.waiting_since, tz_name)
        tone, state = "danger", say("orders.state_waiting", since=since)
    elif order.handover_state is None:
        tone, state = "warn", say("orders.state_not_at_register")
    elif order.handover_state == "pending":
        tone, state = "ok", say("orders.state_printing")
    else:
        tone, state = "ok", say("orders.state_at_register")
    register = _register(order, tz_name)
    # Only "In Kasse eingegeben" is left (T-3.16): slip out, Passt done, not red.
    compact = (
        register["can_mark"]
        and not register["register_late"]
        and order.handover_state == "sent"
    )
    return {
        "id": str(order.order_id),
        "time": clock(order.created_at, tz_name),
        "type": TYPE_SAYS.get(order.type, order.type),
        "pickup_code": order.pickup_code,
        "name": order.customer_name,
        "phone": order.phone,
        "note": order.note,
        "delivery": order.type == "delivery",
        "address": _address(order.address),
        "floor_note": order.address.floor_note if order.address else None,
        "fee": euro(order.delivery_fee_cents) if order.delivery_fee_cents else None,
        "lines": order.lines,
        "total": euro(order.total_cents),
        "ready": clock(order.ready_at, tz_name) if order.ready_at else None,
        "tone": tone,
        "state": state,
        "failed": order.handover_state == "failed",
        "awaiting": order.handover_state is None,
        "overdue": order.overdue,
        # "Passt" nur, solange das Team noch nicht abgehakt hat und die Kueche
        # erreichbar war; eine rote Karte braucht "Nochmal senden".
        "can_approve": order.status == "confirmed" and order.handover_state != "failed",
        # A cancelled card only waits for its note: "Nochmal senden" is all it has.
        "can_change": not cancelled,
        "cancelled": cancelled,
        "version": order.version,
        "corrected": _reason(order.corrected) if order.corrected else None,
        "compact": compact,
        **register,
    }


def _reason(key: str) -> object:
    """A correction reason in the display language; a reason the domain adds
    later and the tablet has no words for yet shows the domain's own text."""
    word = f"orders.reason_{key}"
    return say(word) if word in DE else REASONS.get(key)


def _address(address: Address | None) -> str | None:
    if address is None:
        return None
    return (
        f"{address.street} {address.house_number}, {address.postal_code} {address.city}"
    )


def _register(order: BoardOrder, tz_name: str) -> dict[str, Any]:
    """Whether the team has typed it into the register (T-11.6, docs/09 §1 L18).

    The mark comes after "Passt": the team types the order in from the slip it
    releases. Until then the card says so in words, from an earlier business
    day in red with the day it was taken.
    """
    if order.register_entered_at is not None or order.status == CANCELLED:
        return {"register": None, "can_mark": False, "register_late": False}
    if order.register_late:
        # The business day, as in the daily push: 00:30 belongs to the day before.
        day = business_day(order.created_at, tz_name).strftime("%d.%m.")
        register = ("danger", say("orders.register_late", day=day))
    else:
        register = ("warn", say("orders.register_open"))
    return {
        "register": register,
        "can_mark": order.status in MARKABLE,
        "register_late": order.register_late,
    }


# --- Bearbeitungsstand --------------------------------------------------------------


@dataclass
class EditState:
    version: str
    edit_id: str
    # Je bestehender Position: q Menge, s getauscht gegen, o Auswahl, d Hinweis streichen.
    rows: list[dict[str, Any]]
    added: list[dict[str, Any]]
    # Position, die gerade auf eine Nummer zum Tauschen wartet.
    swapping: int | None = None
    # A delivery's address as typed, by form name; None while it stays.
    address: dict[str, str] | None = None

    def dump(self) -> str:
        return json.dumps(
            {
                "v": self.version,
                "e": self.edit_id,
                "r": self.rows,
                "a": self.added,
                "t": self.swapping,
                "ad": self.address,
            },
            separators=(",", ":"),
        )

    def request(self) -> CorrectionRequest:
        return CorrectionRequest(
            version=self.version,
            edit_id=self.edit_id,
            rows=tuple(
                RowEdit(
                    order_item_id=uuid.UUID(r["id"]),
                    quantity=int(r["q"]),
                    swap_to=uuid.UUID(r["s"]) if r.get("s") else None,
                    options=_choices(r.get("o")),
                    drop_note=bool(r.get("d")),
                )
                for r in self.rows
            ),
            added=tuple(
                AddEdit(
                    menu_item_id=uuid.UUID(a["m"]),
                    quantity=int(a["q"]),
                    options=_choices(a.get("o")),
                )
                for a in self.added
            ),
            address=AddressEdit(**self.address) if self.address is not None else None,
        )


def _choices(raw: Iterable[Sequence[object]] | None) -> tuple[Choice, ...]:
    return tuple(Choice(str(g), str(n)) for g, n in (raw or []))


def fresh_state(plan: CorrectionPlan) -> EditState:
    return EditState(
        version=plan.version,
        edit_id=uuid.uuid4().hex,
        rows=[
            {"id": str(line.order_item_id), "q": line.quantity} for line in plan.rows
        ],
        added=[],
    )


def parse_state(raw: str) -> EditState:
    try:
        data = json.loads(raw)
        state = EditState(
            version=str(data["v"]),
            edit_id=str(data["e"]),
            rows=list(data["r"]),
            added=list(data["a"]),
            swapping=data.get("t"),
            address=data.get("ad"),
        )
        address = state.address
        if address is not None and (
            type(address) is not dict
            or set(address) != {name for name, _ in ADDRESS_FIELDS}
            or not all(type(v) is str for v in address.values())
        ):
            raise ValueError(f"ad={address!r}")
        state.request()  # prueft Form und ids, wirft bei Unsinn
        # Die Position im Tauschen-Modus: None oder ein Index in rows. "0" als
        # Text oder ein Index ausserhalb liefe sonst erst beim naechsten Tap
        # in einen Fehler 500 (Codex PR #140).
        t = state.swapping
        if t is not None and (type(t) is not int or not 0 <= t < len(state.rows)):
            raise ValueError(f"t={t!r}")
    except (ValueError, KeyError, TypeError) as exc:
        raise InvalidInput(
            f"Korrekturstand unlesbar: {exc}", say=str(BAD_STATE)
        ) from exc
    return state


def take_address(state: EditState, form: dict[str, str]) -> bool:
    """The address fields as they stand on the tablet go into the state: what
    is typed is the edit, whichever button is tapped next. True if the typing
    changed it since the last tap."""
    if state.address is None or ADDRESS_FIELDS[0][0] not in form:
        return False
    typed = {name: form.get(name, "") for name, _ in ADDRESS_FIELDS}
    changed = typed != state.address
    state.address = typed
    return changed


def apply_op(
    state: EditState,
    op: str,
    plan: CorrectionPlan,
    number: str,
    find_item: Callable[[str], uuid.UUID | None],
) -> str | None:
    """Einen Tap anwenden. Gibt eine Meldung fuer das Team zurueck oder None.

    `find_item(nummer)` liefert die id eines aktiven Gerichts oder None.
    """
    parts = op.split(":")
    kind = parts[0]
    try:
        if kind == "number":
            item_id = find_item(number)
            if item_id is None:
                return text("orders.unknown_number", number=number.strip() or "?")
            if state.swapping is not None:
                row = state.rows[state.swapping]
                row["s"], row["o"] = str(item_id), []
                state.swapping = None
            else:
                state.added.append({"m": str(item_id), "q": 1, "o": []})
            return None
        if kind in ("plus", "minus"):
            target = _target(state, parts[1], int(parts[2]))
            step = 1 if kind == "plus" else -1
            target["q"] = max(0, min(MAX_QUANTITY, int(target["q"]) + step))
            if parts[1] == "a" and target["q"] == 0:
                state.added.remove(target)
            elif (
                parts[1] == "r"
                and target["q"] == 0
                and _line(plan, "r", int(parts[2])).note
            ):
                # Mit Hinweis geht es nur ueber "Entfernen" mit Rueckfrage.
                target["q"] = 1
            return None
        if kind == "remove":
            row = state.rows[int(parts[1])]
            row["q"], row["d"] = 0, True
            return None
        if kind == "restore":
            i = int(parts[1])
            row = state.rows[i]
            # Eine entfernte Zeile zeigt ihre Menge von vorher.
            row.update({"q": plan.rows[i].quantity, "d": False, "s": None, "o": []})
            return None
        if kind == "swap":
            state.swapping = int(parts[1])
            return None
        if kind == "unswap":
            state.swapping = None
            return None
        if kind == "address" and plan.where.delivery:
            # "address" alone: the fields were taken (`take_address`), recalculate.
            action = parts[1] if len(parts) > 1 else ""
            if action == "open":
                stored = plan.where.current
                state.address = {
                    name: (getattr(stored, name) or "") if stored else ""
                    for name, _ in ADDRESS_FIELDS
                }
                return None
            if action == "reset":
                state.address = None
                return None
            if not action:
                return None
        if kind == "opt":
            target = _target(state, parts[1], int(parts[2]))
            line = _line(plan, parts[1], int(parts[2]))
            group = line.groups[int(parts[3])]
            option = group.options[int(parts[4])]
            picked = [group.group, option.name]
            current = target.get("o") or []
            if group.required:
                # One choice: the tap replaces it.
                chosen = [c for c in current if c[0] != group.group] + [picked]
            elif picked in current:
                chosen = [c for c in current if c != picked]
            else:
                # Any number of extras, as the agent may take them (audit 27.10.2026).
                chosen = [*current, picked]
            target["o"] = chosen
            return None
    except (IndexError, ValueError, KeyError) as exc:
        raise InvalidInput(
            f"Tap {op!r} passt nicht zum Stand: {exc}", say=str(BAD_STATE)
        ) from exc
    raise InvalidInput(f"Unbekannter Tap {op!r}", say=str(BAD_STATE))


def _target(state: EditState, where: str, index: int) -> dict[str, Any]:
    return state.rows[index] if where == "r" else state.added[index]


def _line(plan: CorrectionPlan, where: str, index: int) -> PlannedLine:
    return plan.rows[index] if where == "r" else plan.added[index]


def edit_lines(plan: CorrectionPlan, state: EditState) -> dict[str, Any]:
    """Werte fuer das Template der Korrektur.

    Der Stand muss Zeile fuer Zeile zu den Positionen passen, sonst zeigte das
    Template Auswahl und Mengen an der falschen Zeile (oder griffe ins Leere,
    Codex PR #140). Die Domain ergaenzt fehlende Zeilen stumm; hier nicht.
    """
    expected = [str(line.order_item_id) for line in plan.rows]
    if [r.get("id") for r in state.rows] != expected or len(state.added) != len(
        plan.added
    ):
        raise InvalidInput(
            "Korrekturstand passt nicht zu den Positionen", say=str(BAD_STATE)
        )

    def view(
        line: PlannedLine,
        where: str,
        index: int,
        chosen: Iterable[Sequence[object]] | None,
    ) -> dict[str, Any]:
        picked = {(g, n) for g, n in (chosen or [])}
        return {
            "where": where,
            "index": index,
            "kind": line.kind,
            "number": line.number,
            "name": line.name,
            "quantity": line.quantity,
            "options": [o["option"] for o in line.options],
            "note": line.note,
            "price": euro(line.cents) if line.kind != "removed" else None,
            "missing": line.missing,
            "sold_out": line.sold_out,
            "groups": [
                {
                    "name": g.group,
                    "required": g.required,
                    "options": [
                        {
                            "name": o.name,
                            "delta": euro(o.price_delta_cents)
                            if o.price_delta_cents
                            else None,
                            "picked": (g.group, o.name) in picked,
                        }
                        for o in g.options
                    ],
                }
                for g in line.groups
            ],
        }

    return {
        "rows": [
            view(line, "r", i, state.rows[i].get("o"))
            for i, line in enumerate(plan.rows)
        ],
        "added": [
            view(line, "a", j, state.added[j].get("o"))
            for j, line in enumerate(plan.added)
        ],
        "total": euro(plan.total_cents),
        "before": euro(plan.before_total_cents),
        "blockers": plan.blockers,
        # One line for the foot: a real error first, "nothing changed" is only a state.
        "foot_blocker": next(
            (b for b in plan.blockers if b != NO_CHANGE), plan.blockers[0]
        )
        if plan.blockers
        else None,
        "foot_is_error": any(b != NO_CHANGE for b in plan.blockers),
        "reasons": plan.reasons,
        "swapping": state.swapping,
        "state": state.dump(),
        **_address_view(plan, state),
    }


def _address_view(plan: CorrectionPlan, state: EditState) -> dict[str, Any]:
    """The address of a delivery in the correction (#525)."""
    where = plan.where
    return {
        "delivery": where.delivery,
        "address": _address(where.current),
        "floor_note": where.current.floor_note if where.current else None,
        "address_edit": state.address,
        "address_fields": ADDRESS_FIELDS,
        "address_blocker": where.blocker,
        # "Falsche Adresse" only with an address that can be saved.
        "address_new": where.new is not None,
        "fee": euro(plan.fee_cents),
        "before_fee": euro(plan.before_fee_cents),
    }
