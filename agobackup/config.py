"""Application settings, loaded from environment variables (12-factor)."""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger(__name__)

#: Where a generated key is kept, inside the data folder so it lives with the
#: database it protects and survives a container rebuild.
SECRET_FILENAME = "secret.key"

#: Values that have shipped in .env.example or as a built-in default. They are
#: still used if configured, because an existing install may have encrypted
#: real credentials with one, but they are called out in the UI as insecure.
PLACEHOLDER_SECRETS = frozenset(
    {
        "dev-insecure-secret-key-change-me",
        "changeme-generate-with-openssl-rand-hex-32",
        "changeme",
    }
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGOBACKUP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    #: Encrypts stored credentials and signs session cookies. Left blank on
    #: purpose: if nobody sets one, a random key is generated on first start
    #: and kept in the data folder, so nothing has to be run by hand before
    #: the app is usable. Set it explicitly to manage the key yourself.
    secret_key: str = ""

    #: Set during startup when the key came from the data folder rather than
    #: from the environment. Not something to configure.
    secret_key_generated: bool = False

    #: Application state: SQLite database, scratch download space.
    data_dir: Path = Path("./data")

    #: Default local backup repository root.
    backup_dir: Path = Path("./backups")

    #: Overrides the default SQLite path if set (e.g. to use Postgres).
    database_url: str | None = None

    admin_username: str = "admin"
    admin_password: str = "changeme"

    log_level: str = "INFO"
    secure_cookies: bool = False

    #: Concurrent item exports per run. ArcGIS Online enforces an
    #: undocumented org-wide API quota, so this stays deliberately low.
    export_concurrency: int = Field(default=2, ge=1, le=8)

    #: Seconds to wait after ArcGIS Online reports a quota error.
    quota_backoff_seconds: int = 60

    #: Minimum seconds between requests to a single portal.
    request_min_interval: float = 0.05

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'agobackup.sqlite').as_posix()}"

    @property
    def scratch_dir(self) -> Path:
        return self.data_dir / "scratch"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)

    @property
    def secret_key_file(self) -> Path:
        return self.data_dir / SECRET_FILENAME

    @property
    def secret_is_default(self) -> bool:
        """True when the configured key is one of the shipped placeholders.

        Still honoured rather than replaced, because an install that has been
        running on it has real credentials encrypted with it. The dashboard
        says so instead.
        """
        return self.secret_key in PLACEHOLDER_SECRETS

    @property
    def default_timezone(self) -> str:
        """Pre-selected in the schedule picker.

        Read from the standard ``TZ`` variable, the same one that sets the
        container's clock, so a new plan defaults to the timezone the
        operator already configured rather than UTC.
        """
        import os

        return os.environ.get("TZ") or "UTC"


def load_or_create_secret(data_dir: Path) -> str:
    """Return the key kept in the data folder, creating one if there isn't one.

    Nobody should have to run a shell command before a backup tool will start.
    The old quick start asked for ``openssl rand -hex 32`` piped through
    ``sed``, which is Linux-only: macOS needs a different ``sed -i``, and
    Windows has neither. So the app does it.

    Created with ``O_EXCL`` so two processes starting together settle on one
    key rather than overwriting each other's.
    """
    path = data_dir / SECRET_FILENAME

    existing = _read_secret(path)
    if existing:
        return existing

    candidate = secrets.token_hex(32)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        # Somebody won the race. Theirs is as good as ours.
        return _read_secret(path) or candidate
    except OSError as exc:
        # Refusing to start beats starting with a key that vanishes on
        # restart, which would quietly orphan every stored credential.
        raise RuntimeError(
            f"agobackup could not write its encryption key to {path} ({exc}). "
            "That folder has to be writable and has to persist between "
            "restarts. Check the volume mount, or set AGOBACKUP_SECRET_KEY to "
            "supply a key yourself."
        ) from exc

    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(candidate + "\n")
    with contextlib.suppress(OSError):  # chmod is a no-op on some filesystems
        path.chmod(0o600)
    return candidate


def _read_secret(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, OSError):
        return ""


def build_settings() -> Settings:
    """Read the environment and settle on an encryption key.

    Split out from :func:`get_settings` so tests can exercise the real key
    resolution rather than a copy of it.
    """
    settings = Settings()
    if not settings.secret_key.strip():
        settings.secret_key = load_or_create_secret(settings.data_dir)
        settings.secret_key_generated = True
    return settings


@lru_cache
def get_settings() -> Settings:
    return build_settings()
