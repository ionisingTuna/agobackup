"""Application entry point."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, scheduler
from .config import get_settings
from .crypto import hash_password
from .db import init_db, session_scope
from .models import StorageKind, StorageTarget, User
from .web.deps import STATIC_DIR, render
from .web.routes_ui import router as ui_router

log = logging.getLogger(__name__)


def bootstrap() -> None:
    """First-run setup: admin account and a default local storage target."""
    settings = get_settings()
    with session_scope() as session:
        if session.execute(select(User).limit(1)).scalar_one_or_none() is None:
            session.add(
                User(
                    username=settings.admin_username,
                    password_hash=hash_password(settings.admin_password),
                )
            )
            log.warning(
                "Created the initial admin account %r. Change the password if you "
                "are using the default.",
                settings.admin_username,
            )

        if session.execute(select(StorageTarget).limit(1)).scalar_one_or_none() is None:
            target = StorageTarget(name="Local backups", kind=StorageKind.LOCAL)
            target.config = {"path": str(settings.backup_dir)}
            session.add(target)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    settings.ensure_dirs()
    init_db()
    bootstrap()

    from .backup.runner import reap_interrupted_runs

    interrupted = reap_interrupted_runs()
    if interrupted:
        log.warning(
            "Marked %s backup run(s) as interrupted; they were still recorded as "
            "running when the app last stopped.",
            interrupted,
        )

    scheduler.start()
    if settings.secret_is_default:
        log.warning(
            "AGOBACKUP_SECRET_KEY is set to a placeholder value. Stored credentials "
            "are not meaningfully protected until you set your own, or remove the "
            "setting entirely and let agobackup generate one."
        )
    elif settings.secret_key_generated:
        log.info(
            "Credentials are encrypted with the key in %s. Keep that file: without "
            "it, saved ArcGIS passwords cannot be read back. It is created "
            "automatically, so back up the data folder along with your backups.",
            settings.secret_key_file,
        )
    try:
        yield
    finally:
        scheduler.shutdown()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="agobackup",
        version=__version__,
        description="Backup and restore for ArcGIS Online.",
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        https_only=settings.secure_cookies,
        same_site="lax",
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(ui_router)

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(request: Request, exc: StarletteHTTPException):
        # Unmatched routes raise Starlette's HTTPException, while our own
        # handlers raise FastAPI's subclass, so registering on the base catches
        # both.
        if exc.status_code == 401:
            return RedirectResponse("/login", status_code=303)
        if exc.status_code == 404 and "text/html" in request.headers.get("accept", ""):
            return render(request, "404.html", {"path": request.url.path}, status_code=404)
        return await http_exception_handler(request, exc)

    return app


app = create_app()
