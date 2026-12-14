"""Tool name → `domain` function, with timing (docs/11 §agent).

The direct counterpart to `api/tools/*.py`, but without the HTTP detour:
`agent/` may use `domain/`, never `tools/` (docs/11 §2). Validation, error
translation and the entry in `calls.tool_calls` (docs/04 §Gemeinsame Regeln)
therefore run here once more, instead of going through FastAPI and the
middleware in `core/tool_log.py`.
"""

import contextlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import EllipsisType
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from api.config import settings
from api.core.errors import (
    AppError,
    DishGone,
    DishOffMenu,
    InvalidInput,
    TeamDecides,
)
from api.core.ids import idempotency_key
from api.core.logging import get_logger, log
from api.core.time import to_utc, tz
from api.core.tool_log import append_tool_call
from api.db import bounded_by
from api.domain.callbacks import create_callback, transfer_to_team
from api.domain.confirm import confirm
from api.domain.customers import normalize_phone, recognize
from api.domain.delivery import check_delivery
from api.domain.menu import get_item_details, search_menu
from api.domain.menu.items import card_format
from api.domain.menu.search import (
    CLEAR_MATCHES,
    position_parts,
    say_understood,
)
from api.domain.menu.wishes import ALLERGY_NOTE
from api.domain.ordering import draft_order
from api.domain.reservations import check_slot, create_reservation
from api.domain.status import get_service_status
from api.models import Tenant
from api.schemas.callbacks import CreateCallbackRequest
from api.schemas.confirm import ConfirmRequest
from api.schemas.customers import FindCustomerRequest
from api.schemas.delivery import CheckDeliveryRequest
from api.schemas.menu import ItemDetailsRequest, SearchMenuRequest, SearchResult, Wish
from api.schemas.orders import DraftOrderRequest
from api.schemas.reservations import CheckSlotRequest, CreateReservationRequest
from api.schemas.transfer import TransferToTeamRequest

logger = get_logger("api.agent.dispatch")

Adapter = Callable[
    [Session, uuid.UUID, uuid.UUID, dict[str, Any], datetime | None], BaseModel
]


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    say: str | None = None
    error_code: str | None = None
    # Why the core refused a call (guards.py). For the model, never spoken.
    hint: str | None = None


def _status(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
) -> BaseModel:
    return get_service_status(session, tenant_id, now=now)


def in_local_time(
    session: Session, tenant_id: uuid.UUID, args: dict[str, Any]
) -> dict[str, Any]:
    """A `reserved_for` without an offset is the restaurant's local time, the
    time the state gives the model (`now`), read the way `core/time.to_utc`
    reads one from the GUI. A real model sent "2026-09-15T20:00:00", the tool
    refused it for the missing time zone, the model asked the guest for one,
    and a table the team decides on never reached the team (eval
    reservierung_0035, 22.10.2026). Anything that is no such text is left to
    the validation, which names the field: a date without a time (never
    midnight), a moment the local zone moves off the calendar, and a wall time
    the zone does not have or has twice, as 02:30 on the nights the clocks
    change: one would become another hour, the other is a guess between two
    (Codex PR #347)."""
    when = args.get("reserved_for")
    if not isinstance(when, str) or not ("T" in when or " " in when.strip()):
        return args
    try:
        moment = datetime.fromisoformat(when)
    except ValueError:
        return args
    tenant = session.get(Tenant, tenant_id)
    zone = tenant.timezone if tenant else settings.tenant_timezone
    local = tz(zone)
    if moment.tzinfo is not None:
        # `now` carries today's offset, and a model copies it onto the evening
        # after a clock change: 19:00+01:00 on 29 March is 20:00 there. An
        # offset the zone has on another day of that year but not at this wall
        # time is the wall time the guest said (#681); any other stays, and so
        # does UTC: a zone with a UTC winter (London) cannot tell the two apart.
        # shortcut: such a zone keeps the copied-offset error, fix if one signs up.
        offset = moment.utcoffset()
        wall = moment.replace(tzinfo=None)
        try:
            here = {wall.replace(tzinfo=local, fold=f).utcoffset() for f in (0, 1)}
            year = {datetime(wall.year, m, 1, tzinfo=local).utcoffset() for m in (1, 7)}
        except (OverflowError, ValueError):
            return args
        if not offset or offset in here or offset not in year:
            return args
        moment = wall
    try:
        if (
            moment.replace(tzinfo=local, fold=0).utcoffset()
            != moment.replace(tzinfo=local, fold=1).utcoffset()
        ):
            return args
        return {**args, "reserved_for": to_utc(moment, zone).isoformat()}
    except OverflowError:
        return args


def _check_slot(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
) -> BaseModel:
    args = in_local_time(session, tenant_id, args)
    req = CheckSlotRequest(call_id=call_id, tenant_id=tenant_id, **args)
    return check_slot(
        session,
        req.tenant_id,
        req.reserved_for,
        req.party_size,
        now=now,
        call_id=req.call_id,
    )


# Placeholder until the key from the validated request is known.
_PENDING = "pending"
_KEY_EXCLUDE = {"idempotency_key", "call_id", "tenant_id"}


def _with_derived_key[R: (CreateReservationRequest, DraftOrderRequest)](
    req: R, tool: str
) -> R:
    """The key from the **validated** request of the same call, never from the
    model. Built from every stored field: a changed note ("mit Hochstuhl") is
    a new draft. Built from the canonical form: `options: []` and an omitted
    field are the same, so a model retry does not create a second draft (open
    points from PR #127, T-4.10)."""
    canonical = json.dumps(
        _canonical(req).model_dump(mode="json", exclude=_KEY_EXCLUDE), sort_keys=True
    )
    key = idempotency_key(req.call_id, tool, canonical)
    return req.model_copy(update={"idempotency_key": key})


def _canonical[R: (CreateReservationRequest, DraftOrderRequest)](req: R) -> R:
    """Same details, same form: phone number in E.164, time in UTC - otherwise
    "07221 5551234" would be a second draft (review PR #139)."""
    if isinstance(req, CreateReservationRequest):
        return req.model_copy(
            update={
                "phone": _e164(req.phone),
                "reserved_for": req.reserved_for.astimezone(UTC),
            }
        )
    customer = req.customer.model_copy(update={"phone": _e164(req.customer.phone)})
    return req.model_copy(update={"customer": customer})


def _e164(phone: str) -> str:
    try:
        return normalize_phone(phone)
    except AppError:
        return phone


def _create_reservation(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
) -> BaseModel:
    # The code decides the key, never the model (CLAUDE.md §2 rule 1): always
    # derived from the same inputs of the same call, so a model retry with
    # identical details does not book twice. There is no key from the model -
    # invented or reused, it would fetch someone else's transaction (Codex PR
    # #127, P1).
    local = in_local_time(session, tenant_id, args)
    rest = {k: v for k, v in local.items() if k != "idempotency_key"}
    req = _with_derived_key(
        CreateReservationRequest(
            call_id=call_id, tenant_id=tenant_id, idempotency_key=_PENDING, **rest
        ),
        "create_reservation",
    )
    return create_reservation(session, req, now=now)


def _confirm(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
) -> BaseModel:
    # The key only goes into the log; still from the code, never from the model.
    key = idempotency_key(call_id, "confirm", args.get("entity"), args.get("entity_id"))
    rest = {k: v for k, v in args.items() if k != "idempotency_key"}
    req = ConfirmRequest(
        call_id=call_id, tenant_id=tenant_id, idempotency_key=key, **rest
    )
    return confirm(session, req, now=now)


def _create_callback(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
) -> BaseModel:
    req = CreateCallbackRequest(call_id=call_id, tenant_id=tenant_id, **args)
    return create_callback(session, req, now=now)


def _transfer(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
) -> BaseModel:
    req = TransferToTeamRequest(call_id=call_id, tenant_id=tenant_id, **args)
    return transfer_to_team(session, req, now=now)


class PositionResult(BaseModel):
    """Ein Teil eines Satzes mit mehreren Positionen, je Teil gesucht."""

    query: str
    ok: bool
    match_type: str | None = None
    results: list[dict[str, Any]] = Field(default_factory=list)
    # Wish for this part (T-4.10): "ohne Karotten", an option of the menu, ...
    wish: dict[str, Any] | None = None
    error_code: str | None = None
    say: str | None = None


# An allergy said in a sentence with several dishes belongs to none of them
# by its place in the sentence; the guest is asked (Maxi, 27.11.2026, #1067).
SAY_ALLERGY_SCOPE = "Gilt dies für alle Speisen oder für eine einzelne?"


class PositionsResult(BaseModel):
    match_type: str = "positions"
    positions: list[PositionResult]
    # Repeats at once what was clearly understood (Maxi, PR #127), then the
    # sentence of every part not taken, its questions last (#1115). Each
    # part keeps its own say as well.
    say: str | None = None
    # The allergy of the sentence when it named several dishes: on no
    # position, `say` asks SAY_ALLERGY_SCOPE, last, the answer decides its
    # dishes.
    allergy: dict[str, Any] | None = None


def _search_menu(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
    in_cart: Collection[str] = (),
) -> BaseModel:
    """One sentence, one position (docs/04 §search_menu): if the guest names
    several, the sentence is split here and each part is searched. Over HTTP,
    search_menu answers that with ambiguous; the agent gets all parts in one go
    instead. A part without a hit stays visible with error_code and say instead
    of silently dropping out. `in_cart`: the menu_item_ids of the order as it
    stands, so that an allergy said with one dish while the order holds
    another is asked about like one said with several (#1084)."""
    req = SearchMenuRequest(call_id=call_id, tenant_id=tenant_id, **args)
    # Read the menu once per tool call, not per part (code review PR #155).
    card = card_format(session, tenant_id)
    parts = position_parts(session, tenant_id, req.query, now=now, card=card)
    founds: list[SearchResult | AppError] = []
    if len(parts) <= 1:
        # Already split: search_menu does not check again (review PR #139).
        # The one part as `position_parts` made it: an allergy said in front
        # of a card number stands behind its dish there, while the sentence
        # as said holds "more next to the number" and asks (#1130, finding 6).
        found = search_menu(
            session,
            tenant_id,
            parts[0] if parts else req.query,
            req.max_results,
            now=now,
            split_check=False,
            card=card,
        )
        # A dish that is out takes no scope question: the guest hears that it
        # is out and what is left, as before (#1084 review).
        out = bool(found.results) and found.results[0].sold_out
        if out or _allergy_to_place([found], in_cart) is None:
            if _repeats(found):
                echo = say_understood(
                    [(found.match_type, found.results[0], found.wish)], req.query
                )
                # An allergy is repeated as well; its sentence from the domain
                # follows.
                return found.model_copy(update={"say": _join(echo, found.say)})
            return found
        # Its allergy waits for its dishes, as in a sentence of several.
        parts, founds = [req.query], [found]
    else:
        for part in parts:
            try:
                founds.append(
                    search_menu(
                        session, tenant_id, part, req.max_results, now=now, card=card
                    )
                )
            except AppError as exc:
                founds.append(exc)
    positions = []
    understood = []
    # Mandatory sentences of the parts: "kann ich nicht anbieten" and the note
    # about the allergy belong in the answer's sentence, otherwise they would
    # be lost in a list (Codex PR #139, P1).
    notices: list[str] = []
    # The model speaks the result's own `say` word for word and keeps
    # nothing from it but `last_say`, so the sentence of a part not taken
    # (not on the card, unclear, sold out) must be in it, or it is never
    # heard (#1115, option A, Maxi 12.12.2026). Told or asked by where it
    # comes from, never by a "?": the repeat and a wish's sentence carry the
    # guest's words.
    told: list[str] = []
    asked: list[str] = []
    wish_asks: list[str] = []
    # An allergy without its ingredient: the model asks what it is against,
    # and the guest's next words answer that alone, so no part asks beside
    # it (Codex PR #139, P1); those wait in their positions, as before #1115.
    ingredient_asked = False
    scope = _allergy_to_place(founds, in_cart)
    allergy = None
    if scope is not None:
        unplaced = founds[scope]
        assert isinstance(unplaced, SearchResult) and unplaced.wish is not None
        kept, allergy = _split_allergy(unplaced.wish)
        # The allergy's sentence about the dish goes, a sold-out one stays.
        say = unplaced.say if unplaced.results[0].sold_out else None
        founds[scope] = unplaced.model_copy(update={"wish": kept, "say": say})
    for part, got in zip(parts, founds, strict=True):
        if isinstance(got, AppError):
            positions.append(
                PositionResult(query=part, ok=False, error_code=got.code, say=got.say)
            )
            asked.append(got.say or "")
            continue
        found = got
        if _repeats(found):
            understood.append((found.match_type, found.results[0], found.wish))
        # Sold out has its own sentence in the part, told below; not again
        # among the sentences of the wishes (review PR #139).
        sold_out = bool(found.results) and found.results[0].sold_out
        # Ambiguous: the choice comes first, asked in the part; the wish counts
        # afterwards. Otherwise the choice would appear twice (Codex and
        # review PR #139).
        settled = not sold_out and found.match_type in CLEAR_MATCHES
        # A dish that is out as well: the model may still ask (#1115 sweep).
        # Not an unclear one, whose choice comes first (Codex PR #139).
        ingredient_asked |= (
            found.match_type in CLEAR_MATCHES
            and found.wish is not None
            and found.wish.kind == "allergy"
            and not found.wish.ingredient
        )
        if (
            settled
            and found.wish is not None
            and found.wish.kind in ("unknown", "allergy", "open")
        ):
            # The group of an option in two groups is asked (`say_for_wish`).
            kind = found.wish.kind
            (wish_asks if kind == "open" else notices).append(found.say or "")
        elif not settled:
            # Sold out tells what is left; several hits ask for the choice.
            (told if sold_out else asked).append(found.say or "")
        positions.append(
            PositionResult(
                query=part,
                ok=True,
                match_type=found.match_type,
                results=[hit.model_dump(mode="json") for hit in found.results],
                wish=found.wish.model_dump() if found.wish else None,
                say=found.say,
            )
        )
    return PositionsResult(
        positions=positions,
        say=_told_then_asked(
            [say_understood(understood, req.query), *notices, *told],
            # The core asks the scope (Maxi, 27.11.2026, #1067), last: a dish
            # still open first (Codex PR #1082).
            [
                # Each group question once, as before #1115.
                *dict.fromkeys(wish_asks),
                *([] if ingredient_asked else asked),
                SAY_ALLERGY_SCOPE if allergy else None,
            ],
        ),
        allergy=allergy.model_dump() if allergy else None,
    )


def _told_then_asked(told: list[str | None], asked: list[str | None]) -> str | None:
    """Every sentence that tells, in order and each once (the same dish
    sold out twice, two notes), then every one that asks, in order, so the
    sentence ends in a question the guest answers. One question as a rule
    (one part open); several only when several parts are: none is held back
    or merged, as nothing would carry it to the next turn (deep review of
    #1115). Two parts that ask alike ask twice."""
    return _join(*dict.fromkeys(s for s in told if s), *(s for s in asked if s))


def _split_allergy(wish: Wish) -> tuple[Wish | None, Wish]:
    """A removal said with the allergy is its dish's own ("die 23 ohne
    Zwiebeln, ich habe eine Erdnussallergie"): it stays on the position, only
    the allergy waits for its dishes (Codex PR #1082)."""
    if wish.ingredient:
        alone = ALLERGY_NOTE.format(ingredient=wish.ingredient)
        removal = wish.text.removeprefix(alone).lstrip(". ") or None
        allergy = wish.model_copy(update={"text": alone, "note": None})
    else:
        removal, allergy = wish.note, wish.model_copy(update={"note": None})
    return (Wish(text=removal, kind="note") if removal else None), allergy


def _allergy_to_place(
    founds: Sequence[SearchResult | AppError], in_cart: Collection[str] = ()
) -> int | None:
    """The part whose allergy must not stay on its dish: the only allergy of a
    sentence when more than one dish is in play, named in it ("die 23 und die
    13 mit Erdnussallergie", "Pho Bo und die 23, ich habe eine
    Erdnussallergie") or already in the order (`in_cart`, "die 13, ich habe
    eine Erdnussallergie" after "die 23", #1084). Where it stands says nothing
    about whose dishes it is for."""
    clear = {
        i: f
        for i, f in enumerate(founds)
        if isinstance(f, SearchResult) and f.match_type in CLEAR_MATCHES and f.results
    }
    allergic = [
        i for i, f in clear.items() if f.wish is not None and f.wish.kind == "allergy"
    ]
    named = {str(f.results[0].menu_item_id) for f in clear.values()}
    dishes = len(clear) + bool({str(i) for i in in_cart} - named)
    return allergic[0] if dishes > 1 and len(allergic) == 1 else None


def _repeats(found: SearchResult) -> bool:
    """Is the hit repeated at once? Only a clear one that is not sold out; a
    wish the menu does not know has its own sentence (D8), an allergy is
    repeated as well (T-4.10)."""
    if found.match_type not in CLEAR_MATCHES or not found.results:
        return False
    if found.results[0].sold_out:
        return False
    if found.wish is not None:
        return found.wish.kind != "unknown"
    return found.say is None


def _join(*parts: str | None) -> str | None:
    joined = " ".join(p for p in parts if p)
    return joined or None


def _item_details(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
) -> BaseModel:
    req = ItemDetailsRequest(call_id=call_id, tenant_id=tenant_id, **args)
    return get_item_details(
        session, tenant_id, req.menu_item_id, req.allergen_question, now=now
    )


def _draft_order(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
    pending: uuid.UUID | EllipsisType | None = ...,
) -> BaseModel:
    # As with create_reservation: the key comes from the details of the same
    # call. A model retry with the same positions does not create a second
    # draft; a correction (other quantity, other option) gives a new draft
    # with a new readback.
    rest = {k: v for k, v in args.items() if k != "idempotency_key"}
    # As with create_reservation, never the model's key (Codex PR #127).
    req = _with_derived_key(
        DraftOrderRequest(
            call_id=call_id, tenant_id=tenant_id, idempotency_key=_PENDING, **rest
        ),
        "draft_order",
    )
    return draft_order(session, req, now=now, pending=pending)


def _check_delivery(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
) -> BaseModel:
    req = CheckDeliveryRequest(call_id=call_id, tenant_id=tenant_id, **args)
    return check_delivery(session, req.tenant_id, req.postal_code, now)


def _find_customer(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    args: dict[str, Any],
    now: datetime | None,
) -> BaseModel:
    """Recognition goes by the number the call came from, never by one a model
    writes: it could read out who stands behind any number (L12). A caller ID
    that is withheld or no number recognizes nobody."""
    req = FindCustomerRequest(call_id=call_id, tenant_id=tenant_id, **args)
    return recognize(session, req.tenant_id, req.call_id, req.guest_name)


TOOLS: dict[str, Adapter] = {
    "get_service_status": _status,
    "check_slot": _check_slot,
    "create_reservation": _create_reservation,
    "confirm": _confirm,
    "create_callback": _create_callback,
    "transfer_to_team": _transfer,
    "search_menu": _search_menu,
    "get_item_details": _item_details,
    "draft_order": _draft_order,
    "check_delivery": _check_delivery,
    "find_customer": _find_customer,
}


def dispatch(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    name: str,
    args: dict[str, Any],
    *,
    now: datetime | None = None,
    pending_order: uuid.UUID | EllipsisType | None = ...,
    seconds_left: float | None = None,
    in_cart: Collection[str] = (),
) -> ToolResult:
    """`pending_order`: the order the conversation holds for a yes, None for
    none; it decides whether `draft_order` may replay a stored draft (#952).
    The default is a caller without a conversation. `seconds_left`: what is
    left of the guest's turn, which bounds the tool's waits on the phone
    line (`db.bounded_by`), the statements of its log entry included.
    `in_cart`: the menu_item_ids of the conversation's order, for
    `search_menu` (#1084)."""
    started = time.perf_counter()
    adapter = TOOLS.get(name)
    # Call and tenant come from the code, never from the model. A real model
    # passes them because the tool reference lists them for the HTTP path; an
    # invented value must neither crash the adapter (two values for one
    # keyword) nor point a tool at another call or tenant.
    args = {k: v for k, v in args.items() if k not in ("call_id", "tenant_id")}
    hint = None
    try:
        if adapter is None:
            raise InvalidInput(f"unbekanntes Tool: {name}")
        try:
            with bounded_by(session, seconds_left):
                result = (
                    _draft_order(session, call_id, tenant_id, args, now, pending_order)
                    if adapter is _draft_order
                    else _search_menu(session, call_id, tenant_id, args, now, in_cart)
                    if adapter is _search_menu
                    else adapter(session, call_id, tenant_id, args, now)
                )
        except ValidationError as exc:
            hint = validation_hint(exc)
            raise InvalidInput(str(exc)) from exc
        outcome = ToolResult(
            ok=True,
            data=result.model_dump(mode="json"),
            say=getattr(result, "say", None),
        )
    except AppError as exc:
        # Like `get_db` in `api/db.py` on an HTTP error: here the session lives
        # for the whole call instead of being fresh per tool call, and a
        # rollback keeps an uncommitted remainder of a failed domain call from
        # being carried into the next tool call.
        session.rollback()
        outcome = ToolResult(
            ok=False,
            # `create_reservation` for a table the team decides on (#252): the
            # same signal as on `check_slot`, for the loop, which hands the
            # wish over on it. A model that skipped the check ends with the
            # team too.
            data=_refusal_data(exc),
            say=exc.say,
            error_code=exc.code,
            hint=hint,
        )

    elapsed = time.perf_counter() - started
    left = None if seconds_left is None else seconds_left - elapsed
    _log_call(
        session, call_id, tenant_id, name, round(elapsed * 1000, 1), outcome, left
    )
    return outcome


def validation_hint(exc: ValidationError) -> str:
    """Which field and what is wrong with it, never the value. A bare
    `invalid_input` gives a model nothing to act on: it repeats the call
    instead of asking the guest for what is missing."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
        for error in exc.errors()
    )


def log_refused(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    name: str,
    refused: ToolResult,
    *,
    seconds_left: float | None = None,
) -> None:
    """A call the core refused before it reached its tool (guards.py) stands in
    `calls.tool_calls` like any other failed call: the log shows what the model
    tried, not only what was let through. `seconds_left` as for `dispatch`."""
    _log_call(session, call_id, tenant_id, name, 0.0, refused, seconds_left)


def log_core_call(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    name: str,
    *,
    seconds_left: float | None = None,
) -> None:
    """A step the core carried out itself, no tool of `TOOLS`
    (`loop.DECLINE_CALL`), in `calls.tool_calls` like a tool that went
    through."""
    _log_call(session, call_id, tenant_id, name, 0.0, ToolResult(ok=True), seconds_left)


# Names the core logs under that are no tool: `loop.CART`, `loop.SAY` and
# `loop.DECLINE_CALL` (loop imports this module, not the other way round).
_CORE_NAMES = frozenset({"cart", "say", "decline_call"})

# A plain entry takes about a millisecond; the guest waits at most this past
# the deadline for one, and a lock on the call's row costs the entry instead.
_LOG_FLOOR_SECONDS = 0.1


def _refusal_data(exc: AppError) -> dict[str, Any]:
    """What the core reads from a refusal; the model never sees it
    (`loop._tool_result_as_input`)."""
    if isinstance(exc, DishGone | DishOffMenu):
        # The dish that went out, which the core drops from the order (#1184).
        return {"menu_item_id": str(exc.menu_item_id)}
    return {"team_callback": True} if isinstance(exc, TeamDecides) else {}


def _log_call(
    session: Session,
    call_id: uuid.UUID,
    tenant_id: uuid.UUID,
    name: str,
    duration_ms: float,
    outcome: ToolResult,
    seconds_left: float | None = None,
) -> None:
    """`seconds_left`: what is left of the guest's turn on the phone line. The
    entry's statements wait no longer, so a lock on the call's row does not
    keep the guest past the deadline; a cut entry is lost, the answer not. A
    pool checkout or reconnect keeps the line's bound (docs/24). A tool cut
    at the deadline has nothing left: its entry gets `_LOG_FLOOR_SECONDS`."""
    # A name the model made up can hold a guest's sentence, health words too
    # (L13): only a tool's or the core's own name is kept.
    logged = name if name in TOOLS or name in _CORE_NAMES else "unknown_tool"
    entry = {"name": logged, "duration_ms": duration_ms, "ok": outcome.ok}
    if outcome.error_code:
        entry["error_code"] = outcome.error_code
    left = None if seconds_left is None else max(seconds_left, _LOG_FLOOR_SECONDS)
    try:
        with bounded_by(session, left):
            append_tool_call(session, str(call_id), str(tenant_id), entry)
    except Exception:  # noqa: BLE001 - logging must never break the answer
        # The failed statement leaves the transaction aborted, and the next
        # one of the turn would fail too, after a booking that stands (ultra
        # review on PR #298). Nothing more is lost by it: what was not
        # committed went with the failed statement. A rollback that fails
        # too means a lost connection, which the next statement reports; the
        # answer still goes out (Codex on PR #310).
        with contextlib.suppress(Exception):
            session.rollback()
        log(
            logger,
            logging.WARNING,
            "tool_calls nicht geschrieben",
            call_id=str(call_id),
        )
