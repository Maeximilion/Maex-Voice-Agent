"""Operations view: router, event stream, templates, static files."""

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

__all__ = ["mount_gui"]


def mount_gui(app: FastAPI) -> None:
    """Pages under /gui, static files under /gui/static (docs/13 §Caddy).

    The import is deliberately inside the function: otherwise the package gets a
    name `router` that shadows the module `api.gui.router`.
    """
    from api.gui.router import STATIC, router

    app.include_router(router)
    app.mount("/gui/static", StaticFiles(directory=str(STATIC)), name="gui-static")
