"""Application settings, loaded from environment variables (12-factor)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGOBACKUP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    #: Encrypts stored credentials and signs session cookies.
    secret_key: str = "dev-insecure-secret-key-change-me"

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
    def secret_is_default(self) -> bool:
        return self.secret_key == "dev-insecure-secret-key-change-me"

    @property
    def default_timezone(self) -> str:
        """Pre-selected in the schedule picker.

        Read from the standard ``TZ`` variable — the same one that sets the
        container's clock — so a new plan defaults to the timezone the
        operator already configured rather than UTC.
        """
        import os

        return os.environ.get("TZ") or "UTC"


@lru_cache
def get_settings() -> Settings:
    return Settings()
