"""Entry point of the Agent API.

State: skeleton. The tools are added in api/tools/, see docs/04_API_TOOLS.md.
Every response follows the envelope from docs/04 §1. The agent reads our
responses aloud, so a stack trace must never get out.
"""

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from api.config import settings
from api.core import envelope
from api.core.auth import require_token
from api.core.errors import AppError
from api.core.logging import configure_logging, get_logger, request_context_middleware
from api.core.tool_log import tool_call_log_middleware
from api.db import get_db
from api.domain.calls import end_call, start_call
from api.gui import mount_gui
from api.kitchen.router import router as kitchen_router
from api.schemas.calls import EndCallRequest, StartCallRequest
from api.tools.router import router as tools_router

configure_logging(settings.log_level)
logger = get_logger("api")

app = FastAPI(title="Maex Voice-Agent API", version="0.1.0")
app.middleware("http")(tool_call_log_middleware)
app.middleware("http")(request_context_middleware)
app.include_router(tools_router)
app.include_router(kitchen_router)
mount_gui(app)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "env": settings.env}


@app.post("/v1/tools/ping", dependencies=[Depends(require_token)])
def ping() -> JSONResponse:
    """Proves that auth and the response envelope are in place. To be removed later."""
    return envelope.ok({"pong": True})


@app.post("/v1/calls/start", dependencies=[Depends(require_token)])
def calls_start(
    body: StartCallRequest, session: Session = Depends(get_db)
) -> JSONResponse:
    """Call log begins (docs/04 §Endpunkte). Returns the call_id for all
    subsequent tool calls of the platform."""
    result = start_call(session, body)
    return envelope.ok(result.model_dump(mode="json"))


@app.post("/v1/calls/end", dependencies=[Depends(require_token)])
def calls_end(body: EndCallRequest, session: Session = Depends(get_db)) -> JSONResponse:
    """Call log closes (docs/04 §Endpunkte)."""
    result = end_call(session, body)
    return envelope.ok(result.model_dump(mode="json"))


@app.exception_handler(AppError)
def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
    return envelope.from_error(exc)


@app.exception_handler(RequestValidationError)
def validation_error_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    first = exc.errors()[0] if exc.errors() else {}
    field = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
    return envelope.fail(
        "invalid_input", f"{field}: {first.get('msg', 'ungültige Eingabe')}"
    )


@app.exception_handler(HTTPException)
def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    return envelope.fail("invalid_input", str(exc.detail), status=exc.status_code)


@app.exception_handler(Exception)
def unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    logger.error("unbehandelter Fehler", exc_info=exc)
    return envelope.fail(
        "service_unavailable", "interner Fehler", say=envelope.SAY_ON_FAILURE
    )
