"""Einstiegspunkt der Agent-API.

Stand: Gerüst. Die Tools kommen in api/tools/ dazu, siehe docs/04_API_TOOLS.md.
Jede Antwort folgt der Hülle aus docs/04 §1. Der Agent liest unsere Antworten vor,
deshalb darf nie ein Stacktrace nach außen gelangen.
"""

from collections.abc import AsyncIterator, Generator
from contextlib import asynccontextmanager
from threading import Lock
from time import monotonic

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException

from api.config import LOCAL_ENVS, settings
from api.core import envelope
from api.core.auth import require_kitchen_token, require_ops_token, require_token
from api.core.database_role import refuse_a_superuser_role
from api.core.errors import AppError
from api.core.logging import (
    configure_logging,
    error_text,
    get_logger,
    request_context_middleware,
)
from api.core.time import utcnow
from api.core.tool_log import tool_call_log_middleware
from api.db import bounded_sessions, engine, get_db
from api.domain.calls import end_call, start_call
from api.gui import mount_gui
from api.gui.session import no_store, slide_cookies
from api.jobs import monitor
from api.kitchen.router import router as kitchen_router
from api.ops.network import ops_network_only
from api.ops.router import router as ops_router
from api.schemas.calls import EndCallRequest, StartCallRequest
from api.tools.router import router as tools_router

configure_logging(settings.log_level)
logger = get_logger("api")

# The interactive description and the schema list every path. They help while
# developing and tell everyone else what to aim at, so they exist in dev only.
_DESCRIBED = settings.env == "dev"


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Like the token check in api/config.py, but it needs the database.
    refuse_a_superuser_role(settings.env, engine)
    # /health has a pool of its own: with a database that is down at start, a
    # check only on `engine` would leave /health at 200 on a superuser's
    # connection while every request of the tablet fails (#1158 A2).
    refuse_a_superuser_role(settings.env, _health_sessions.kw["bind"])
    yield


app = FastAPI(
    title="Maex Voice-Agent API",
    version="0.1.0",
    lifespan=_lifespan,
    docs_url="/docs" if _DESCRIBED else None,
    redoc_url="/redoc" if _DESCRIBED else None,
    openapi_url="/openapi.json" if _DESCRIBED else None,
)
# Innermost: before routing and body parsing, and still logged (#888 C4).
app.middleware("http")(ops_network_only)
app.middleware("http")(tool_call_log_middleware)
app.middleware("http")(request_context_middleware)
app.middleware("http")(slide_cookies)
app.middleware("http")(no_store)
app.include_router(tools_router)
app.include_router(kitchen_router)
app.include_router(ops_router)
mount_gui(app)


# A pool of its own with a 2 s bound: a database that stalls at the network
# level holds no connection of the requests' pool through a row of probes.
_health_sessions = bounded_sessions(2000)


def health_db() -> Generator[Session]:
    with _health_sessions() as session:
        yield session


# /health is public (deploy/Caddyfile): a probe's answer holds this long, so
# anonymous requests do not each cost a database round trip (#1158 A1). Far
# below the healthcheck's 15 s and the uptime check's minute.
HEALTH_PROBE_SECONDS = 5.0
# The last probe: its database (a new engine probes at once), when, and whether
# all was well.
_health_seen: list[tuple[object, float, bool]] = []
# One shared probe at a time, never waited for: during a stall every expired
# request would wait on its own probe, and a slow failure finishing last would
# overwrite a newer "ok".
_health_probing = Lock()
# The dispatcher's silence counts from here at the earliest (monitor.silent).
_started = utcnow()


# Postgres: undefined table, undefined column.
SCHEMA_BEHIND = ("42P01", "42703")


def _probe(session: Session) -> bool:
    """Whether the stack is well. The cause goes to the log only, as `cause` of
    a `health:` line: anyone may read /health (#1322 A1)."""
    try:
        session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - any failure is a database that is down
        logger.error(
            "health: the database does not answer",
            extra={"extra": {"cause": "database_down", "error": error_text(exc)}},
        )
        return False
    if settings.env in LOCAL_ENVS:
        return True
    try:
        # Its alarms die with the dispatcher, so only this can tell (infra-1).
        silent = monitor.silent(session, utcnow(), _started)
    except Exception as exc:  # noqa: BLE001 - the database answers, the read fails
        # A missing job_heartbeats or column (a late migration, a restore
        # from before 049) is no reason to restore a backup, as database_down
        # says; a timeout, a lost connection or a missing grant is not a
        # migration either (#1273).
        behind = getattr(getattr(exc, "orig", None), "sqlstate", None) in SCHEMA_BEHIND
        cause = "schema_behind" if behind else "database_down"
        logger.error(
            "health: the dispatcher's heartbeat cannot be read",
            extra={"extra": {"cause": cause, "error": error_text(exc)}},
        )
        return False
    if silent:
        logger.error(
            "health: no monitor pass of the dispatcher",
            extra={"extra": {"cause": "dispatcher_silent"}},
        )
        return False
    return True


@app.get("/health")
def health(session: Session = Depends(health_db)) -> JSONResponse:
    """The off-site uptime check and the container's healthcheck read this,
    and nothing else would see a dead customer database (docs/02 section 5,
    #1130) or a silent dispatcher, whose alarms are gone with it: 503 when
    either is the case, or when the heartbeat cannot be read (#1273). The body
    never says which: it is public, the log names the cause (#1322 A1)."""
    bind, now = session.get_bind(), monotonic()
    seen = _health_seen[-1] if _health_seen else None
    if seen is not None and seen[0] is not bind:
        seen = None
    # A probe already running: answer with the last result.
    stale = seen is None or now - seen[1] >= HEALTH_PROBE_SECONDS
    if stale and _health_probing.acquire(blocking=False):
        try:
            seen = (bind, now, _probe(session))
            _health_seen[:] = [seen]
        finally:
            _health_probing.release()
    elif seen is None:
        # No result to answer with: probe alongside the running one rather than
        # queue behind it, so requests never wait on each other.
        seen = (bind, now, _probe(session))
    if not seen[2]:
        return JSONResponse({"status": "down"}, status_code=503)
    return JSONResponse({"status": "ok"})


@app.post("/v1/tools/ping", dependencies=[Depends(require_token)])
def ping() -> JSONResponse:
    """Beweist, dass Auth und Antwort-Hülle stehen. Wird später entfernt."""
    return envelope.ok({"pong": True})


def calls_start(
    body: StartCallRequest, session: Session = Depends(get_db)
) -> JSONResponse:
    """Anruf-Log beginnt (docs/04 §Endpunkte). Liefert die call_id für alle
    folgenden Tool-Aufrufe der Plattform."""
    result = start_call(session, body)
    return envelope.ok(result.model_dump(mode="json"))


def add_local_routes(target: FastAPI, env: str) -> None:
    """Routes that exist in dev and test only (Maxi, 03.11.2026, #252).

    `/v1/calls/start` takes any caller ID, and recognition trusts
    `calls.caller_id`, so a token holder could open a call in the name of any
    guest. The voice layer opens its calls in its own process
    (`telephony/handler.py`), so outside dev and test nothing needs the route.
    `/v1/calls/end` goes the same way (Maxi, 03.11.2026): it ends a call's log
    early for whoever holds the token and the call's id.
    """
    if env in LOCAL_ENVS:
        for path, endpoint in (
            ("/v1/calls/start", calls_start),
            ("/v1/calls/end", calls_end),
        ):
            target.add_api_route(
                path,
                endpoint,
                methods=["POST"],
                dependencies=[Depends(require_token)],
            )


def calls_end(body: EndCallRequest, session: Session = Depends(get_db)) -> JSONResponse:
    """Anruf-Log schließt (docs/04 §Endpunkte)."""
    result = end_call(session, body)
    return envelope.ok(result.model_dump(mode="json"))


add_local_routes(app, settings.env)


def _status(request: Request, status: int, gui_status: int) -> int:
    """The voice platform needs 200 to hand the envelope to the agent; htmx
    swaps every answer below 400 into the page (app.js), so below /gui an error
    keeps an error status."""
    if status < 400 and request.url.path.startswith("/gui/"):
        return gui_status
    return status


@app.exception_handler(AppError)
def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    response = envelope.from_error(exc)
    response.status_code = _status(request, exc.status, 500)
    return response


# The token check of each prefix. FastAPI parses a body before the router's
# dependencies run, so a body it cannot parse reached the handler below
# without any token check (#811): a stranger's `{` got `invalid_input`.
_TOKEN_CHECKS = (
    ("/v1/tools/", require_token),
    ("/v1/calls/", require_token),
    ("/v1/kitchen/", require_kitchen_token),
    ("/v1/ops/", require_ops_token),
)


@app.exception_handler(RequestValidationError)
def validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    for prefix, check in _TOKEN_CHECKS:
        if request.url.path.startswith(prefix):
            try:
                check(request.headers.get("authorization", ""))
            except AppError as refused:
                return app_error_handler(request, refused)
    first = exc.errors()[0] if exc.errors() else {}
    field = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
    return envelope.fail(
        "invalid_input",
        f"{field}: {first.get('msg', 'ungültige Eingabe')}",
        status=_status(request, 200, 422),
    )


@app.exception_handler(HTTPException)
def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    """Starlette's class, the parent of FastAPI's: registered for the child
    only, the errors the framework raises itself (unknown path, wrong method, a
    body its parser gives up on) answered `{"detail": ...}` past the envelope."""
    code = "not_found" if exc.status_code == 404 else "invalid_input"
    response = envelope.fail(code, str(exc.detail), status=exc.status_code)
    # What the framework says besides the body, `Allow` on a 405 for one.
    response.headers.update(exc.headers or {})
    return response


@app.exception_handler(Exception)
def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unbehandelter Fehler", exc_info=exc)
    return envelope.fail(
        "service_unavailable",
        "interner Fehler",
        say=envelope.SAY_ON_FAILURE,
        status=_status(request, 200, 500),
    )
