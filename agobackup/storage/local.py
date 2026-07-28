"""Local filesystem (or any mounted network share) backend."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

from .base import StorageBackend, StoredObject, sha256_file


class LocalStorage(StorageBackend):
    name = "local"

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        target = (self.root / key).resolve()
        root = self.root.resolve()
        if root not in target.parents and target != root:
            raise ValueError(f"Refusing to operate outside the repository root: {key}")
        return target

    def put_file(self, key: str, source: Path) -> StoredObject:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        return StoredObject(key=key, size=target.stat().st_size, sha256=sha256_file(target))

    def put_bytes(self, key: str, payload: bytes) -> StoredObject:
        import hashlib

        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return StoredObject(
            key=key, size=len(payload), sha256=hashlib.sha256(payload).hexdigest()
        )

    def get_file(self, key: str, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self._path(key), destination)
        return destination

    def open_stream(self, key: str) -> Iterator[bytes]:
        with self._path(key).open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                yield chunk

    def delete_prefix(self, prefix: str) -> int:
        target = self._path(prefix)
        if not target.exists():
            return 0
        if target.is_file():
            target.unlink()
            self._prune_empty_parents(target.parent)
            return 1
        count = sum(1 for path in target.rglob("*") if path.is_file())
        shutil.rmtree(target)
        self._prune_empty_parents(target.parent)
        return count

    def _prune_empty_parents(self, directory: Path) -> None:
        """Don't leave a trail of empty org/plan folders behind.

        Somebody browsing the repository should see the backups that exist,
        not the skeleton of ones that used to.
        """
        root = self.root.resolve()
        current = directory.resolve()
        while current != root and root in current.parents:
            try:
                next(current.iterdir())
                return  # not empty
            except StopIteration:
                pass
            except OSError:
                return
            try:
                current.rmdir()
            except OSError:
                return
            current = current.parent

    def list_prefix(self, prefix: str) -> Iterator[StoredObject]:
        target = self._path(prefix)
        if not target.exists():
            return
        if target.is_file():
            yield StoredObject(key=prefix, size=target.stat().st_size)
            return
        for path in sorted(target.rglob("*")):
            if path.is_file():
                yield StoredObject(
                    key=path.relative_to(self.root).as_posix(), size=path.stat().st_size
                )

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def check_writable(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        probe = self.root / ".agobackup-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()

    def copy_within(self, source_key: str, destination_key: str) -> StoredObject:
        source = self._path(source_key)
        target = self._path(destination_key)
        if source == target:
            raise ValueError(
                f"Refusing to copy {source_key} onto itself — two snapshots share a "
                "repository prefix, which should be impossible."
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Hard link when possible: an unchanged layer costs no extra disk.
            target.hardlink_to(source)
        except (OSError, AttributeError):
            shutil.copy2(source, target)
        return StoredObject(
            key=destination_key, size=target.stat().st_size, sha256=sha256_file(target)
        )
