"""Pages and HTMX fragments of the operations view (docs/06 §3, docs/11 §gui).

The GUI is an entry layer: it may use `domain/` but contains no domain logic
itself (docs/11 §1). What is here is selection and presentation.

Access: in stage 1 the reverse proxy protects the path `/gui/*` (basic auth
or VPN, docs/13 §Caddy), not the application. That is why there is
deliberately no token dependency here - a browser sends no bearer header.
"""

import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.core.errors import AppError
from api.core.logging import get_logger
from api.core.time import to_local
from api.db import SessionLocal, get_db
from api.domain.callbacks import list_open, mark_done
from api.domain.menu import sold_out as dishes
from api.domain.ordering import board as order_board
from api.domain.ordering import correction
from api.domain.reservations import list_today
from api.domain.status import config as switches
from api.gui import orders_view
from api.gui.sse import today_event_stream
from api.models import ServiceConfig, Tenant

TEMPLATES = Path(__file__).parent / "templates"
STATIC = Path(__file__).parent / "static"

templates = Jinja2Templates(directory=str(TEMPLATES))
router = APIRouter(prefix="/gui", tags=["gui"])
logger = get_logger("api.gui.router")

NO_TENANT = "Keine Betriebsdaten gefunden. Bitte das Team benachrichtigen."
SWITCH_FAILED = "Umschalten hat nicht geklappt. Bitte nochmal tippen."
# The buttons of the header (docs/06 §3). Only these steps come from the tablet.
WAIT_STEP = 15
# Address in the header -> service in service_config (T-3.6).
WAIT_SERVICES = {"abholung": "pickup", "lieferung": "delivery"}

# The dot of the header: colour alone is never enough, the text is next to it
# (docs/06 §1 rule 4, §3 Kopfzeile).
MODE_LABELS = {
    "primary": ("ok", "KI nimmt an"),
    "overflow": ("warn", "KI springt ein"),
    "paused": ("danger", "KI ist aus"),
    "shadow": ("warn", "KI hört mit"),
}


def _tenant(session: Session) -> Tenant | None:
    """Stage 1 runs one tenant. The oldest one is it (as in sim/session.py)."""
    return session.scalars(select(Tenant).order_by(Tenant.created_at)).first()


def _tenant_snapshot() -> tuple[uuid.UUID | None, str]:
    """Tenant and time zone in a session of its own, closed immediately."""
    session = SessionLocal()
    try:
        tenant = _tenant(session)
        if tenant is None:
            return None, "UTC"
        return tenant.id, tenant.timezone
    finally:
        session.close()


def _clock(value: datetime, tz_name: str) -> str:
    return to_local(value, tz_name).strftime("%H:%M")


def _today_rows(session: Session, tenant: Tenant) -> list[dict]:
    return [
        {
            "id": str(row.reservation_id),
            "time": _clock(row.reserved_for, tenant.timezone),
            "party_size": row.party_size,
            "guest_name": row.guest_name,
            "phone": row.phone,
            "note": row.note,
        }
        for row in list_today(session, tenant.id, tenant.timezone)
    ]


# Reason for the callback in the team's words (docs/06 §1 rule 2), never the code value.
CALLBACK_LABELS = {
    "complaint": ("danger", "Beschwerde"),
    "not_understood": ("warn", "Nicht verstanden"),
    "human_requested": ("accent", "Will Mitarbeiter sprechen"),
    "out_of_scope": ("accent", "Anderes Anliegen"),
}


def _callback_rows(session: Session, tenant: Tenant) -> list[dict]:
    rows = []
    for cb in list_open(session, tenant.id):
        tone, label = CALLBACK_LABELS.get(cb.reason, ("accent", "Rückruf"))
        rows.append(
            {
                "id": str(cb.callback_id),
                "time": _clock(cb.created_at, tenant.timezone),
                "phone": cb.phone,
                "reason": cb.reason,
                "summary": cb.summary,
                "tone": tone,
                "label": label,
            }
        )
    return rows


def _order_rows(session: Session, tenant: Tenant) -> list[dict]:
    return [
        orders_view.card(o, tenant.timezone)
        for o in order_board.list_new(session, tenant.id, tenant.timezone)
    ]


def _header(session: Session, tenant: Tenant) -> dict:
    """Values of the header, always fresh from service_config."""
    config = session.get(ServiceConfig, tenant.id)
    base = {
        "tenant": tenant,
        "wait_step": WAIT_STEP,
        "wait_min": switches.MIN_WAIT_MINUTES,
        "wait_max": switches.MAX_WAIT_MINUTES,
    }
    if config is None:
        return {
            **base,
            "mode_tone": "danger",
            "mode_label": "KI ist aus",
            "config": None,
        }
    tone, label = MODE_LABELS.get(config.call_mode, ("danger", "KI ist aus"))
    return {
        **base,
        "mode_tone": tone,
        "mode_label": label,
        "config": config,
        "sold_out_count": dishes.sold_out_count(session, tenant.id),
    }


def _require_htmx(hx_request: str | None = Header(default=None)) -> None:
    """Writing taps only from our own page.

    The proxy protects /gui/* with basic auth, and the browser sends that along
    even with a form from a foreign page. A foreign page may not set a custom
    header like HX-Request without CORS clearance - that is enough here as
    protection against forged clicks, without a token in the form.
    """
    if hx_request != "true":
        raise HTTPException(status_code=403, detail="Nur aus der Betriebsansicht")


def _switch(
    request: Request, session: Session, change: Callable[[uuid.UUID], object]
) -> HTMLResponse:
    """Flip a switch and return the new header."""
    tenant = _tenant(session)
    if tenant is None:
        return templates.TemplateResponse(
            request, "fragments/kopfzeile.html", {"header_problem": NO_TENANT}, 503
        )
    status = 200
    problem = None
    try:
        change(tenant.id)
    except AppError as exc:
        session.rollback()
        logger.warning("Kopfzeile nicht umgeschaltet: %s", exc.message)
        status, problem = 409, SWITCH_FAILED
    return templates.TemplateResponse(
        request,
        "fragments/kopfzeile.html",
        {**_header(session, tenant), "header_problem": problem},
        status,
    )


@router.get("", response_class=HTMLResponse, include_in_schema=False)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def betrieb(request: Request, session: Session = Depends(get_db)) -> HTMLResponse:
    """Operations view for the tablet."""
    tenant = _tenant(session)
    if tenant is None:
        return templates.TemplateResponse(
            request, "betrieb/index.html", {"problem": NO_TENANT, "today": []}, 503
        )
    return templates.TemplateResponse(
        request,
        "betrieb/index.html",
        {
            "tenant": tenant,
            "today": _today_rows(session, tenant),
            "callbacks": _callback_rows(session, tenant),
            "orders": _order_rows(session, tenant),
            **_header(session, tenant),
        },
    )


@router.get("/fragments/heute", response_class=HTMLResponse, include_in_schema=False)
def heute_fragment(
    request: Request, session: Session = Depends(get_db)
) -> HTMLResponse:
    """Only the list of the column "Heute". The page fetches it after every event."""
    tenant = _tenant(session)
    if tenant is None:
        return templates.TemplateResponse(
            request, "fragments/heute.html", {"problem": NO_TENANT, "today": []}, 503
        )
    return templates.TemplateResponse(
        request, "fragments/heute.html", {"today": _today_rows(session, tenant)}
    )


@router.get(
    "/fragments/kopfzeile", response_class=HTMLResponse, include_in_schema=False
)
def kopfzeile_fragment(
    request: Request, session: Session = Depends(get_db)
) -> HTMLResponse:
    """Only the header. The page fetches it after every "header" event."""
    tenant = _tenant(session)
    if tenant is None:
        return templates.TemplateResponse(
            request, "fragments/kopfzeile.html", {"header_problem": NO_TENANT}, 503
        )
    return templates.TemplateResponse(
        request, "fragments/kopfzeile.html", _header(session, tenant)
    )


@router.post(
    "/kopfzeile/ki-pausieren",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def ki_pausieren(request: Request, session: Session = Depends(get_db)) -> HTMLResponse:
    """Emergency stop: one tap, no confirmation prompt (docs/06 §3)."""
    return _switch(request, session, lambda t: switches.pause_ai(session, t))


@router.post(
    "/kopfzeile/ki-einschalten",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def ki_einschalten(
    request: Request, session: Session = Depends(get_db)
) -> HTMLResponse:
    """The button asks for confirmation itself (hx-confirm), here it only switches."""
    return _switch(request, session, lambda t: switches.resume_ai(session, t))


@router.post(
    "/kopfzeile/lieferung/{state}",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def lieferung(
    request: Request, state: str, session: Session = Depends(get_db)
) -> HTMLResponse:
    if state not in ("an", "aus"):
        raise HTTPException(status_code=404)
    enabled = state == "an"
    return _switch(
        request, session, lambda t: switches.set_delivery(session, t, enabled)
    )


@router.post(
    "/kopfzeile/wartezeit/{service}/{step}",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def wartezeit(
    request: Request, service: str, step: int, session: Session = Depends(get_db)
) -> HTMLResponse:
    if service not in WAIT_SERVICES or step not in (-WAIT_STEP, WAIT_STEP):
        raise HTTPException(status_code=404)
    return _switch(
        request,
        session,
        lambda t: switches.change_wait(session, t, WAIT_SERVICES[service], step),
    )


@router.get(
    "/fragments/rueckrufe", response_class=HTMLResponse, include_in_schema=False
)
def rueckrufe_fragment(
    request: Request, session: Session = Depends(get_db)
) -> HTMLResponse:
    """Only the list of the column "Rückrufe". The page fetches it after every event."""
    tenant = _tenant(session)
    if tenant is None:
        return templates.TemplateResponse(
            request, "fragments/rueckrufe.html", {"problem": NO_TENANT}, 503
        )
    return templates.TemplateResponse(
        request,
        "fragments/rueckrufe.html",
        {"callbacks": _callback_rows(session, tenant)},
    )


@router.post(
    "/rueckrufe/{callback_id}/erledigt",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def rueckruf_erledigt(
    request: Request, callback_id: uuid.UUID, session: Session = Depends(get_db)
) -> HTMLResponse:
    """Done: the card disappears, the column comes back fresh.

    A callback that does not exist (any more) is not an error for the team -
    another tablet was faster or the page is stale. The fresh list is then
    exactly the right answer.
    """
    tenant = _tenant(session)
    if tenant is None:
        return templates.TemplateResponse(
            request, "fragments/rueckrufe.html", {"problem": NO_TENANT}, 503
        )
    try:
        mark_done(session, tenant.id, callback_id)
    except AppError as exc:
        session.rollback()
        logger.info("Rueckruf nicht erledigt: %s", exc.message)
    return templates.TemplateResponse(
        request,
        "fragments/rueckrufe.html",
        {"callbacks": _callback_rows(session, tenant)},
    )


# --- Column "Neue Bestellungen" (T-4.7) ---------------------------------------------

ORDER_FAILED = "Das hat nicht geklappt. Bitte nochmal tippen."
# After saving, app.js fetches the column again, the correction closes.
ORDERS_CHANGED = "bestellungen-geaendert"


def _orders_fragment(
    request: Request,
    session: Session,
    tenant: Tenant | None,
    problem: str | None = None,
) -> HTMLResponse:
    if tenant is None:
        return templates.TemplateResponse(
            request, "fragments/bestellungen.html", {"problem": NO_TENANT}, 503
        )
    return templates.TemplateResponse(
        request,
        "fragments/bestellungen.html",
        {"orders": _order_rows(session, tenant), "order_problem": problem},
    )


@router.get(
    "/fragments/bestellungen", response_class=HTMLResponse, include_in_schema=False
)
def orders_fragment(
    request: Request, session: Session = Depends(get_db)
) -> HTMLResponse:
    """Only the column "Neue Bestellungen". The page fetches it after every event."""
    return _orders_fragment(request, session, _tenant(session))


def _order_tap(
    request: Request, session: Session, change: Callable[[uuid.UUID], object]
) -> HTMLResponse:
    """Passt or Nochmal senden: the column comes back fresh.

    An order that no longer exists or that another tablet has already ticked off
    is not an error for the team - the fresh column shows the state. Only a real
    contradiction (Passt on a red card) gets a line.
    """
    tenant = _tenant(session)
    if tenant is None:
        return _orders_fragment(request, session, None)
    problem = None
    try:
        change(tenant.id)
    except AppError as exc:
        session.rollback()
        logger.info("Bestellung nicht umgestellt: %s", exc.message)
        if exc.code == "conflict":
            problem = ORDER_FAILED
    return _orders_fragment(request, session, tenant, problem)


@router.post(
    "/bestellungen/{order_id}/passt",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def approve_order_tap(
    request: Request, order_id: uuid.UUID, session: Session = Depends(get_db)
) -> HTMLResponse:
    """No confirmation prompt: only deleting and cancelling ask (docs/06 §1 rule 6)."""
    return _order_tap(
        request, session, lambda t: order_board.approve_order(session, t, order_id)
    )


@router.post(
    "/bestellungen/{order_id}/nochmal-senden",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def resend_order_tap(
    request: Request, order_id: uuid.UUID, session: Session = Depends(get_db)
) -> HTMLResponse:
    return _order_tap(
        request, session, lambda t: order_board.resend_order(session, t, order_id)
    )


async def _form(request: Request) -> dict[str, str]:
    """Form fields of an HTMX tap (application/x-www-form-urlencoded).

    With the standard library instead of Form(): that would need python-multipart
    as an additional dependency just to read three text fields. Async, so the
    body is read in the event loop and the endpoint itself stays synchronous.
    """
    body = (await request.body()).decode("utf-8", errors="replace")
    return {k: v[-1] for k, v in parse_qs(body, keep_blank_values=True).items()}


def _correction_panel(
    request: Request,
    order_id: uuid.UUID,
    plan: correction.CorrectionPlan | None,
    edit: orders_view.EditState | None,
    message: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    context: dict = {"order_id": str(order_id), "message": message}
    if plan is not None and edit is not None:
        try:
            context.update(orders_view.edit_lines(plan, edit))
        except AppError as exc:
            # State does not match the items: a message instead of an error 500.
            context["message"], status = exc.say, 409
    return templates.TemplateResponse(
        request, "fragments/korrektur.html", context, status
    )


@router.get(
    "/bestellungen/{order_id}/korrigieren",
    response_class=HTMLResponse,
    include_in_schema=False,
)
def correction_open(
    request: Request, order_id: uuid.UUID, session: Session = Depends(get_db)
) -> HTMLResponse:
    tenant = _tenant(session)
    if tenant is None:
        return _correction_panel(request, order_id, None, None, NO_TENANT, 503)
    try:
        plan = correction.preview_correction(session, tenant.id, order_id)
    except AppError as exc:
        return _correction_panel(
            request, order_id, None, None, exc.say or ORDER_FAILED, 409
        )
    return _correction_panel(request, order_id, plan, orders_view.fresh_state(plan))


@router.post(
    "/bestellungen/{order_id}/korrigieren/vorschau",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def correction_preview(
    request: Request,
    order_id: uuid.UUID,
    form: dict[str, str] = Depends(_form),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    """One tap in the correction: apply, recalculate, card back. Writes nothing."""
    tenant = _tenant(session)
    if tenant is None:
        return _correction_panel(request, order_id, None, None, NO_TENANT, 503)
    op, number = form.get("op", ""), form.get("number", "")
    try:
        edit = orders_view.parse_state(form.get("state", ""))
        before = correction.preview_correction(
            session, tenant.id, order_id, edit.request()
        )
    except AppError as exc:
        # Stale or broken state: guess nothing, have it reopened.
        return _correction_panel(
            request, order_id, None, None, exc.say or ORDER_FAILED, 409
        )

    def find(number: str) -> uuid.UUID | None:
        item = correction.find_by_number(session, tenant.id, number)
        return item.id if item else None

    snapshot = edit.dump()
    try:
        message = orders_view.apply_op(edit, op, before, number, find)
        plan = correction.preview_correction(
            session, tenant.id, order_id, edit.request()
        )
    except AppError as exc:
        # The tap does not fit (quantity, choice): the old state stays, with a line.
        return _correction_panel(
            request,
            order_id,
            before,
            orders_view.parse_state(snapshot),
            exc.say or ORDER_FAILED,
            422,
        )
    return _correction_panel(request, order_id, plan, edit, message)


@router.post(
    "/bestellungen/{order_id}/korrigieren",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def correction_save(
    request: Request,
    order_id: uuid.UUID,
    form: dict[str, str] = Depends(_form),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    """Save with a reason. Afterwards the correction closes and the column reloads."""
    tenant = _tenant(session)
    if tenant is None:
        return _correction_panel(request, order_id, None, None, NO_TENANT, 503)
    try:
        edit = orders_view.parse_state(form.get("state", ""))
    except AppError as exc:
        return _correction_panel(request, order_id, None, None, exc.say, 409)
    try:
        correction.apply_correction(
            session, tenant.id, order_id, edit.request(), form.get("reason", "")
        )
    except AppError as exc:
        session.rollback()
        logger.info("Korrektur nicht gespeichert: %s", exc.message)
        say = exc.say or ORDER_FAILED
        try:
            plan = correction.preview_correction(
                session, tenant.id, order_id, edit.request()
            )
        except AppError:
            return _correction_panel(request, order_id, None, None, say, 409)
        return _correction_panel(request, order_id, plan, edit, say, 422)
    response = HTMLResponse("")
    response.headers["HX-Trigger"] = ORDERS_CHANGED
    return response


# --- "Gericht aus" (T-4.8) --------------------------------------------------------

DISH_FAILED = "Das hat nicht geklappt. Bitte nochmal tippen."
# After the tap app.js refetches the header: the number on the tile is right at once.
DISHES_CHANGED = "gerichte-geaendert"
DISH_STATES = {"aus": True, "wieder-da": False}


def _dish_list(
    request: Request,
    session: Session,
    tenant: Tenant | None,
    query: str,
    template: str = "fragments/gericht_aus_liste.html",
    problem: str | None = None,
) -> HTMLResponse:
    if tenant is None:
        return templates.TemplateResponse(
            request,
            template,
            {"dishes": [], "query": query, "dish_problem": NO_TENANT},
            503,
        )
    return templates.TemplateResponse(
        request,
        template,
        {
            "dishes": dishes.list_switches(session, tenant.id, query),
            "query": query,
            "dish_problem": problem,
        },
    )


@router.get("/gericht-aus", response_class=HTMLResponse, include_in_schema=False)
def dishes_open(request: Request, session: Session = Depends(get_db)) -> HTMLResponse:
    """The box "Gericht aus" with search field and all active dishes."""
    return _dish_list(
        request, session, _tenant(session), "", "fragments/gericht_aus.html"
    )


@router.get(
    "/fragments/gericht-aus", response_class=HTMLResponse, include_in_schema=False
)
def dishes_fragment(
    request: Request, q: str = "", session: Session = Depends(get_db)
) -> HTMLResponse:
    """Only the list, filtered by the search field."""
    return _dish_list(request, session, _tenant(session), q)


@router.post(
    "/gericht-aus/{menu_item_id}/{state}",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(_require_htmx)],
)
def dish_switch(
    request: Request,
    menu_item_id: uuid.UUID,
    state: str,
    form: dict[str, str] = Depends(_form),
    session: Session = Depends(get_db),
) -> HTMLResponse:
    """One tap: out today or back again. The list comes back fresh.

    A dish that does not exist (any more) is not an error for the team - the
    fresh list shows the state. Only a database error gets a line.
    """
    if state not in DISH_STATES:
        raise HTTPException(status_code=404)
    tenant = _tenant(session)
    query = form.get("q", "")
    if tenant is None:
        return _dish_list(request, session, None, query)
    problem = None
    try:
        dishes.set_sold_out(
            session, tenant.id, menu_item_id, DISH_STATES[state], tenant.timezone
        )
    except AppError as exc:
        session.rollback()
        logger.info("Gericht nicht umgeschaltet: %s", exc.message)
        if exc.code != "not_found":
            problem = DISH_FAILED
    response = _dish_list(request, session, tenant, query, problem=problem)
    response.headers["HX-Trigger"] = DISHES_CHANGED
    return response


@router.get("/events", include_in_schema=False)
def events(request: Request) -> StreamingResponse:
    """Event stream for the live update.

    Deliberately without the session of the request: that is only closed after
    the end of the response, and this stream stays open for hours. Otherwise
    every tablet would tie up a connection from the pool and a few devices would
    block the hot path. The tenant is resolved once in a short-lived session,
    after that every tick of the stream gets its own (gui/sse.py).
    """
    tenant_id, tz_name = _tenant_snapshot()
    if tenant_id is None:
        return StreamingResponse(
            iter(["event: problem\ndata: tenant\n\n"]), media_type="text/event-stream"
        )
    return StreamingResponse(
        today_event_stream(request, tenant_id, tz_name),
        media_type="text/event-stream",
        # A buffering proxy otherwise holds events back until enough
        # bytes have accumulated - the live view would not be live then.
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
