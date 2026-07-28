"""Storage backend interface.

A backend is a flat key/value blob store. Keys look like paths
(``plan-3/2026-07-27T090000Z/items/abc123/data.gdb.zip``) but backends are
free to treat them opaquely, which is what lets local disk and S3 share one
interface.
"""

from __future__ import annotations

import abc
import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True)
class StoredObject:
    key: str
    size: int
    sha256: str | None = None


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


class StorageBackend(abc.ABC):
    """Where snapshots live."""

    name: str = "storage"

    @abc.abstractmethod
    def put_file(self, key: str, source: Path) -> StoredObject:
        """Upload/copy a local file to ``key``."""

    @abc.abstractmethod
    def put_bytes(self, key: str, payload: bytes) -> StoredObject:
        """Write small in-memory content (manifests, JSON)."""

    @abc.abstractmethod
    def get_file(self, key: str, destination: Path) -> Path:
        """Fetch ``key`` to a local path."""

    @abc.abstractmethod
    def open_stream(self, key: str) -> Iterator[bytes]:
        """Stream an object's bytes, for downloads and verification."""

    @abc.abstractmethod
    def delete_prefix(self, prefix: str) -> int:
        """Delete everything under ``prefix``. Returns objects removed."""

    @abc.abstractmethod
    def list_prefix(self, prefix: str) -> Iterator[StoredObject]:
        """List objects under ``prefix``."""

    @abc.abstractmethod
    def exists(self, key: str) -> bool:
        ...

    @abc.abstractmethod
    def check_writable(self) -> None:
        """Raise if the backend is misconfigured. Called from the UI."""

    def copy_within(self, source_key: str, destination_key: str) -> StoredObject:
        """Server-side copy if the backend supports it; naive fallback here."""
        raise NotImplementedError
