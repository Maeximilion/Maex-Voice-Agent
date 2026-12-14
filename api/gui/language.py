"""The display language of the operations view (Maxi, 14.12.2026): German by
default, English as the second. The choice is a cookie holding the language
code and nothing else; an unknown code means German (`core/i18n.py`)."""

import re
from typing import Literal, TypedDict
from urllib.parse import urlparse

from fastapi import Request

from api.core import i18n
from api.gui.session import cookie_name, secure

# Where the admin PIN page and the language switch may lead back to: a path of
# the view, nothing else, and not the owner pages themselves (review of #587).
BACK = re.compile(r"/gui/((?!inhaber)(?!.*\.\.)[A-Za-z0-9/._-]*)")


def back_to(raw: str, fallback: str) -> str:
    """The path a form leads back to: a path of the view or `fallback`. The
    sanitiser form CodeQL knows (no backslash, no host, no scheme), then the
    view's own narrower rule."""
    clean = raw.replace("\\", "")
    # BACK first: it admits no bracket or colon, so urlparse never sees a
    # malformed address (it raises ValueError on `//[`).
    if (
        clean == raw
        and BACK.fullmatch(clean)
        and not urlparse(clean).netloc
        and not urlparse(clean).scheme
    ):
        return clean
    return fallback


async def use_language(request: Request) -> None:
    """Router dependency: set this request's language from the cookie. Async on
    purpose: a sync dependency runs in a worker thread, and the language it set
    would not reach the endpoint."""
    i18n.use(request.cookies.get(cookie_name(i18n.COOKIE)))


class CookieArgs(TypedDict):
    max_age: int
    path: str
    httponly: bool
    samesite: Literal["lax"]
    secure: bool


def cookie_args() -> CookieArgs:
    return {
        "max_age": i18n.MAX_AGE,
        "path": "/",
        "httponly": True,
        "samesite": "lax",
        "secure": secure(),
    }
