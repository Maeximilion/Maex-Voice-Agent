"""Token check as a FastAPI dependency. Applies to all /v1/tools/* endpoints."""

import hmac

from fastapi import Header

from api.config import settings
from api.core.errors import Unauthorized


def require_token(authorization: str = Header(default="")) -> None:
    if authorization != f"Bearer {settings.agent_api_token}":
        raise Unauthorized("unauthorized")


def require_kitchen_token(authorization: str = Header(default="")) -> None:
    """Token of the print bridge (/v1/kitchen/*).

    The token is valid for exactly one tenant (`KITCHEN_BRIDGE_TENANT_ID`). If
    the token or the tenant is missing, the entrance is closed: a token without a
    tenant would let any bridge fetch the tickets of any tenant (Codex PR #143).
    """
    token = settings.kitchen_bridge_token
    if (
        not token
        or not settings.kitchen_bridge_tenant_id
        or not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode())
    ):
        raise Unauthorized("unauthorized")
