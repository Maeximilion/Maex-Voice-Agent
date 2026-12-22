"""Identifiers: UUIDs and deterministic idempotency keys (docs/11 §core)."""

import hashlib
import uuid


def new_id() -> uuid.UUID:
    return uuid.uuid4()


def idempotency_key(call_id: uuid.UUID | str, tool: str, *parts: object) -> str:
    """Same call, same tool, same input → same key.

    For callers that bring no key of their own (simulator, agent core).
    The voice platform may send its own.
    """
    raw = "\x1f".join([str(call_id), tool, *(str(p) for p in parts)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
