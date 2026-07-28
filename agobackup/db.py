"""Database engine and session management."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import get_settings
from .models import Base

log = logging.getLogger(__name__)
_settings = get_settings()

_connect_args = {}
if _settings.resolved_database_url.startswith("sqlite"):
    _connect_args = {"check_same_thread": False, "timeout": 30}

engine: Engine = create_engine(
    _settings.resolved_database_url,
    connect_args=_connect_args,
    pool_pre_ping=True,
    future=True,
)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_connection, _record):  # type: ignore[no-untyped-def]
    """WAL keeps the UI readable while a backup run writes log lines."""
    if not _settings.resolved_database_url.startswith("sqlite"):
        return
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


#: The first migration. Databases created before agobackup used Alembic are
#: stamped with this so later migrations can apply to them.
BASELINE_REVISION = "7b8fd0a07226"


def init_db() -> None:
    """Bring the database up to the current schema, whatever state it's in.

    Three cases, and an upgrade must never lose somebody's backup history:

    * **Brand new** — create the tables, stamp them at the latest revision.
    * **Managed by Alembic already** — run any outstanding migrations.
    * **Created by an older build** that used ``create_all`` and has no
      version table — stamp it at the baseline, then migrate forward.
    """
    from alembic import command
    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import inspect

    _settings.ensure_dirs()

    inspector = inspect(engine)
    has_tables = inspector.has_table("backup_plans")
    with engine.connect() as connection:
        has_version = MigrationContext.configure(connection).get_current_revision() is not None

    config = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    config.set_main_option("script_location", str(_migrations_dir()))
    config.set_main_option("sqlalchemy.url", _settings.resolved_database_url)

    if not has_tables:
        Base.metadata.create_all(bind=engine)
        command.stamp(config, "head")
        return

    if not has_version:
        log.info("Adopting an existing database created before migrations were used.")
        command.stamp(config, BASELINE_REVISION)

    command.upgrade(config, "head")


def _migrations_dir() -> Path:
    """Migrations sit next to the package in a source checkout and in the
    container image alike."""
    candidate = Path(__file__).resolve().parent.parent / "migrations"
    if candidate.exists():
        return candidate
    return Path.cwd() / "migrations"


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope for background work."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
