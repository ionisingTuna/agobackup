"""Storage backends and their construction from database records."""

from __future__ import annotations

import json
from typing import Any

from ..config import get_settings
from ..crypto import decrypt
from ..models import StorageKind, StorageTarget
from .base import StorageBackend, StoredObject, sha256_file
from .local import LocalStorage
from .s3 import S3Storage

__all__ = [
    "LocalStorage",
    "S3Storage",
    "StorageBackend",
    "StoredObject",
    "build_backend",
    "sha256_file",
]


def build_backend(target: StorageTarget) -> StorageBackend:
    """Instantiate the backend described by a :class:`StorageTarget` row."""
    settings = get_settings()
    config: dict[str, Any] = target.config
    secrets: dict[str, Any] = {}
    if target.secrets_encrypted:
        secrets = json.loads(decrypt(target.secrets_encrypted, settings.secret_key))

    if target.kind == StorageKind.LOCAL:
        return LocalStorage(config.get("path") or settings.backup_dir)

    if target.kind == StorageKind.S3:
        return S3Storage(
            bucket=config["bucket"],
            prefix=config.get("prefix", ""),
            endpoint_url=config.get("endpoint_url"),
            region_name=config.get("region_name"),
            addressing_style=config.get("addressing_style", "auto"),
            access_key_id=secrets.get("access_key_id"),
            secret_access_key=secrets.get("secret_access_key"),
        )

    raise ValueError(f"Unsupported storage kind: {target.kind}")
