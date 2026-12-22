"""Writes every `/v1/tools/*` call with duration and result into `calls.tool_calls`
(docs/03 §calls, docs/04 §Gemeinsame Regeln: "Jeder Aufruf landet mit Dauer und
Ergebnis in calls.tool_calls").

Reads the call_id from the request body rather than from the logging context:
which middleware runs first depends on the registration order in main.py, whereas
the body is always there regardless. Best effort: a failure while writing (broken
call_id, DB briefly gone) must never delay or discard the response to the agent.
"""

import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from api.core.logging import get_logger, log
from api.db import get_db

TOOLS_PREFIX = "/v1/tools/"
# ping carries no call_id and is not a domain tool (docs/04 does not list it).
SKIP_NAMES = {"ping"}

logger = get_logger("api.tool_calls")


async def tool_call_log_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    path = request.url.path
    is_tool = (
        path.startswith(TOOLS_PREFIX) and path[len(TOOLS_PREFIX) :] not in SKIP_NAMES
    )
    # Read before call_next: Starlette caches the body on the request object while
    # doing so, so the endpoint can still parse it normally afterwards. After
    # call_next the stream is already consumed ("Stream consumed").
    ids = await _ids_from_body(request) if is_tool else None
    started = time.perf_counter()
    response = await call_next(request)
    if not is_tool or ids is None:
        return response
    call_id, tenant_id = ids

    # call_next returns a StreamingResponse that only reveals the content of the
    # actual response while body_iterator is consumed. Once read, it has to be
    # replaced by an equivalent response, otherwise the client gets an empty body.
    body = b"".join([chunk async for chunk in response.body_iterator])
    response = Response(
        content=body,
        status_code=response.status_code,
        headers=dict(response.headers),
        media_type=response.media_type,
    )

    entry = {
        "name": path[len(TOOLS_PREFIX) :],
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        **_outcome(body),
    }
    try:
        # _append blocks synchronously on the DB; in the event loop that would slow
        # down every other concurrent tool call, hence the thread pool.
        await run_in_threadpool(_append, request, call_id, tenant_id, entry)
    except Exception:  # noqa: BLE001 - the log must never topple the response
        log(logger, logging.WARNING, "tool_calls nicht geschrieben", call_id=call_id)
    return response


async def _ids_from_body(request: Request) -> tuple[str, str] | None:
    """call_id AND tenant_id from the body: without the tenant check in the WHERE,
    a call with a foreign call_id but its own tenant_id could write an entry into
    another tenant's call (Codex review PR #99, P1)."""
    try:
        payload = json.loads(await request.body())
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    call_id, tenant_id = payload.get("call_id"), payload.get("tenant_id")
    if isinstance(call_id, str) and isinstance(tenant_id, str):
        return call_id, tenant_id
    return None


def _outcome(body: bytes) -> dict:
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return {"ok": False}
    if parsed.get("ok") is True:
        return {"ok": True}
    error_code = (parsed.get("error") or {}).get("code")
    return {"ok": False, "error_code": error_code} if error_code else {"ok": False}


def _append(request: Request, call_id: str, tenant_id: str, entry: dict) -> None:
    """Session via the same get_db factory as the request, so tests with their own
    throwaway DB (dependency override) end up here too instead of in an unrelated
    database."""
    factory = request.app.dependency_overrides.get(get_db, get_db)
    gen = factory()
    session = next(gen)
    try:
        append_tool_call(session, call_id, tenant_id, entry)
    finally:
        with contextlib.suppress(StopIteration):
            next(gen)


def append_tool_call(
    session: Session, call_id: str, tenant_id: str, entry: dict
) -> None:
    """Atomic append via jsonb `||`: no read-before-write, hence no race between
    two tool calls of the same call. tenant_id is part of the WHERE, otherwise a
    request with a foreign call_id but its own tenant_id writes into another
    tenant's call (Codex review PR #99, P1).

    Callable on its own, not only from the HTTP middleware: `agent/dispatch.py`
    calls `domain` directly without the HTTP detour (docs/11 §agent) and needs the
    same entry in `calls.tool_calls` (docs/04 §Gemeinsame Regeln)."""
    session.execute(
        text(
            "UPDATE calls SET tool_calls = tool_calls || CAST(:entry AS jsonb) "
            "WHERE id = CAST(:call_id AS uuid) "
            "AND tenant_id = CAST(:tenant_id AS uuid)"
        ),
        {
            "entry": json.dumps(entry),
            "call_id": str(call_id),
            "tenant_id": str(tenant_id),
        },
    )
    session.commit()
