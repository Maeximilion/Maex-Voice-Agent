"""Sign-in, setup link, PIN unlock and admin PIN pages of the operations view
(#570, D34).

Plain forms, no HTMX: each answer is a redirect or the page again with one
sentence. Every post must come from this site and carry the page's CSRF token
in a hidden field, the sign-in too (login CSRF, docs/23 §6). The checks
themselves live in `domain/access/`.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from api.core import i18n
from api.core import time as clock
from api.core.auth import require_gui_proxy
from api.core.errors import InvalidInput
from api.core.origin import same_origin
from api.db import get_db
from api.domain.access.admin import AdminRefused, close_admin, unlock_admin
from api.domain.access.sessions import (
    Access,
    SignInRefused,
    resolve,
    sign_in,
    stack_tenant_id,
    unlock,
)
from api.domain.access.setup import use_link
from api.gui.language import BACK, cookie_args, use_language
from api.gui.router import NO_TENANT, _form, _page_response, _tenant
from api.gui.session import (
    LOGIN,
    client_address,
    cookie_name,
    csrf_ok,
    device_token,
    session_token,
    set_access_cookies,
)

router = APIRouter(
    prefix="/gui",
    tags=["gui"],
    dependencies=[Depends(require_gui_proxy), Depends(use_language)],
)

# The bare host name leads to the view (#571): a signed-in device lands on the
# board, any other on the sign-in, which is the front page. A redirect only, so
# the site gains no second page that could show anything.
front = APIRouter(
    tags=["gui"], dependencies=[Depends(require_gui_proxy), Depends(use_language)]
)

BOARD = "/gui/"
WRONG_PASSWORD = "Das Passwort stimmt nicht."
WAIT = "Zu viele Versuche. Bitte in {minutes} Minuten nochmal."
DIFFERENT = "Die beiden Eingaben sind nicht gleich."
WRONG_PIN = "Die PIN stimmt nicht. Noch {left} Versuche."
PIN_ENDED = "Fünfmal die falsche PIN: das Gerät ist abgemeldet. Bitte mit dem Passwort anmelden."
WRONG_ADMIN_PIN = "Die Inhaber-PIN stimmt nicht."
NO_ADMIN_PIN = "Noch keine Inhaber-PIN. Der Betreiber setzt sie."


def _checked(request: Request, form: dict[str, str]) -> None:
    if not same_origin(request) or not csrf_ok(request, form.get("csrf_token")):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


def _device(request: Request) -> str:
    return request.headers.get("user-agent", "")


def _access(request: Request, db: Session, now: datetime) -> Access | None:
    """The signed-in device behind the request's cookie, or None."""
    return resolve(db, session_token(request), stack_tenant_id(db), now)


@router.post("/sprache", include_in_schema=False)
def set_language(request: Request, form: dict[str, str] = Depends(_form)) -> Response:
    """The language switch (Maxi, 14.12.2026): no session needed, so the sign-in
    page has it too; a plain form with the page's CSRF token. Back to the page
    it was pressed on, a path of this view and nothing else."""
    _checked(request, form)
    back = form.get("next", "")
    # The same shape the admin PIN page leads back to, and not the owner pages.
    target = back if BACK.fullmatch(back) else BOARD
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(
        cookie_name(i18n.COOKIE), i18n.pick(form.get("lang")), **cookie_args()
    )
    return response


@front.get("/", include_in_schema=False)
def front_page() -> Response:
    return RedirectResponse(BOARD, status_code=303)


def _sign_in_page(
    request: Request, db: Session, message: str = "", status_code: int = 200
) -> Response:
    """The front page: the restaurant's name, the product in a few words and
    the sign-in. The name is all it reads; anyone may open this page."""
    return _page_response(
        request,
        "zugang/anmelden.html",
        {"tenant": _tenant(db), "message": message},
        status_code,
    )


@router.get("/anmelden", response_class=HTMLResponse, include_in_schema=False)
def sign_in_page(request: Request, db: Session = Depends(get_db)) -> Response:
    if _access(request, db, clock.utcnow()):
        return RedirectResponse(BOARD, status_code=303)
    return _sign_in_page(request, db)


@router.post("/anmelden", response_class=HTMLResponse, include_in_schema=False)
def sign_in_post(
    request: Request,
    form: dict[str, str] = Depends(_form),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    tenant_id = stack_tenant_id(db)
    if tenant_id is None:
        return _sign_in_page(request, db, NO_TENANT, 503)
    try:
        signed = sign_in(
            db,
            tenant_id,
            form.get("passwort", ""),
            client_address(request),
            _device(request),
            clock.utcnow(),
            device_token=device_token(request),
        )
    except SignInRefused as refused:
        message = (
            WAIT.format(minutes=refused.wait_minutes)
            if refused.wait_minutes
            else WRONG_PASSWORD
        )
        return _sign_in_page(request, db, message, 401)
    response = RedirectResponse(BOARD, status_code=303)
    set_access_cookies(response, signed)
    return response


@router.get("/einrichten", response_class=HTMLResponse, include_in_schema=False)
def setup_page(request: Request) -> Response:
    """The code is in the link's fragment (`#...`), which the browser never
    sends: no access log and no proxy sees it. base.js puts it in the form."""
    return _page_response(request, "zugang/einrichten.html", {"code": ""})


@router.post("/einrichten", response_class=HTMLResponse, include_in_schema=False)
def setup_post(
    request: Request,
    form: dict[str, str] = Depends(_form),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    code = form.get("code", "")
    again = {"code": code}
    password, pin = form.get("passwort", ""), form.get("pin", "")
    admin_pin = form.get("admin_pin", "")
    if (
        password != form.get("passwort2")
        or pin != form.get("pin2")
        or admin_pin != form.get("admin_pin2")
    ):
        return _page_response(
            request, "zugang/einrichten.html", {**again, "message": DIFFERENT}, 422
        )
    tenant_id = stack_tenant_id(db)
    try:
        if tenant_id is None:
            raise InvalidInput("no tenant", say=NO_TENANT)
        signed = use_link(
            db,
            tenant_id,
            code,
            password,
            pin,
            _device(request),
            clock.utcnow(),
            device_token=device_token(request),
            admin_pin=admin_pin,
        )
    except InvalidInput as refused:
        return _page_response(
            request, "zugang/einrichten.html", {**again, "message": refused.say}, 422
        )
    response = RedirectResponse(BOARD, status_code=303)
    set_access_cookies(response, signed)
    return response


@router.get("/entsperren", response_class=HTMLResponse, include_in_schema=False)
def unlock_page(request: Request, db: Session = Depends(get_db)) -> Response:
    access = _access(request, db, clock.utcnow())
    if access is None:
        return RedirectResponse(LOGIN, status_code=303)
    if not access.locked:
        return RedirectResponse(BOARD, status_code=303)
    return _page_response(request, "zugang/entsperren.html", {})


@router.post("/entsperren", response_class=HTMLResponse, include_in_schema=False)
def unlock_post(
    request: Request,
    form: dict[str, str] = Depends(_form),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    now = clock.utcnow()
    access = _access(request, db, now)
    if access is None:
        return RedirectResponse(LOGIN, status_code=303)
    try:
        left = unlock(db, access.session_id, form.get("pin", ""), now)
    except InvalidInput as refused:
        return _page_response(
            request, "zugang/entsperren.html", {"message": refused.say}, 409
        )
    if left is None:
        return RedirectResponse(BOARD, status_code=303)
    if left == 0:
        return _sign_in_page(request, db, PIN_ENDED, 401)
    return _page_response(
        request,
        "zugang/entsperren.html",
        {"message": WRONG_PIN.format(left=left)},
        401,
    )


# --- The owner's admin PIN (#570 part b, D34 point 3) ---------------------------


def _back(value: str) -> str:
    # Rebuilt behind a constant prefix: the allowlist alone is not visible to CodeQL.
    match = BACK.fullmatch(value)
    return "/gui/" + match.group(1) if match else BOARD


@router.get("/inhaber", response_class=HTMLResponse, include_in_schema=False)
def owner_page(
    request: Request, weiter: str = "", db: Session = Depends(get_db)
) -> Response:
    access = _access(request, db, clock.utcnow())
    if access is None:
        return RedirectResponse(LOGIN, status_code=303)
    if access.admin:
        return RedirectResponse(_back(weiter), status_code=303)
    return _page_response(request, "zugang/inhaber.html", {"back": _back(weiter)})


@router.post("/inhaber", response_class=HTMLResponse, include_in_schema=False)
def owner_post(
    request: Request,
    form: dict[str, str] = Depends(_form),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    now = clock.utcnow()
    access = _access(request, db, now)
    if access is None:
        return RedirectResponse(LOGIN, status_code=303)
    back = _back(form.get("weiter", ""))
    try:
        unlock_admin(db, access.session_id, form.get("pin", ""), now)
    except AdminRefused as refused:
        if refused.ended:
            return RedirectResponse(LOGIN, status_code=303)
        message = (
            NO_ADMIN_PIN
            if refused.missing
            else WAIT.format(minutes=refused.wait_minutes)
            if refused.wait_minutes
            else WRONG_ADMIN_PIN
        )
        return _page_response(
            request, "zugang/inhaber.html", {"back": back, "message": message}, 401
        )
    return RedirectResponse(back, status_code=303)


@router.post("/inhaber/schliessen", include_in_schema=False)
def owner_close(
    request: Request,
    form: dict[str, str] = Depends(_form),
    db: Session = Depends(get_db),
) -> Response:
    """The owner is done before the hour ends: staff rights on this device."""
    _checked(request, form)
    access = _access(request, db, clock.utcnow())
    if access is not None:
        close_admin(db, access.session_id)
    return RedirectResponse(BOARD, status_code=303)
