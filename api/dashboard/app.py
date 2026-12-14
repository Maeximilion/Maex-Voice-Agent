"""HTTP side of the operator dashboard (#571, docs/23 §5).

    uvicorn api.dashboard.app:app --port 8002

Plain forms and no inline script (the CSP of ops.<domain> forbids it); the one
use of HTMX is the customer list, which asks for its rows again every 30
seconds. A customer's page (`/customers/<key>`) shows counts and states; its
call list is guest data and stands behind the step-up, a reason and both
audits (docs/23 §8), and so does every step of its manage page
(`/customers/<key>/manage/<step>`: both PINs, devices, a setup link, the call
mode, the team number). The dev tools (`/dev`) show the recorded eval and
measurement results and, behind the same step-up, reason and audits, the log
of one call; outside dev and test nothing under `/dev` can write
(`_dev_tools_only_read`). `/new-customer` names the steps and the commands and
runs none. Every post must come from this site and carry the page's CSRF token,
the sign-in too (login CSRF). Outside dev and test every request but /health must
come through Caddy, which sets the proxy secret; only then is the client
address from X-Forwarded-For trusted. The checks themselves live in
`dashboard/access.py` and `dashboard/passkeys.py`.

A passkey ceremony runs in the browser (`api/gui/ts/passkey.ts`): the page
asks one of the `.../options` routes for a challenge, the device signs it, and
the answer travels in the hidden field `passkey` of an ordinary form post.

`require_step_up` is the one dependency in front of every dangerous action
(docs/23 §5): a route that needs a second factor of the last five minutes
names it and nothing else. A change of the operator's own factors names
`require_factor_step_up` instead, which wants a passkey step-up once the
account has a passkey (D37).
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from starlette.responses import Response

from api.core import i18n, ops_reason
from api.core.database_role import refuse_a_superuser_role
from api.core.i18n import Say
from api.core.logging import (
    configure_logging,
    error_text,
    get_logger,
    log,
    request_context_middleware,
)
from api.core.origin import same_origin
from api.core.tokens import LOCAL_ENVS
from api.dashboard import (
    access,
    customers,
    intakes,
    passkeys,
    push,
    results,
    review,
    totp,
)
from api.dashboard.config import settings
from api.dashboard.db import engine, get_db
from api.dashboard.models import MenuIntake
from api.dashboard.text import say, t, text

configure_logging(settings.log_level)
logger = get_logger("api.dashboard.app")

HERE = Path(__file__).resolve().parent
# The stylesheet of the operations view, so both look alike.
GUI_STATIC = HERE.parent / "gui" / "static"
LOGIN = "/login"
HOME = "/"
STEP_UP = "/step-up"
# On the step-up page: the action waiting is a factor change, so only a
# passkey is offered once the account has one (D37).
FOR_FACTORS = "for_factors"
FACTORS = "/factors"
WRITES = frozenset({"POST", "PUT", "PATCH", "DELETE"})
DEVICE_DAYS = 400
# What the factors page says after a change, by the word in its address: never
# text from the request.
NOTES = {
    word: (tone, say("notes." + word.replace("-", "_")))
    for word, tone in {
        "passkey-added": "ok",
        "passkey-removed": "ok",
        "passkey-refused": "danger",
        "totp-set": "ok",
        "totp-removed": "ok",
        "code-wrong": "danger",
        "factor-needed": "danger",
        "reason-needed": "danger",
        "step-reason-needed": "danger",
        "call-needed": "danger",
    }.items()
}
REASON_NEEDED = "reason-needed"
STEP_REASON_NEEDED = "step-reason-needed"
# What a customer's page may say of itself: a link must not make it say more.
CUSTOMER_NOTES = frozenset({REASON_NEEDED, STEP_REASON_NEEDED})
# The call list's days, as `domain/calls/log.py` DAYS_LISTED; the stack decides.
DAYS_OFFERED = 14
DEV = "/dev"
NEW_CUSTOMER = "/new-customer"
CALL_NEEDED = "call-needed"
# The posts under /dev that only read; a post for the CSRF token's sake, as
# the call list's (docs/23 §5). Every other write there is refused outside
# dev and test.
DEV_READS = frozenset({DEV + "/call"})
# A call's id as the logs and the database write it.
CALL_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
DASH = "\N{EN DASH}"
# A stack's codes in the operator's words (the team's: `gui/calls_view.py`).
OUTCOMES = {
    code: say(f"common.outcome_{code}")
    for code in ("completed", "transferred", "callback", "abandoned", "error")
}
INTENTS = {
    code: say(f"common.intent_{code}")
    for code in ("reservation", "pickup", "delivery", "info", "complaint", "unknown")
}
LINE_NOTES = {"no_caller_audio": say("common.note_no_caller_audio")}
# A stack's refusal or silence: `customers.py` compares these English sentences as
# codes, so the page puts them into words here and shows an unknown one as it came.
PROBLEMS = {
    getattr(customers, constant): say(f"problems.{key}")
    for constant, key in {
        "UNREACHABLE": "unreachable",
        "TOO_SLOW": "too_slow",
        "NOT_ASKED": "not_asked",
        "REFUSED": "refused",
        "NOT_A_STATUS": "not_a_status",
        "NOT_AN_ANSWER": "not_an_answer",
        "NOT_TAKEN": "not_taken",
        "NOT_KNOWN": "not_known",
        "NO_RESTAURANT": "no_restaurant",
        "NO_SETTINGS": "no_settings",
        "OTHER_CUSTOMER": "other_customer",
        "NO_KEY": "no_key",
        "WRONG_STACK": "wrong_stack",
        "REFUSED_BY_RULE": "by_rule",
        "STALE": "stale",
        "NO_LINK": "no_link",
        "NO_SUCH_CALL": "no_such_call",
    }.items()
} | {
    "print bridge silent": say("problems.note_print"),
    "no backup yet": say("problems.note_backup"),
}
# The dev tables' column heads and their one-sentence problems (`results.py`).
RESULT_WORDS = {
    "Date": say("dev.col_date"),
    "Model": say("dev.col_model"),
    "Suite": say("dev.col_suite"),
    "Cases": say("dev.col_cases"),
    "Passed": say("dev.col_passed"),
    "Crashed": say("dev.col_crashed"),
    "Pending": say("dev.col_pending"),
    "Guessed": say("dev.col_guessed"),
    "Unconfirmed": say("dev.col_unconfirmed"),
    "Missed escalations": say("dev.col_missed_escalations"),
    "False escalation rate": say("dev.col_false_escalation_rate"),
    "Tokens per case": say("dev.col_tokens_per_case"),
    "Note": say("dev.col_note"),
    "Package": say("dev.col_package"),
    "Metric": say("dev.col_metric"),
    "Value": say("dev.col_value"),
    "Unit": say("dev.col_unit"),
    "Limit": say("dev.col_limit"),
    "Verdict": say("dev.col_verdict"),
    results.MISSING: say("dev.p_missing"),
    results.TOO_LARGE: say("dev.p_too_large"),
    results.UNREADABLE: say("dev.p_unreadable"),
    results.NO_COLUMNS: say("dev.p_no_columns"),
}
# The reasons of `core/ops_reason.py` in the operator's words; the codes (and the
# English words) there are what the audit logs and the stacks keep.
REASON_WORDS = {code: say(f"problems.reason_{code}") for code in ops_reason.REASONS}
MENU_REASON_WORDS = REASON_WORDS | {"menu_change": say("problems.reason_menu_change")}
# The call modes of docs/02 §4, and the two steps around the emergency stop.
MODES = {
    code: say(f"common.mode_{code}")
    for code in ("shadow", "overflow", "primary", "paused", "resume")
}
NOT_SENT = say("manage.not_sent")
# A form of the manage page that changes something is taken once.
SENT_BEFORE = say("manage.sent_before")
NO_HOST = say("manage.no_host")
# A step that changes something and got no clear answer: nobody knows.
UNSURE = say("manage.unsure")
# What a stack's refusal of a step can mean, said by this page: the stack's
# own sentence is the team's and German.
NUMBER_REFUSED = say("manage.number_refused")
REFUSALS = {
    "pin_set": say("manage.refused_pin_set"),
    "call_mode": say("manage.refused_call_mode"),
    "team_phone": NUMBER_REFUSED,
    "team_phone_standard": NUMBER_REFUSED,
}
# A step from a page the restaurant changed since (#811). The page then reads
# the state again by itself.
STALE_PAGE = say("manage.stale_page")
# A page read from a stack before its update past #811 sent no version, and
# the updated stack takes no step without one (review of #837).
STACK_UPDATED = say("manage.stack_updated")
COPY = "a passkey answered with an old counter, a copy?"
NEW_BROWSER = "signed in from a new browser"
# #888 A1 (Maxi, 23.11.2026): the passkey is the way in; a TOTP code is the
# way back in, so each sign-in and step-up with one is pushed, as a recovery
# code is; on an account without a passkey once per Berlin calendar day
# (#990, #1063).
BY_CODE = "with a TOTP code, not a passkey"
PASSKEY_ONLY = say("notes.passkey_only")
# #888 A2: the password is known, or a session guesses codes.
KNOWN_PASSWORD = "right password with a wrong second factor"
STEP_UP_GUESSES = "wrong step-up codes, three in a row"
# A request the operator's own page sends, or one typed or bookmarked. A
# same-site one may come from a customer stack and must not keep the session
# alive (#888 A4).
OWN_REQUEST = {"same-origin", "none"}
NO_STORE = {"Cache-Control": "no-store"}
# Times are stored and sent in UTC and shown in the restaurants' time.
SHOWN_IN = ZoneInfo("Europe/Berlin")
# How far a stack's clock may be ahead of the dashboard's and still be "now".
CLOCK_SKEW = timedelta(minutes=5)


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    # As the API's start (#827 F5): the operator's tables hold every OPS_TOKEN
    # and the TOTP secrets, so a flaw here must not get a superuser.
    refuse_a_superuser_role(settings.env, engine, "OPERATOR_DATABASE_URL")
    sender = push.start()
    pruner = intakes.start()
    yield
    pruner.set()
    if sender is not None:
        sender.set()


app = FastAPI(
    title="Maex Operator",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=_lifespan,
)
app.mount("/static", StaticFiles(directory=str(GUI_STATIC)), name="static")
templates = Jinja2Templates(directory=str(HERE / "templates"))


def _ago(at: datetime | None, at_now: datetime) -> str:
    """How long ago, in the one unit that says enough for a glance."""
    if at is None:
        return text("common.ago_never")
    # A stack whose clock is wrong: its backup must not read as a fresh one.
    if at - at_now > CLOCK_SKEW:
        return text("common.ago_future")
    minutes = max(0, int((at_now - at).total_seconds() // 60))
    if minutes < 1:
        return text("common.ago_now")
    if minutes < 60:
        return text("common.ago_min", n=minutes)
    if minutes < 48 * 60:
        return text("common.ago_hour", n=minutes // 60)
    return text("common.ago_day", n=minutes // (24 * 60))


def _shown(at: datetime | None) -> str:
    return at.astimezone(SHOWN_IN).strftime("%d.%m.%Y %H:%M") if at else ""


def _clock(at: datetime) -> str:
    return at.astimezone(SHOWN_IN).strftime("%H:%M")


def _weekday(day: date) -> str:
    return f"{text(f'common.weekday_{day.weekday()}')} {day:%d.%m.%Y}"


def _percent(value: int | None) -> str:
    return DASH if value is None else f"{value} %"


def _euro(cents: int | None) -> str:
    if cents is None:
        return DASH
    # Integer arithmetic on the amount, the sign apart: -50 is -0.50, not -1.50.
    sign, cents = ("-" if cents < 0 else ""), abs(cents)
    point = "," if i18n.current() == "de" else "."
    return f"{sign}{cents // 100}{point}{cents % 100:02d} EUR"


def _duration(seconds: int | None) -> str:
    return DASH if seconds is None else f"{seconds // 60}:{seconds % 60:02d}"


def _word(code: str | None, words: dict[str, Any], missing: Any) -> Any:
    """A stack's code in words; one this page does not know is shown as it
    came (as text, like everything a stack says)."""
    return missing if not code else words.get(code, code)


templates.env.filters["ago"] = _ago
templates.env.filters["shown"] = _shown
templates.env.filters["clock"] = _clock
templates.env.filters["weekday"] = _weekday
templates.env.filters["percent"] = _percent
templates.env.filters["euro"] = _euro
templates.env.filters["duration"] = _duration
templates.env.filters["intent"] = lambda code: _word(code, INTENTS, DASH)
templates.env.filters["outcome"] = lambda code: _word(
    code, OUTCOMES, say("common.running")
)
templates.env.filters["line_note"] = lambda code: _word(code, LINE_NOTES, "")
templates.env.filters["mode"] = lambda code: _word(code, MODES, say("common.not_set"))
templates.env.filters["result_word"] = lambda found: _word(found, RESULT_WORDS, found)
templates.env.filters["problem"] = lambda found: _word(found, PROBLEMS, "")
templates.env.filters["notes"] = lambda found: [_word(n, PROBLEMS, n) for n in found]
templates.env.globals.update(
    switch_page=lambda request: _get_page(request),
    t=t,
    lang=i18n.current,
    languages=i18n.LANGS,
)


def now() -> datetime:
    return datetime.now(UTC)


def secure() -> bool:
    return settings.env not in LOCAL_ENVS


def cookie(kind: str) -> str:
    # `__Host-`: Secure, this host only, path /. Dev and test run over plain HTTP.
    return f"__Host-ops_{kind}" if secure() else f"ops_{kind}"


@app.middleware("http")
async def _dev_tools_only_read(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """The dev tools are read-only in production (docs/23 §5). The rule
    stands here and not in a template: whatever is added under /dev later (a
    simulated call writes real rows), a write there is refused outside dev and
    test unless it is one of the named reads."""
    # The path the router matches, without a prefix the app may be mounted under.
    path = request.scope["path"]
    if (
        secure()
        and (path == DEV or path.startswith(DEV + "/"))
        and request.method not in ("GET", "HEAD")
        and path not in DEV_READS
    ):
        return PlainTextResponse("the dev tools only read", status_code=405)
    return await call_next(request)


# Added after the rule above, so it runs before it: what did not come through
# the proxy learns nothing about the paths behind it.
@app.middleware("http")
async def _through_the_proxy(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Every customer's api shares a network with the dashboard (docs/23 §8);
    none of them may reach the sign-in past Caddy."""
    if (
        secure()
        and request.url.path != "/health"
        and not hmac.compare_digest(
            request.headers.get("x-maex-proxy-secret", "").encode(),
            settings.operator_proxy_secret.encode(),
        )
    ):
        return PlainTextResponse("only through the proxy", status_code=403)
    return await call_next(request)


app.middleware("http")(request_context_middleware)


@app.middleware("http")
async def _display_language(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """The language of this request's pages: the `lang` cookie, which holds
    nothing but a code of `i18n.LANGS`; German when it is missing or unknown."""
    i18n.use(request.cookies.get(cookie(i18n.COOKIE)))
    return await call_next(request)


def client_address(request: Request) -> str:
    """Caddy sets X-Forwarded-For itself; its last entry is the client it saw.
    Trusted only outside dev and test, where only Caddy gets in. Kept as sent
    for the audit and the double tap; the counters and the passkey cap take an
    IPv6 client by its /64 themselves (`counted_address`, #888 S11)."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded and secure():
        return forwarded.rsplit(",", 1)[-1].strip()
    return request.client.host if request.client else ""


async def _form(request: Request) -> dict[str, str]:
    """Read in the event loop, so the routes stay synchronous (the scrypt
    check runs on the thread pool, not in the loop); as gui/router.py."""
    body = (await request.body()).decode("utf-8", errors="replace")
    return {k: v[-1] for k, v in parse_qs(body, keep_blank_values=True).items()}


def _page(
    request: Request, template: str, context: dict[str, Any], status_code: int = 200
) -> HTMLResponse:
    """A page with the CSRF token its form posts back, and the cookie it is
    compared with. Never kept by the browser: after a sign-out the Back button
    would show what the page said."""
    token = request.cookies.get(cookie("csrf"), "")
    if not token or not token.isascii():
        token = secrets.token_urlsafe(32)
    response = templates.TemplateResponse(
        request,
        template,
        {**context, "csrf_token": token},
        status_code=status_code,
        headers=NO_STORE,
    )
    response.set_cookie(
        cookie("csrf"),
        token,
        path="/",
        httponly=True,
        samesite="strict",
        secure=secure(),
    )
    return response


def _checked(request: Request, form: dict[str, str]) -> None:
    sent, kept = form.get("csrf_token", ""), request.cookies.get(cookie("csrf"), "")
    if (
        not same_origin(request)
        or not kept
        or not sent.isascii()
        or not kept.isascii()
        or not secrets.compare_digest(sent, kept)
    ):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


def _own(request: Request) -> bool:
    """Was this request sent by the operator, not by another site's page? A
    browser without Fetch Metadata sends no header and counts as the operator."""
    return request.headers.get("sec-fetch-site", "none") in OWN_REQUEST


def require_operator(
    request: Request, db: Session = Depends(get_db)
) -> access.Operator:
    operator = access.resolve(
        db, request.cookies.get(cookie("session"), ""), now(), touch=_own(request)
    )
    if operator is None:
        if request.method == "GET":
            raise HTTPException(status_code=303, headers={"Location": LOGIN})
        raise HTTPException(status_code=401, detail="Signed out")
    if request.method in WRITES and not same_origin(request):
        raise HTTPException(status_code=403, detail="Only from this site")
    return operator


@app.exception_handler(access.PasskeyNeeded)
def _passkey_needed(request: Request, needed: Exception) -> Response:
    """A factor change that passed the route's check while the account had no
    passkey, and found one under the account's row (D37): to the passkey
    step-up, as `require_factor_step_up` sends it; the change is dropped."""
    query = urlencode({"next": FACTORS, FOR_FACTORS: "1"})
    return RedirectResponse(f"{STEP_UP}?{query}", status_code=303)


@app.exception_handler(access.SignInRefused)
def _session_ended(request: Request, refused: Exception) -> Response:
    """A factor change whose session ended while it waited for the account's
    row (`access._locked`): answered as `require_operator` answers the write of
    a browser that is signed out. The sign-in and the step-up catch their own."""
    return JSONResponse({"detail": "Signed out"}, status_code=401)


def _local(path: str) -> str:
    """A path of this site, or the start page: where a step-up leads back to
    is never another site. No backslash (a browser reads it as a slash), no
    host, no scheme, then our own narrower rule."""
    clean = path.replace("\\", "")
    if (
        clean == path
        and not urlparse(clean).netloc
        and not urlparse(clean).scheme
        and clean.startswith("/")
        and not clean.startswith("//")
        and clean.isascii()
        and clean.isprintable()
    ):
        return clean
    return HOME


def require_step_up(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_operator),
) -> access.Operator:
    """In front of every dangerous action (docs/23 §5): the session showed a
    second factor in the last five minutes. Otherwise the browser goes to the
    step-up page and comes back: to the page itself for a GET, for a write to
    the page its form names in `back` (the write is dropped, never replayed)."""
    if operator.fresh(now()):
        return operator
    raise _to_step_up(request, form)


def require_factor_step_up(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> access.Operator:
    """In front of every change of a factor and the sight of a new TOTP
    secret (D37, docs/23 §5): once the account has a passkey, only a passkey
    step-up of the last five minutes counts, so a stolen password with a TOTP
    code cannot swap the ways in. Without one, as `require_step_up`."""
    has_passkey = passkeys.count(db, operator.account_id) > 0
    if operator.fresh_for_factors(now(), has_passkey):
        return operator
    raise _to_step_up(request, form, passkey_only=has_passkey)


def _to_step_up(
    request: Request, form: dict[str, str], passkey_only: bool = False
) -> HTTPException:
    if request.method == "GET":
        back = request.url.path
        if request.url.query:
            back += f"?{request.url.query}"
    else:
        back = form.get("back", "")
    query = {"next": _local(back), **({FOR_FACTORS: "1"} if passkey_only else {})}
    return HTTPException(
        status_code=303, headers={"Location": f"{STEP_UP}?{urlencode(query)}"}
    )


def _alert(db: Session, operator: str, what: str) -> None:
    """Tell the `ops` topic that a way into the dashboard changed. The change
    is committed and audited already; the push only waits in the operator's
    outbox (`push.queue`), so a push server that is down never holds the
    request up. A push that cannot even be queued is audited and never fails
    the request (a recovery code is spent by then, and its sign-in must still
    get its session)."""
    try:
        push.queue(db, f"{operator}: {what}", now())
    except Exception as problem:  # noqa: BLE001  the push must not undo what it reports
        db.rollback()
        log(logger, logging.ERROR, "Operator push failed", error=error_text(problem))
        access.audit(db, operator, "operator.push_failed", {"what": what})
        db.commit()


def _device_cookie(request: Request) -> str:
    """The browser's device cookie: a factor change keeps it and forgets the
    others (#888 B1, S12)."""
    return request.cookies.get(cookie("device"), "")


def _with_ended(what: str, ended: int) -> str:
    """The push of a factor change names the sessions it ended (D39)."""
    return f"{what}, other sessions ended: {ended}" if ended else what


FAILED = say("common.sign_in_failed")


def wait_message(minutes: int) -> str:
    """The sentence of a sign-in wait, in this request's language."""
    return text("common.wait", minutes=minutes)


def _refusal(refused: access.SignInRefused) -> Any:
    if refused.wait_minutes:
        return say("common.wait", minutes=refused.wait_minutes)
    return FAILED


def _json(body: str) -> Response:
    return Response(body, media_type="application/json", headers=NO_STORE)


def watching_operator(request: Request, db: Session = Depends(get_db)) -> None:
    """For what the page asks by itself: the session must still hold, and the
    request does not keep it alive (`access.resolve`). Once it ended, HTMX goes
    to the sign-in."""
    token = request.cookies.get(cookie("session"), "")
    if access.resolve(db, token, now(), touch=False) is None:
        raise HTTPException(
            status_code=401, detail="Signed out", headers={"HX-Redirect": LOGIN}
        )


def _get_page(request: Request) -> str:
    """Where the language switch leads back to: this page when a GET shows it,
    else the nearest page above it that one does (a page a POST rendered, such
    as a call list, has no GET of its own: the redirect would answer 405)."""
    path = request.url.path
    while path:
        if any(
            isinstance(route, APIRoute)
            and "GET" in (route.methods or set())
            and route.path_regex.match(path)
            for route in app.routes
        ):
            return path
        path = path.rsplit("/", 1)[0]
    return "/"


@app.post("/language")
def set_language(request: Request, form: dict[str, str] = Depends(_form)) -> Response:
    """The language switch: no session needed (the sign-in page has it too),
    the CSRF check as every post, and back to the page it was pressed on."""
    _checked(request, form)
    code = i18n.pick(form.get("lang"))
    response = RedirectResponse(_local(form.get("next", "")), status_code=303)
    response.set_cookie(
        cookie(i18n.COOKIE),
        code,
        max_age=i18n.MAX_AGE,
        path="/",
        httponly=True,
        samesite="lax",
        secure=secure(),
    )
    return response


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get(LOGIN, response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db)) -> Response:
    token = request.cookies.get(cookie("session"), "")
    if access.resolve(db, token, now(), touch=_own(request)):
        return RedirectResponse(HOME, status_code=303)
    return _page(request, "login.html", {})


@app.post(LOGIN, response_class=HTMLResponse)
def login_post(
    request: Request,
    form: dict[str, str] = Depends(_form),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    try:
        signed = access.sign_in(
            db,
            form.get("name", ""),
            form.get("password", ""),
            form.get("code", ""),
            client_address(request),
            now(),
            device_token=request.cookies.get(cookie("device"), ""),
            previous_token=request.cookies.get(cookie("session"), ""),
            passkey=form.get("passkey", ""),
            attempt_token=request.cookies.get(cookie("attempt"), ""),
        )
    except access.SignInRefused as refused:
        if refused.copy:
            _alert(db, form.get("name", "").strip().lower(), COPY)
        if refused.alarm:
            _alert(db, form.get("name", "").strip().lower(), KNOWN_PASSWORD)
        return _page(request, "login.html", {"message": _refusal(refused)}, 401)
    operator = form.get("name", "").strip().lower()
    if signed.factor == "recovery":
        _alert(db, operator, "a recovery code was used")
    if signed.new_browser:
        # A phished password and code would otherwise sign in unseen (#888 A1).
        _alert(db, operator, f"{NEW_BROWSER} ({signed.factor})")
    elif signed.push_code:
        _alert(db, operator, f"signed in {BY_CODE}")
    response = RedirectResponse(HOME, status_code=303)
    response.delete_cookie(cookie("attempt"), path="/", secure=secure(), httponly=True)
    # No max-age: the server ends the session (30 minutes idle, 12 hours).
    response.set_cookie(
        cookie("session"),
        signed.token,
        path="/",
        httponly=True,
        samesite="strict",
        secure=secure(),
    )
    response.set_cookie(
        cookie("device"),
        signed.device_token,
        max_age=int(timedelta(days=DEVICE_DAYS).total_seconds()),
        path="/",
        httponly=True,
        samesite="strict",
        secure=secure(),
    )
    return response


@app.post(LOGIN + "/passkey/options")
def login_passkey_options(
    request: Request,
    form: dict[str, str] = Depends(_form),
    db: Session = Depends(get_db),
) -> Response:
    """A challenge for a sign-in with a passkey, for the browser that asks:
    it is kept under a cookie of this attempt and names no credential, so it
    tells nothing about any account."""
    _checked(request, form)
    attempt = request.cookies.get(cookie("attempt"), "")
    if not attempt or not attempt.isascii():
        attempt = secrets.token_urlsafe(access.TOKEN_BYTES)
    try:
        options = passkeys.assertion_options(
            db,
            passkeys.for_attempt(attempt),
            passkeys.SIGN_IN,
            now(),
            client_address=client_address(request),
        )
    except passkeys.TooMany:
        return JSONResponse(
            {"detail": "Too many sign-in attempts"}, status_code=429, headers=NO_STORE
        )
    response = _json(options)
    response.set_cookie(
        cookie("attempt"),
        attempt,
        max_age=int(passkeys.CHALLENGE_LIFE.total_seconds()),
        path="/",
        httponly=True,
        samesite="strict",
        secure=secure(),
    )
    return response


def _ways(db: Session, operator: access.Operator) -> dict[str, Any]:
    has_passkey = passkeys.count(db, operator.account_id) > 0
    return {
        "operator": operator,
        "has_passkey": has_passkey,
        "has_totp": access.has_totp(db, operator.account_id),
        # Once there is a passkey, a code makes no session fresh (D37; Maxi,
        # 23.11.2026, for every dangerous action).
        "passkey_only": has_passkey,
    }


@app.get(STEP_UP, response_class=HTMLResponse)
def step_up_page(
    request: Request,
    next: str = HOME,
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    ways = _ways(db, operator)
    return _page(request, "step_up.html", {"next": _local(next), **ways})


@app.post(STEP_UP, response_class=HTMLResponse)
def step_up_post(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    back = _local(form.get("next", ""))
    try:
        push_code = access.step_up(
            db,
            operator,
            form.get("code", ""),
            client_address(request),
            now(),
            device_token=request.cookies.get(cookie("device"), ""),
            passkey=form.get("passkey", ""),
        )
    except access.SignInRefused as refused:
        if refused.copy:
            _alert(db, operator.name, COPY)
        if refused.alarm:
            _alert(db, operator.name, STEP_UP_GUESSES)
        context = {"next": back, "message": _refusal(refused), **_ways(db, operator)}
        return _page(request, "step_up.html", context, 401)
    except access.PasskeyNeeded:
        context = {"next": back, "message": PASSKEY_ONLY, **_ways(db, operator)}
        return _page(request, "step_up.html", context, 401)
    if push_code:
        _alert(db, operator.name, f"stepped up {BY_CODE}")
    return RedirectResponse(back, status_code=303)


@app.post(STEP_UP + "/passkey/options")
def step_up_passkey_options(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    return _json(
        passkeys.assertion_options(
            db,
            passkeys.for_session(operator.session_id),
            passkeys.STEP_UP,
            now(),
            account_id=operator.account_id,
        )
    )


@app.get(FACTORS, response_class=HTMLResponse)
def factors_page(
    request: Request,
    note: str = "",
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    """The operator's ways in. Everyone signed in may look; every change, and
    the sight of a new TOTP secret, needs a fresh second factor: a passkey
    step-up once the account has a passkey (D37)."""
    rows = passkeys.of_account(db, operator.account_id)
    fresh = operator.fresh_for_factors(now(), bool(rows))
    pending = access.pending_totp(db, operator) if fresh else None
    has_totp = access.has_totp(db, operator.account_id)
    context = {
        "operator": operator,
        "fresh": fresh,
        "passkeys": rows,
        "has_totp": has_totp,
        "passkeys_may_go": has_totp or len(rows) > access.PASSKEYS_WITHOUT_TOTP,
        "totp_may_go": has_totp and len(rows) >= access.PASSKEYS_WITHOUT_TOTP,
        "pending": pending,
        "pending_link": totp.uri(pending, operator.name) if pending else "",
        "recovery_left": access.recovery_left(db, operator.account_id),
        "note": NOTES.get(note),
    }
    return _page(request, "factors.html", context)


def _factors(note: str) -> Response:
    return RedirectResponse(f"{FACTORS}?{urlencode({'note': note})}", status_code=303)


@app.post(FACTORS + "/passkeys/options")
def passkey_options(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_factor_step_up),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    return _json(
        passkeys.registration_options(
            db, operator.account_id, operator.name, operator.session_id, now()
        )
    )


@app.post(FACTORS + "/passkeys")
def passkey_add(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_factor_step_up),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    try:
        name = access.add_passkey(
            db, operator, form.get("passkey", ""), form.get("name", ""), now()
        )
    except passkeys.Refused:
        return _factors("passkey-refused")
    _alert(db, operator.name, f"new passkey {name!r}")
    return _factors("passkey-added")


@app.post(FACTORS + "/passkeys/remove")
def passkey_remove(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_factor_step_up),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    try:
        name, ended = access.remove_passkey(
            db, operator, form.get("id", ""), now(), _device_cookie(request)
        )
    except access.FactorNeeded:
        return _factors("factor-needed")
    except LookupError:
        return _factors("")
    _alert(db, operator.name, _with_ended(f"passkey {name!r} removed", ended))
    return _factors("passkey-removed")


@app.post(FACTORS + "/totp/new")
def totp_new(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_factor_step_up),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    access.propose_totp(db, operator)
    return _factors("")


@app.post(FACTORS + "/totp")
def totp_confirm(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_factor_step_up),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    ended = access.confirm_totp(
        db, operator, form.get("code", ""), now(), _device_cookie(request)
    )
    if ended is None:
        return _factors("code-wrong")
    _alert(db, operator.name, _with_ended("new TOTP secret", ended))
    return _factors("totp-set")


@app.post(FACTORS + "/totp/remove")
def totp_remove(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_factor_step_up),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    try:
        ended = access.remove_totp(db, operator, now(), _device_cookie(request))
    except access.FactorNeeded:
        return _factors("factor-needed")
    if ended is None:
        return _factors("")
    _alert(db, operator.name, _with_ended("TOTP removed", ended))
    return _factors("totp-removed")


@app.post("/logout")
def logout(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    access.sign_out(db, operator)
    response = RedirectResponse(LOGIN, status_code=303)
    response.delete_cookie(cookie("session"), path="/", secure=secure(), httponly=True)
    return response


@app.get(HOME, response_class=HTMLResponse)
def home(
    request: Request,
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    context = {
        "operator": operator,
        "recovery_left": access.recovery_left(db, operator.account_id),
        "no_passkey": passkeys.count(db, operator.account_id) == 0,
        "push_stuck": push.stuck(db),
        "push_unsent": push.unsent_without_server(db),
        **_rows(db),
    }
    return _page(request, "home.html", context)


def _rows(db: Session) -> dict[str, Any]:
    return {"rows": customers.overview(customers.stacks(db)), "now": now()}


@app.get(
    "/customers/rows",
    response_class=HTMLResponse,
    dependencies=[Depends(watching_operator)],
)
def customer_rows(request: Request, db: Session = Depends(get_db)) -> Response:
    """The list's rows alone, for its refresh. No cookie is set: `_page` gives
    the CSRF token to pages with a form."""
    return templates.TemplateResponse(
        request, "_customers.html", _rows(db), headers=NO_STORE
    )


def _stack(db: Session, key: str) -> customers.Stack:
    found = customers.stack(db, key)
    if found is None:
        raise HTTPException(status_code=404, detail="No such customer")
    return found


def _day(text: str) -> date | None:
    """A day as the form's list sends it, or None."""
    if not DAY.fullmatch(text):
        return None
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return None
    return day if customers.EARLIEST.date() <= day < customers.LATEST.date() else None


@app.get("/customers/{key}", response_class=HTMLResponse)
def customer_page(
    request: Request,
    key: str,
    note: str = "",
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    """One customer: the stack's state, the four figures of the last seven
    business days with their course, the menu status. None of it is guest
    data. The form for the call list is offered only to a session with a fresh
    second factor."""
    stack = _stack(db, key)
    found = customers.detail(stack)
    status = found.row.status
    context = {
        "operator": operator,
        "key": stack.key,
        "detail": found,
        "now": now(),
        "fresh": operator.fresh(now()),
        "reasons": REASON_WORDS,
        "days": [
            status.business_day - timedelta(days=back) for back in range(DAYS_OFFERED)
        ]
        if status
        else [],
        # This page's own sentences only: a link must not make it say that a
        # factor changed.
        "note": NOTES[note] if note in CUSTOMER_NOTES else None,
        "intakes": intakes.live(db, stack.key),
        "kept_days": intakes.KEEP.days,
    }
    return _page(request, "customer.html", context)


# --- menu intake (#572 PR 1, docs/23 §9) --------------------------------------


def _intake(db: Session, key: str, intake_id: str) -> MenuIntake:
    found = intakes.find(db, key, intake_id)
    if found is None:
        raise HTTPException(status_code=404, detail="No such intake")
    return found


@app.post("/customers/{key}/intakes", response_class=HTMLResponse)
def intake_open(
    request: Request,
    key: str,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    stack = _stack(db, key)
    intake = intakes.create(db, stack.key, operator.name, now())
    return RedirectResponse(
        f"/customers/{stack.key}/intakes/{intake.id}", status_code=303
    )


@app.get("/customers/{key}/intakes/{intake_id}", response_class=HTMLResponse)
def intake_page(
    request: Request,
    key: str,
    intake_id: str,
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    intake = _intake(db, key, intake_id)
    intakes.touch(db, intake, now())
    found = intakes.files(db, intake)
    context = {
        "operator": operator,
        "key": key,
        "intake": intake,
        "files": found,
        "pages": sum(f.pages or 0 for f in found),
        "waiting": any(f.pages is None and f.refused is None for f in found),
        "max_files": intakes.MAX_FILES,
        "max_pages": intakes.MAX_PAGES,
        "max_mb": intakes.MAX_BYTES // (1024 * 1024),
        "kept_days": intakes.KEEP.days,
    }
    return _page(request, "intake.html", context)


@app.post("/customers/{key}/intakes/{intake_id}/files")
async def intake_upload(
    request: Request,
    key: str,
    intake_id: str,
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    """One file as the raw request body (`api/gui/ts/intake.ts`), streamed to
    the volume with its cap: no multipart parser and no copy in memory or /tmp.
    The CSRF token travels as a header, as the operations view sends it."""
    _checked(request, {"csrf_token": request.headers.get("x-csrf-token", "")})
    intake = _intake(db, key, intake_id)
    # Back to the pool while a slow body streams; `admit` reads the row again.
    db.close()
    declared = request.headers.get("content-length", "")
    try:
        if declared.isdecimal() and int(declared) > intakes.MAX_BYTES:
            raise intakes.Refused(
                say("menu.too_large", mb=intakes.MAX_BYTES // (1024 * 1024)), 413
            )
        file_id, part, found, size = await intakes.receive(request.stream(), intake)
        intakes.admit(db, intake, file_id, part, found, size, operator.name, now())
    except intakes.Refused as refused:
        return JSONResponse(
            {"refused": str(refused.reason)},
            status_code=refused.status,
            headers=NO_STORE,
        )
    return JSONResponse({"file": str(file_id)}, status_code=201, headers=NO_STORE)


@app.get("/customers/{key}/intakes/{intake_id}/pages/{file_id}/{number}")
def intake_page_image(
    key: str,
    intake_id: str,
    file_id: str,
    number: int,
    _: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    """A sanitised page, shown inline as exactly a PNG; no route reads `in/`."""
    found = intakes.page(db, _intake(db, key, intake_id), file_id, number)
    if found is None:
        raise HTTPException(status_code=404, detail="No such page")
    return Response(
        found,
        media_type="image/png",
        headers={
            **NO_STORE,
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/customers/{key}/intakes/{intake_id}/delete", response_class=HTMLResponse)
def intake_remove(
    request: Request,
    key: str,
    intake_id: str,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    _checked(request, form)
    intake = _intake(db, key, intake_id)
    intakes.remove(db, intake, operator.name, now(), "removed by the operator")
    # The stored key, not the path's: the same text, known to the database.
    return RedirectResponse(f"/customers/{intake.customer_key}", status_code=303)


# --- menu review (#572 PR 3) ------------------------------------------------
REVIEW_PROBLEMS = say("review.problems")
REVIEW_EMPTY = say("review.empty")
REVIEW_WAITING = say("review.waiting")


def _review_context(
    operator: access.Operator,
    key: str,
    intake: MenuIntake,
    pages: list[tuple[uuid.UUID, int]],
    draft: review.Draft,
    form: dict[str, str],
) -> dict[str, Any]:
    """The review page: each page with its rows, rows without a page last."""
    context = _menu_context(operator, key, form)
    context["files"] = review.files(draft)
    found = review.check(draft)
    rows: list[list[tuple[int, review.Item]]] = [[] for _ in range(len(pages) + 1)]
    for index, item in enumerate(draft.items):
        known = 0 < item.page <= len(pages)
        rows[item.page - 1 if known else -1].append((index, item))
    groups = [
        {"ordinal": n, "file": f, "number": p, "rows": rows[n - 1]}
        for n, (f, p) in enumerate(pages, start=1)
    ] + [{"ordinal": review.NO_PAGE, "file": None, "number": 0, "rows": rows[-1]}]
    return context | {
        "intake": intake,
        "groups": groups,
        "draft": draft,
        "warned": found,
        "unconfirmed": review.unconfirmed(draft),
        "imported": False,
        "seen": review.seen(draft),
    }


def _pages(db: Session, intake: MenuIntake) -> list[tuple[uuid.UUID, int]]:
    """The intake's sanitised pages in the order the intake page shows them:
    a row's page ordinal and the extraction's `page` column count this way."""
    return [
        (f.id, n)
        for f in intakes.files(db, intake)
        for n in range(1, (f.pages or 0) + 1)
    ]


def _store(db: Session, intake: MenuIntake, draft: review.Draft) -> None:
    """The rows onto the intake under its row lock: a removal that committed
    meanwhile (which clears the draft) is never undone by a late save."""
    locked = intakes.lock_row(db, intake.id)
    if locked is None or locked.deleted_at is not None:
        db.rollback()
        raise HTTPException(status_code=404, detail="No such intake")
    locked.draft = draft.as_json()
    locked.touched_at = now()
    db.commit()


@app.get("/customers/{key}/intakes/{intake_id}/review", response_class=HTMLResponse)
def review_page(
    request: Request,
    key: str,
    intake_id: str,
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    intake = _intake(db, key, intake_id)
    intakes.touch(db, intake, now())
    pages = _pages(db, intake)
    draft = review.from_json(intake.draft)
    context = _review_context(operator, intake.customer_key, intake, pages, draft, {})
    return _page(request, "review.html", context)


@app.post("/customers/{key}/intakes/{intake_id}/review", response_class=HTMLResponse)
def review_save(
    request: Request,
    key: str,
    intake_id: str,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    """Save the rows, and with them one of: add a row to a page (`add:<n>`),
    add an option row, load a CSV set (replaces the rows), or spread an option
    over many dishes. Nothing reaches the customer's stack here."""
    _checked(request, form)
    intake = _intake(db, key, intake_id)
    pages = _pages(db, intake)
    draft = review.from_form(form, len(pages), review.from_json(intake.draft))
    action = form.get("action", "save")
    said: tuple[str, str | Say] | None = None
    if action.startswith("add:"):
        if len(draft.items) < review.MAX_ITEMS:
            draft.items.append(review.Item(page=review.ordinal(action[4:], len(pages))))
    elif action == "add_option":
        if len(draft.options) < review.MAX_OPTIONS:
            draft.options.append(review.Option())
    elif action == "load":
        # The load form carries no rows: a refused set keeps the saved ones.
        draft = review.from_json(intake.draft)
        sent, _ = _menu_set(form)
        told: list[str] = []
        if review.MENU_FILE not in sent:
            said = ("danger", MENU_EMPTY)
        elif any(
            f.pages is None and f.refused is None for f in intakes.files(db, intake)
        ):
            said = ("danger", REVIEW_WAITING)
        else:
            try:
                draft = review.loaded(sent, len(pages), told)
            except ValueError as refused:
                said = ("danger", str(refused))
            else:
                said = (
                    "warn" if told else "ok",
                    " ".join(
                        [
                            text(
                                "review.loaded",
                                items=len(draft.items),
                                options=len(draft.options),
                            ),
                            *told,
                        ]
                    ),
                )
    elif action == "spread":
        added = review.spread(
            draft,
            form.get("spread_target", ""),
            form.get("spread_group", ""),
            form.get("spread_option", ""),
            form.get("spread_delta", ""),
        )
        said = ("ok" if added else "warn", say("review.spread_added", n=added))
    elif action != "save":
        raise HTTPException(status_code=404, detail="No such step")
    _store(db, intake, draft)
    context = _review_context(operator, intake.customer_key, intake, pages, draft, form)
    context["said"] = said
    return _page(request, "review.html", context)


@app.post(
    "/customers/{key}/intakes/{intake_id}/review/import", response_class=HTMLResponse
)
def review_import(
    request: Request,
    key: str,
    intake_id: str,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    """Check (dry run) or import the reviewed rows through the menu import of
    PR 2: the same reason, fingerprint and one-time token. Every price must be
    confirmed before the import; a successful import deletes the intake's
    files and rows at once. The rows are saved before the step-up is asked
    for, so a second factor that ran out loses no edit (the browser comes
    back to the review); every other dangerous action keeps `require_step_up`."""
    _checked(request, form)
    intake = _intake(db, key, intake_id)
    stack = _stack(db, intake.customer_key)
    pages = _pages(db, intake)
    draft = review.from_form(form, len(pages), review.from_json(intake.draft))
    _store(db, intake, draft)
    if not operator.fresh(now()):
        raise _to_step_up(request, form)
    context = _review_context(operator, stack.key, intake, pages, draft, form)
    if form.get("action") == "import" and context["unconfirmed"]:
        context["said"] = (
            "danger",
            say("review.unconfirmed", n=context["unconfirmed"]),
        )
        return _page(request, "review.html", context, 409)
    if not draft.items:
        # An empty import changes nothing but would delete the uploaded pages.
        context["said"] = ("danger", REVIEW_EMPTY)
        return _page(request, "review.html", context, 409)
    if form.get("action") == "import" and context["warned"].errors:
        # The review's own checks (a price or surcharge not in the docs/14
        # form) block too: the importer would read an empty surcharge as 0.
        context["said"] = ("danger", REVIEW_PROBLEMS)
        return _page(request, "review.html", context, 409)
    status = _import_set(db, operator, stack, form, context)
    found = context["found"]
    if found is not None:
        # The stack sends its warnings twice, once in the report.
        told = found.report.warnings if found.report else found.warnings
        context["warned"] = review.check(draft, found.errors, told)
    if found is not None and found.report and not found.report.dry_run:
        intakes.remove(db, intake, operator.name, now(), "imported")
        context["imported"] = True
    return _page(request, "review.html", context, status)


@app.post("/customers/{key}/calls", response_class=HTMLResponse)
def customer_calls(
    request: Request,
    key: str,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_step_up),
    db: Session = Depends(get_db),
) -> Response:
    """The calls of one business day: guest data (docs/23 §8). A post, so the
    page's CSRF token stands before it: a link from another page of the same
    site could not ask in the operator's name. The reason is a listed category
    and a ticket number, the actor is the session's account, and the question
    is in the operator's audit before the stack is asked; what came of it
    (how many calls were shown, or why none) is a second row. Nothing is
    kept: the answer is one page, not stored by the browser."""
    _checked(request, form)
    stack = _stack(db, key)
    category, day = form.get("reason", ""), _day(form.get("day", ""))
    reason = ops_reason.reason(category, form.get("reference", ""))
    if reason is None or day is None:
        return RedirectResponse(
            f"/customers/{stack.key}?{urlencode({'note': REASON_NEEDED})}",
            status_code=303,
        )
    reference = reason.partition(" ")[2]
    access.audit(
        db,
        operator.name,
        "customer.calls_asked",
        {"reason": category, "reference": reference, "day": day.isoformat()},
        target=stack.key,
    )
    db.commit()
    found = customers.calls(stack, day, operator.name, reason)
    # The row above says a read was tried. This one says what the operator
    # saw: a count, or one of this module's own sentences, nothing of a guest.
    access.audit(
        db,
        operator.name,
        "customer.calls_not_shown"
        if isinstance(found, str)
        else "customer.calls_shown",
        {"day": day.isoformat()}
        | (
            {"problem": found}
            if isinstance(found, str)
            else {"calls": len(found.calls)}
        ),
        target=stack.key,
    )
    db.commit()
    context = {
        "operator": operator,
        "key": stack.key,
        "day": day,
        "reason": REASON_WORDS[category],
        "reference": reference,
        "calls": None if isinstance(found, str) else found,
        "problem": found if isinstance(found, str) else "",
    }
    return _page(request, "calls.html", context)


@app.get(DEV, response_class=HTMLResponse)
def dev_tools(
    request: Request,
    note: str = "",
    operator: access.Operator = Depends(require_operator),
    db: Session = Depends(get_db),
) -> Response:
    """The dev tools (docs/23 §5): the recorded eval runs and measurements,
    which hold nothing of a guest, and the form for the log of one call, which
    is offered only to a session with a fresh second factor."""
    context = {
        "operator": operator,
        "nav": "dev",
        "evals": results.table(settings.operator_metrics_dir, results.EVALS),
        "measurements": results.table(
            settings.operator_metrics_dir, results.MEASUREMENTS
        ),
        "keys": [stack.key for stack in customers.stacks(db)],
        "fresh": operator.fresh(now()),
        "reasons": REASON_WORDS,
        "note": NOTES[note] if note == CALL_NEEDED else None,
    }
    return _page(request, "dev.html", context)


@app.post(DEV + "/call", response_class=HTMLResponse)
def dev_call(
    request: Request,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_step_up),
    db: Session = Depends(get_db),
) -> Response:
    """The log of one call by its id: what a guest did, so everything of the
    call list holds here (`customer_calls`): a post with the page's CSRF
    token, the step-up, a listed reason, the session's account as the actor,
    the question in the operator's audit before the stack is asked and what
    came of it as a second row. The stack is asked with a GET; nothing is
    changed there or kept here."""
    _checked(request, form)
    category, key = form.get("reason", ""), form.get("customer", "")
    reason = ops_reason.reason(category, form.get("reference", ""))
    wanted = form.get("call_id", "").strip().lower()
    if reason is None or not key or not CALL_ID.fullmatch(wanted):
        return RedirectResponse(
            f"{DEV}?{urlencode({'note': CALL_NEEDED})}", status_code=303
        )
    stack = _stack(db, key)
    call_id = uuid.UUID(wanted)
    reference = reason.partition(" ")[2]
    access.audit(
        db,
        operator.name,
        "customer.call_log_asked",
        {"reason": category, "reference": reference, "call": str(call_id)},
        target=stack.key,
    )
    db.commit()
    found = customers.call_log(stack, call_id, operator.name, reason)
    if isinstance(found, str):
        call, problem = None, found
    else:
        call = found.call
        problem = "" if call else customers.NO_SUCH_CALL
    # What the operator saw: a number of tool calls, or one of this module's
    # own sentences. Nothing of a guest.
    access.audit(
        db,
        operator.name,
        "customer.call_log_shown" if call else "customer.call_log_not_shown",
        {"call": str(call_id)}
        | ({"tool_calls": len(call.tool_calls)} if call else {"problem": problem}),
        target=stack.key,
    )
    db.commit()
    context = {
        "operator": operator,
        "nav": "dev",
        "key": stack.key,
        "call_id": str(call_id),
        "reason": REASON_WORDS[category],
        "reference": reference,
        "name": "" if isinstance(found, str) else found.tenant.name,
        "answered": not isinstance(found, str),
        "call": call,
        "problem": problem,
    }
    return _page(request, "call_log.html", context)


@app.get(NEW_CUSTOMER, response_class=HTMLResponse)
def new_customer(
    request: Request, operator: access.Operator = Depends(require_operator)
) -> Response:
    """The steps to a new customer and their commands, as text (the plan of
    #571: the browser never runs provisioning). No form and no field: a stack
    is made by `scripts/new_stack.py` on the host and enters the registry by
    the command line, which hold the rules for a key, an address and a
    token."""
    context = {
        "operator": operator,
        "nav": "new",
        "key_length": customers.KEY_MAX_LENGTH,
        "reserved": sorted(customers.RESERVED_KEYS),
    }
    return _page(request, "new_customer.html", context)


def _said(
    step: customers.Step, found: customers.StackAccess | str
) -> tuple[str, str | Say, str] | None:
    """What the manage page says after a step: a tone, a sentence, and the
    secret the step shows once. Read from the stack's answer, not from what
    was asked for; a problem is this module's or `customers`' own sentence."""
    if isinstance(found, str):
        # `customers`' sentences are the ends of a row of the list ("alpha:
        # not reachable"); here the stack is named in front of them.
        if found == customers.STALE:
            return "danger", STALE_PAGE, ""
        by_rule = found == customers.REFUSED_BY_RULE
        problem: str | Say | None = REFUSALS.get(step.name) if by_rule else None
        problem = problem or say("manage.stack_says", found=_word(found, PROBLEMS, ""))
        if _unclear(step, found):
            problem += UNSURE
        return "danger", problem, ""
    which = step.detail.get("which", "")
    if step.name == "pin_show":
        if found.pin is None:
            return "warn", say(f"manage.pin_none_{which}"), ""
        return "ok", say(f"manage.pin_shown_{which}"), found.pin
    if step.name == "pin_set":
        return "ok", say(f"manage.pin_changed_{which}"), ""
    if step.name == "sign_out":
        if found.signed_out is None:
            return "warn", say("manage.out_unknown"), ""
        if not found.signed_out:
            return "warn", say("manage.out_none"), ""
        count = "one" if found.signed_out == 1 else "many"
        return "ok", say(f"manage.out_{count}", n=found.signed_out), ""
    if step.name == "setup_link" and found.link:
        until = _shown(found.link_expires_at)
        shown = (
            say("manage.link_shown_until", until=until)
            if until
            else say("manage.link_shown")
        )
        no_host = NO_HOST if found.link.startswith("/") else ""
        return "ok", shown + no_host, found.link
    if step.name == "call_mode":
        mode = found.call_mode or say("common.not_set")
        return "ok", say("manage.mode_is", mode=mode), ""
    if step.name == "team_phone":
        number = found.team_phone or say("manage.no_number")
        return "ok", say("manage.team_today", number=number), ""
    if step.name == "team_phone_standard":
        number = found.team_phone_standard or say("manage.no_number")
        return "ok", say("manage.team_standard_is", number=number), ""
    return None


def _unclear(step: customers.Step, found: customers.StackAccess | str) -> bool:
    """Whether nobody knows what a step did: it changes something, and the
    stack gave neither its answer nor one of the refusals that come before
    anything is done."""
    return (
        isinstance(found, str) and step.changes and found not in customers.NOTHING_DONE
    )


def _form_token(key: str) -> str:
    """The purpose a manage page's token is kept under: one per session and
    customer, so the page of one customer sends nothing to another."""
    return f"manage:{key}"


@app.post("/customers/{key}/manage/{action}", response_class=HTMLResponse)
def customer_manage(
    request: Request,
    key: str,
    action: str,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_step_up),
    db: Session = Depends(get_db),
) -> Response:
    """One step on a customer's access or call routing (docs/23 §5 and §8):
    the read that opens the page, a PIN shown or set, devices signed out, a
    setup link, the call mode, the team number. Each is a post behind the
    step-up with the page's CSRF token and a reason, as the call list; the
    actor is the session's account; the step is in the operator's audit before
    the stack is asked, and what came of it is a second row (done, not done,
    or unclear when nobody knows). Neither row holds a PIN, a link or a
    number. The answer is one page that is not stored: a shown PIN or a new
    link exists nowhere on the operator's side after it.

    A step that changes something is taken once: its form carries a token of
    the page it came from (kept like a passkey challenge: one per session and
    customer, single use, five minutes), so a reload of the answer, the Back
    button or a second tab's older page sends nothing a second time. It also
    carries the version of the state its page showed: a step from a page the
    restaurant changed since is refused by the stack, and the page then reads
    the state again by itself (#811)."""
    _checked(request, form)
    stack = _stack(db, key)
    if action not in customers.STEPS:
        raise HTTPException(status_code=404, detail="No such step")
    category = form.get("reason", "")
    reason = ops_reason.reason(category, form.get("reference", ""))
    if reason is None:
        return RedirectResponse(
            f"/customers/{stack.key}?{urlencode({'note': STEP_REASON_NEEDED})}",
            status_code=303,
        )
    reference = reason.partition(" ")[2]
    context: dict[str, Any] = {
        "operator": operator,
        "key": stack.key,
        "category": category,
        "reason": REASON_WORDS[category],
        "reference": reference,
        "max_devices": customers.MAX_DEVICES,
        "access": None,
        "once": "",
    }
    step = customers.step(action, form)
    if step is None:
        context["said"] = ("danger", NOT_SENT, "")
        return _page(request, "manage.html", context, 400)
    holder = passkeys.for_session(operator.session_id)
    if step.changes:
        try:
            sent = bytes.fromhex(form.get("once", ""))
        except ValueError:
            sent = b""
        purpose = _form_token(stack.key)
        if not sent or passkeys.take(db, holder, purpose, now(), sent) is None:
            context["said"] = ("danger", SENT_BEFORE, "")
            return _page(request, "manage.html", context, 409)

    def ask(step: customers.Step) -> customers.StackAccess | str:
        name = f"customer.{step.name}"
        access.audit(
            db,
            operator.name,
            f"{name}_asked",
            {"reason": category, "reference": reference} | step.detail,
            target=stack.key,
        )
        db.commit()
        found = customers.manage(stack, step, operator.name, reason)
        # What the operator saw of it: done, one of our own sentences why not,
        # or that sentence under "unclear" when the stack may have done it.
        if not isinstance(found, str):
            outcome = "done"
        else:
            outcome = "unclear" if _unclear(step, found) else "not_done"
        access.audit(
            db,
            operator.name,
            f"{name}_{outcome}",
            step.detail | ({"problem": found} if isinstance(found, str) else {}),
            target=stack.key,
        )
        db.commit()
        return found

    found = ask(step)
    context["said"] = _said(step, found)
    unversioned = step.changes and "seen" not in (step.body or {})
    if found == customers.STALE or (unversioned and found == customers.NOT_TAKEN):
        # Nothing was done; the page reads what holds now, as "Read the state
        # again" would, with the same reason (#811).
        stale = found == customers.STALE
        found = ask(customers.Step("access", customers.ACCESS_PATH))
        if isinstance(found, str):
            if stale:
                context["said"] = (
                    "danger",
                    STALE_PAGE
                    + say("manage.read_again", found=_word(found, PROBLEMS, "")),
                    "",
                )
        elif not stale and found.version:
            context["said"] = ("danger", STACK_UPDATED, "")
    if not isinstance(found, str):
        context["access"] = found
        context["once"] = passkeys.issue(
            db, holder, _form_token(stack.key), now()
        ).hex()
    return _page(request, "manage.html", context)


# The menu import (#572 PR 2): a ready CSV set of docs/14, checked by a dry run
# on the customer's stack, then imported from the page that showed the check.
MENU_CHANGED = say("menu.changed")
MENU_EMPTY = say("menu.nothing_sent")


def _menu_token(key: str, fingerprint: str) -> str:
    """The page's token holds for the set its check covered, nothing else."""
    return f"menu:{key}:{fingerprint}"


def _menu_set(form: dict[str, str]) -> tuple[dict[str, str], dict[str, bool]]:
    """The files the form holds (an empty field is a file not given) and the
    two switches, as the stack takes them."""
    files = {
        # A byte order mark of a spreadsheet export is no part of the header,
        # and a browser sends a text field's line breaks as CRLF: the script
        # reads them as LF, so a quoted multi-line cell is stored the same.
        name: form[name]
        .removeprefix("\ufeff")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        for name in customers.MENU_FILES
        if form.get(name, "").strip()
    }
    switches = {
        "apply_price_changes": form.get("apply_price_changes") == "on",
        "deactivate_missing": form.get("deactivate_missing") == "on",
    }
    return files, switches


def _fingerprint(files: dict[str, str], switches: dict[str, bool]) -> str:
    """What a check covered: the import is taken only for the same set."""
    text = json.dumps([files, switches], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _menu_context(
    operator: access.Operator, key: str, form: dict[str, str]
) -> dict[str, Any]:
    files, switches = _menu_set(form)
    return {
        "operator": operator,
        "key": key,
        "reasons": MENU_REASON_WORDS,
        "category": form.get("reason", ""),
        "reference": form.get("reference", ""),
        "files": files,
        "file_names": customers.MENU_FILES,
        "switches": switches,
        "found": None,
        "said": None,
        "once": "",
        "checked": "",
    }


@app.get("/customers/{key}/menu", response_class=HTMLResponse)
def menu_page(
    request: Request,
    key: str,
    operator: access.Operator = Depends(require_step_up),
    db: Session = Depends(get_db),
) -> Response:
    """The empty form: nothing is asked of the stack yet."""
    stack = _stack(db, key)
    return _page(request, "menu.html", _menu_context(operator, stack.key, {}))


@app.post("/customers/{key}/menu", response_class=HTMLResponse)
def menu_import(
    request: Request,
    key: str,
    form: dict[str, str] = Depends(_form),
    operator: access.Operator = Depends(require_step_up),
    db: Session = Depends(get_db),
) -> Response:
    """A dry run (`check`) or the import (`import`) of the set the form holds.
    Both are in the operator's audit before the stack is asked, with what came
    of it in a second row; the stack writes its own `menu.imported` row with
    the account and reason. The import is taken once (the page's token, as the
    manage page) and only for the set its check covered: the token is bound to
    the set's fingerprint (`checked`), so a set edited after the check is
    checked again, never imported unseen."""
    _checked(request, form)
    stack = _stack(db, key)
    context = _menu_context(operator, stack.key, form)
    status = _import_set(db, operator, stack, form, context)
    return _page(request, "menu.html", context, status)


def _import_set(
    db: Session,
    operator: access.Operator,
    stack: customers.Stack,
    form: dict[str, str],
    context: dict[str, Any],
) -> int:
    """The check or import of the set in `context` (the menu page's and the
    intake review's), its outcome written into `context`; the page's status."""
    files, switches = context["files"], context["switches"]
    action = form.get("action", "")
    if action not in ("check", "import"):
        raise HTTPException(status_code=404, detail="No such step")
    reason = ops_reason.reason(
        context["category"], context["reference"], ops_reason.MENU_REASONS
    )
    if reason is None:
        context["said"] = ("danger", say("menu.need_reason"))
        return 400
    if customers.MENU_FILES[0] not in files:
        context["said"] = ("danger", MENU_EMPTY)
        return 400
    dry_run = action == "check"
    fingerprint = _fingerprint(files, switches)
    if not dry_run:
        if form.get("checked", "") != fingerprint:
            context["said"] = ("danger", MENU_CHANGED)
            return 409
        try:
            sent = bytes.fromhex(form.get("once", ""))
        except ValueError:
            sent = b""
        holder = passkeys.for_session(operator.session_id)
        if (
            not sent
            or passkeys.take(
                db, holder, _menu_token(stack.key, fingerprint), now(), sent
            )
            is None
        ):
            context["said"] = ("danger", SENT_BEFORE)
            return 409
    detail = {
        "reason": context["category"],
        "reference": reason.partition(" ")[2],
        "dry_run": dry_run,
        "files": sorted(files),
    } | switches
    access.audit(
        db, operator.name, "customer.menu_import_asked", detail, target=stack.key
    )
    db.commit()
    found = customers.import_menu(
        stack, files, dry_run=dry_run, actor=operator.name, reason=reason, **switches
    )
    if isinstance(found, str):
        unclear = not dry_run and found not in customers.NOTHING_DONE
        outcome = "unclear" if unclear else "not_done"
        said = say(
            "menu.stack_said_unclear" if unclear else "menu.stack_said",
            customer=stack.key,
            found=_word(found, PROBLEMS, ""),
        )
        context["said"] = ("danger", said)
    else:
        outcome = "done" if found.report else "unclear" if found.unclear else "not_done"
        context["found"] = found
        if found.report and dry_run:
            context["checked"] = fingerprint
            context["once"] = passkeys.issue(
                db,
                passkeys.for_session(operator.session_id),
                _menu_token(stack.key, fingerprint),
                now(),
            ).hex()
    problem = found if isinstance(found, str) else found.problem
    access.audit(
        db,
        operator.name,
        f"customer.menu_import_{outcome}",
        detail | ({"problem": problem} if problem else {}),
        target=stack.key,
    )
    db.commit()
    return 200
