"""Display of the tab "Daten" (#571, T-11.8, docs/06 §4): German words, dates
and the typed fields of its forms.

The rules are in `domain/customers/requests.py` (legal check U2): who a person
is, what a request's deadline is, what an answer starts. This file formats what
they return and reads what the owner typed. Nothing here is logged: the fields
hold a guest's name, address and numbers.
"""

import json
import re
import uuid
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from sqlalchemy.orm import Session

from api.config import settings
from api.core.errors import AppError, InvalidInput
from api.core.i18n import Say
from api.core.time import to_local
from api.domain.customers import requests
from api.domain.customers.phone import normalize_phone
from api.gui.calls_view import OUTCOMES as CALL_OUTCOMES
from api.gui.calls_view import REASONS, duration
from api.gui.figures_view import DASH
from api.gui.orders_view import TYPE_LABELS, euro
from api.gui.text import say, text
from api.models import DataSubjectRequest, Tenant

KINDS = {
    "access": say("data.kind_access"),
    "erasure": say("data.kind_erasure"),
    "objection": say("data.kind_objection"),
}
CHANNELS = {
    "phone": say("data.channel_phone"),
    "mail": say("data.channel_mail"),
    "in_person": say("data.channel_in_person"),
}
OUTCOMES = {
    "done": say("data.outcome_done"),
    "not_verified": say("data.outcome_not_verified"),
    "refused": say("data.outcome_refused"),
    "withdrawn": say("data.outcome_withdrawn"),
}
FAILED = say("data.failed")
ANSWERED = say("data.answered")
NO_EXTENSION = say("data.no_extension")
BAD_DAY = say("data.bad_day")
# The new request's inputs: by the domain's name of a fault (`requests`), and
# by their id and words in the list of faults.
REQUEST_INPUTS = {"note": "notiz", "received": "eingang"}
REQUEST_FIELDS = {
    "notiz": ("f-notiz", say("data.field_note")),
    "eingang": ("f-eingang", say("data.field_received")),
}
BAD_PHONE = say("data.bad_phone")
TOO_MUCH = say("data.too_much")
BAD_SIGN = say("data.bad_sign")
# What one field of the forms may hold; a name or a street is never longer.
FIELD_MAX = 120
DAY_FIELDS = ("tag-1", "tag-2", "tag-3")
PHONES_MAX = 5
CLAIMS_MAX = 100
CLAIM = "claim-"
DETAIL_FIELDS = ("name", *DAY_FIELDS, "strasse", "hausnummer", "plz", "nummern")
DAY = "%d.%m.%Y"
MOMENT = "%d.%m.%Y %H:%M"
# The codes of a status column in the team's words; an unknown one is shown as
# it is stored.
STATUSES = {
    "draft": say("data.st_draft"),
    "confirmed": say("data.st_confirmed"),
    "approved": say("data.st_approved"),
    "handed_over": say("data.st_handed_over"),
    "cancelled": say("data.st_cancelled"),
    "open": say("data.st_open"),
    "done": say("data.st_done"),
}
ANSWERS = {
    "yes": say("data.ans_yes"),
    "no": say("data.ans_no"),
    "unclear": say("data.ans_unclear"),
}
CODES: dict[str, Mapping[str, str | Say]] = {
    "type": TYPE_LABELS,
    "status": STATUSES,
    "reason": REASONS,
    "outcome": CALL_OUTCOMES,
    "answer": ANSWERS,
}
CALLBACK_FIELDS = (
    ("created_at", say("data.f_created_at")),
    ("reason", say("data.f_reason")),
    ("summary", say("data.f_summary")),
    ("phone", say("data.f_phone")),
    ("status", say("data.f_status")),
)
CALL_FIELDS = (
    ("started_at", say("data.f_started_at")),
    ("caller_id", say("data.f_number")),
    ("duration_seconds", say("data.f_duration")),
    ("outcome", say("data.f_outcome")),
)
# The parts of the access copy (`requests.access_copy`), in the order the page
# shows them: key, heading, then each field with its label.
COPY = (
    (
        "customers",
        say("data.s_customers"),
        (
            ("name", say("data.f_name")),
            ("phone", say("data.f_phone")),
            ("last_order_at", say("data.f_last_order_at")),
            ("last_contact_at", say("data.f_last_contact_at")),
        ),
    ),
    (
        "addresses",
        say("data.s_addresses"),
        (
            ("street", say("data.f_street")),
            ("house_number", say("data.f_house_number")),
            ("postal_code", say("data.f_postal_code")),
            ("city", say("data.f_city")),
            ("floor_note", say("data.f_floor_note")),
        ),
    ),
    (
        "orders",
        say("data.s_orders"),
        (
            ("created_at", say("data.f_taken_at")),
            ("type", say("data.f_type")),
            ("status", say("data.f_status")),
            ("customer_name", say("data.f_name")),
            ("phone", say("data.f_phone")),
            ("note", say("data.f_note")),
            ("ready_at", say("data.f_ready_at")),
            ("total_cents", say("data.f_total")),
            ("items", say("data.f_items")),
        ),
    ),
    (
        "reservations",
        say("data.s_reservations"),
        (
            ("reserved_for", say("data.f_reserved_for")),
            ("status", say("data.f_status")),
            ("guest_name", say("data.f_name")),
            ("phone", say("data.f_phone")),
            ("party_size", say("data.f_party_size")),
            ("note", say("data.f_note")),
        ),
    ),
    ("callbacks", say("data.s_callbacks"), CALLBACK_FIELDS),
    ("calls", say("data.s_calls"), CALL_FIELDS),
    (
        "consent_log",
        say("data.s_consent"),
        (
            ("answered_at", say("data.f_answered_at")),
            ("question", say("data.f_question")),
            ("answer", say("data.f_answer")),
        ),
    ),
    (
        "recordings",
        say("data.s_recordings"),
        (
            ("started_at", say("data.f_started_at")),
            ("file_name", say("data.f_file")),
            ("withdrawn_at", say("data.f_withdrawn_at")),
        ),
    ),
    (
        "outbox",
        say("data.s_outbox"),
        (
            ("created_at", say("data.f_written_at")),
            ("event_type", say("data.f_type")),
            ("payload", say("data.f_content")),
        ),
    ),
)
OPEN_WORDS = {
    "orders": (say("data.w_order"), "orders", "created_at"),
    "reservations": (say("data.w_reservation"), "reservations", "reserved_for"),
    "callbacks": (say("data.w_callback"), "callbacks", "created_at"),
}


def _days(count: int) -> str:
    return text("data.days_one" if count == 1 else "data.days_many", n=count)


def periods() -> list[tuple[str, str]]:
    """The deletion periods as the daily job applies them (docs/03
    "Löschkonzept"): every number is a setting, read here from the same place."""
    s = settings
    allergy = text("data.p_allergy_eod")
    if s.retention_allergy_note_days:
        allergy = text("data.p_allergy_days", days=_days(s.retention_allergy_note_days))
    after_call = "data.p_after_call"
    return [
        (
            text("data.p_recording"),
            text(after_call, days=_days(s.retention_recording_days)),
        ),
        (
            text("data.p_caller_id"),
            text(after_call, days=_days(s.retention_caller_id_days)),
        ),
        (
            text("data.p_guest_details"),
            text("data.p_after_date", days=_days(s.retention_guest_details_days)),
        ),
        (text("data.p_allergy"), allergy),
        (
            text("data.p_callback"),
            # From "done" by the team; a card nobody marked done (an open one,
            # or a duplicate migration 047 closed) counts from its creation.
            text("data.p_callback_when", days=_days(s.retention_callback_days)),
        ),
        (
            text("data.p_customers"),
            text("data.p_customers_when", days=_days(s.retention_customer_days)),
        ),
        (
            text("data.p_consent"),
            text("data.p_consent_when", years=s.retention_consent_log_years),
        ),
        (text("data.p_audit"), _days(s.retention_audit_log_days)),
        (
            text("data.p_requests"),
            text(
                "data.p_requests_when",
                months=s.retention_request_details_months,
                years=s.retention_request_log_years,
            ),
        ),
        (text("data.p_orders"), text("data.p_orders_when")),
    ]


def _left(deadline: date, today: date) -> tuple[str, bool]:
    days = (deadline - today).days
    if days < 0:
        return text("data.overdue", days=_days(-days)), True
    if days == 0:
        return text("data.expires_today"), True
    return text("data.days_left", days=_days(days)), days <= 7


def page(session: Session, tenant: Tenant, now: datetime) -> dict[str, Any]:
    """The page's context: the periods, the open requests by deadline, the
    newest answers. No verification note: that is shown with its request."""
    zone = tenant.timezone
    today = to_local(now, zone).date()
    open_rows = []
    for row in requests.open_requests(session, tenant.id):
        left, soon = _left(row.deadline, today)
        open_rows.append(
            {
                "reference": row.reference,
                "kind": KINDS.get(row.kind, row.kind),
                "received": f"{to_local(row.received_at, zone):{DAY}}",
                "deadline": f"{row.deadline:{DAY}}",
                "left": left,
                "soon": soon,
            }
        )
    answered = [
        {
            "reference": row.reference,
            "kind": KINDS.get(row.kind, row.kind),
            "outcome": OUTCOMES.get(row.outcome or "", DASH),
            "answered": f"{to_local(row.answered_at, zone):{DAY}}"
            if row.answered_at
            else DASH,
            "delete_after": f"{row.delete_after:{DAY}}" if row.delete_after else DASH,
        }
        for row in requests.answered_requests(session, tenant.id)
    ]
    return {
        "periods": periods(),
        "open": open_rows,
        "answered": answered,
        "seen": requests.log_token(session, tenant.id),
        "kinds": list(KINDS.items()),
        "channels": list(CHANNELS.items()),
        "today": today.isoformat(),
        "note_max": requests.NOTE_MAX,
        "note_months": settings.retention_request_details_months,
    }


def request_context(
    session: Session, tenant: Tenant, row: DataSubjectRequest, now: datetime
) -> dict[str, Any]:
    """One request as its sheet shows it, with what can still be done to it."""
    zone = tenant.timezone
    left, soon = _left(row.deadline, to_local(now, zone).date())
    return {
        "reference": row.reference,
        "kind_code": row.kind,
        "kind": KINDS.get(row.kind, row.kind),
        "channel": CHANNELS.get(row.channel, row.channel),
        "received": f"{to_local(row.received_at, zone):{DAY}}",
        "deadline": f"{row.deadline:{DAY}}",
        "left": left,
        "soon": soon,
        "note": row.verification_note,
        "is_open": row.answered_at is None,
        "outcome": OUTCOMES.get(row.outcome or "", DASH),
        "can_extend": requests.can_extend(row, zone, now),
        "runs_on_server": row.kind in requests.RUN_ACTIONS,
        "has_run": requests.has_run(session, row),
        "outcomes": list(OUTCOMES.items()),
        "day_fields": DAY_FIELDS,
    }


def typed(form: dict[str, str]) -> tuple[requests.Details, list[uuid.UUID]]:
    """The details the owner typed for one person, and the rows the guest
    confirmed (the ticked boxes). `InvalidInput` with its sentence for a field
    nobody can read; who the person is, is decided by `requests.verify`."""
    if any(len(form.get(name, "")) > FIELD_MAX for name in DETAIL_FIELDS):
        raise InvalidInput("a field is too long", say=str(TOO_MUCH))
    if any(requests.NUL in form.get(name, "") for name in DETAIL_FIELDS):
        # The postal code is compared in the database, which takes no NUL.
        raise InvalidInput("a field holds a NUL", say=str(BAD_SIGN))
    try:
        days = tuple(
            date.fromisoformat(text)
            for text in (form.get(name, "").strip() for name in DAY_FIELDS)
            if text
        )
    except ValueError:
        raise InvalidInput("a day is no date", say=str(BAD_DAY)) from None
    phones = tuple(
        part.strip()
        for part in re.split(r"[,;\n]+", form.get("nummern", ""))
        if part.strip()
    )
    ticked = [key[len(CLAIM) :] for key in form if key.startswith(CLAIM)]
    if len(phones) > PHONES_MAX or len(ticked) > CLAIMS_MAX:
        raise InvalidInput("too many numbers or rows", say=str(TOO_MUCH))
    try:
        for phone in phones:
            normalize_phone(phone)
    except InvalidInput:
        raise InvalidInput("a number is unreadable", say=str(BAD_PHONE)) from None
    try:
        claimed = [uuid.UUID(text) for text in ticked]
    except ValueError:
        raise InvalidInput("a claim is no id", say=requests.SAY_CLAIM) from None
    details = requests.Details(
        name=form.get("name", ""),
        days=days,
        street=form.get("strasse", "").strip() or None,
        house_number=form.get("hausnummer", "").strip() or None,
        postal_code=form.get("plz", "").strip() or None,
        phones=phones,
    )
    return details, claimed


def sent_back(form: dict[str, str]) -> dict[str, str]:
    """The typed details for the form shown again, each cut to what its field
    holds. Only into the answer of this request, which no cache keeps."""
    return {name: form.get(name, "")[:FIELD_MAX] for name in DETAIL_FIELDS}


def request_fields() -> dict[str, tuple[str, str]]:
    """The inputs of a new request by key: id and name, in this request's
    language."""
    return {key: (anchor, str(name)) for key, (anchor, name) in REQUEST_FIELDS.items()}


def request_errors(faults: dict[str, str]) -> dict[str, str]:
    """The domain's faults of a new request by the inputs of its form."""
    return {REQUEST_INPUTS.get(key, key): say for key, say in faults.items()}


def words(exc: AppError) -> str:
    """A refusal in the owner's words; never the message, which is for a log."""
    return exc.say or str(FAILED)


def _text(key: str, value: Any, zone: str) -> str:
    if value is None or value == "" or value == []:
        return DASH
    if isinstance(value, datetime):
        return f"{to_local(value, zone):{MOMENT}}"
    if isinstance(value, date):
        return f"{value:{DAY}}"
    if key.endswith("_cents") and isinstance(value, int):
        return euro(value)
    if key == "duration_seconds" and isinstance(value, int):
        return duration(value)
    if key == "items":
        return "; ".join(_item(line) for line in value)
    if key in CODES:
        return str(CODES[key].get(str(value), str(value)))
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _item(line: dict[str, Any]) -> str:
    text = f"{line.get('quantity')} x {line.get('number') or ''} {line.get('dish')}"
    extras = [
        json.dumps(line["options"], ensure_ascii=False, default=str)
        if line.get("options")
        else "",
        str(line.get("note") or ""),
    ]
    more = ", ".join(extra for extra in extras if extra)
    return " ".join(f"{text} ({more})".split()) if more else " ".join(text.split())


def _labelled(
    row: dict[str, Any], fields: tuple[tuple[str, Say], ...], zone: str
) -> list[tuple[str, str]]:
    return [(str(label), _text(key, row.get(key), zone)) for key, label in fields]


def found(
    copy: dict[str, Any], tenant: Tenant, claimed: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """`requests.access_copy` for the page: the person's rows part by part, the
    rows only the guest can confirm, and what stops an erasure. `claimed` are
    the rows the guest confirmed: they count as the person's now, and the page
    keeps their boxes ticked, so the next check sends them again and the owner
    sees which ones to name to the operator."""
    zone = tenant.timezone
    person = copy["copy"]
    sections = [
        {
            "title": str(title),
            "rows": [_labelled(row, fields, zone) for row in person[key]],
        }
        for key, title, fields in COPY
        if person.get(key)
    ]
    ask = copy["ask_the_guest"]
    ask_calls = [
        {
            "id": str(row["id"]),
            "fields": _labelled(row, CALL_FIELDS, zone),
            "recorded": bool(row.get("recorded")),
        }
        for row in ask["calls"]
    ]
    ask_callbacks = [
        {
            "id": str(row["id"]),
            "fields": _labelled(row, CALLBACK_FIELDS, zone),
        }
        for row in ask["callbacks"]
    ]
    confirmed = [
        {
            "id": str(row["id"]),
            "word": str(word),
            "fields": _labelled(row, fields, zone),
        }
        for key, word, fields in (
            ("calls", say("data.w_call"), CALL_FIELDS),
            ("callbacks", say("data.w_callback"), CALLBACK_FIELDS),
        )
        for row in person[key]
        if str(row["id"]) in claimed
    ]
    blocking = []
    for row in copy["open_rows"]:
        word, part, moment = OPEN_WORDS.get(row["table"], (row["table"], "", ""))
        word = str(word)
        match = next(
            (r for r in person.get(part, []) if r.get("id") == row["row_id"]), None
        )
        when = _text(moment, match.get(moment), zone) if match else DASH
        blocking.append(
            text("data.blocking_at", word=word, when=when) if match else word
        )
    return {
        "sections": sections,
        "ask_calls": ask_calls,
        "ask_callbacks": ask_callbacks,
        "confirmed": confirmed,
        "objections": list(ask["recognition_objections"]),
        "blocking": blocking,
    }
