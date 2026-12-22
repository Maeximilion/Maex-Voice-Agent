"""Shared request building blocks of the tool contracts (docs/04 §Gemeinsame Regeln)."""

import uuid

from pydantic import BaseModel


class ToolRequest(BaseModel):
    call_id: uuid.UUID
    tenant_id: uuid.UUID
