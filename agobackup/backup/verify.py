"""Integrity verification.

A backup nobody has verified is a rumour. This module re-reads stored
objects and compares them against the digests recorded in the manifest at
capture time.

Full verification of an S3 repository means downloading everything, which
costs egress, so :func:`verify_snapshot` supports checking a rotating
*subset* — the same trick restic's ``--read-data-subset`` uses. Run it with
``fraction=1/12`` monthly and the whole repository is covered over a year.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select

from ..db import session_scope
from ..models import Snapshot, SnapshotItem
from ..storage import StorageBackend, build_backend
from .manifest import MANIFEST_FILENAME, Manifest

log = logging.getLogger(__name__)


@dataclass(slots=True)
class VerifyReport:
    snapshot_id: int
    checked: int = 0
    ok: int = 0
    missing: list[str] = field(default_factory=list)
    corrupt: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.missing and not self.corrupt

    def summary(self) -> str:
        if self.passed:
            return f"{self.ok}/{self.checked} objects verified"
        return (
            f"{self.ok}/{self.checked} verified, "
            f"{len(self.missing)} missing, {len(self.corrupt)} corrupt"
        )


def _digest_stream(backend: StorageBackend, key: str) -> str:
    digest = hashlib.sha256()
    for chunk in backend.open_stream(key):
        digest.update(chunk)
    return digest.hexdigest()


def verify_snapshot(snapshot_id: int, *, fraction: float = 1.0) -> VerifyReport:
    """Re-hash stored objects and compare against the manifest.

    ``fraction`` between 0 and 1 selects a deterministic subset, chosen by
    hashing the object key so repeated runs at the same fraction check the
    same objects — and different snapshots check different ones.
    """
    report = VerifyReport(snapshot_id=snapshot_id)

    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is None:
            raise ValueError(f"No snapshot {snapshot_id}")
        backend = build_backend(snapshot.plan.storage_target)
        prefix = snapshot.key_prefix
        items = (
            session.execute(select(SnapshotItem).where(SnapshotItem.snapshot_id == snapshot_id))
            .scalars()
            .all()
        )
        session.expunge_all()

    manifest_key = f"{prefix}/{MANIFEST_FILENAME}"
    if not backend.exists(manifest_key):
        report.missing.append(manifest_key)
        report.notes.append("Manifest is missing; this snapshot cannot be trusted.")
        _record(snapshot_id, report)
        return report

    manifest = Manifest.from_json(b"".join(backend.open_stream(manifest_key)))
    by_id = {entry.item_id: entry for entry in manifest.items}

    for item in items:
        if not item.data_key or not item.data_sha256:
            continue
        if not _selected(item.data_key, fraction):
            continue

        report.checked += 1
        if not backend.exists(item.data_key):
            report.missing.append(item.data_key)
            continue

        actual = _digest_stream(backend, item.data_key)
        if actual != item.data_sha256:
            report.corrupt.append(item.data_key)
            continue
        report.ok += 1

        entry = by_id.get(item.item_id)
        if entry and entry.data_sha256 and entry.data_sha256 != item.data_sha256:
            report.notes.append(
                f"Manifest and database disagree on the digest for {item.item_id}."
            )

    if report.checked == 0:
        report.notes.append("No feature data in this snapshot; only definitions were captured.")

    _record(snapshot_id, report)
    return report


def _selected(key: str, fraction: float) -> bool:
    if fraction >= 1.0:
        return True
    if fraction <= 0:
        return False
    bucket = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return bucket < fraction


def _record(snapshot_id: int, report: VerifyReport) -> None:
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is None:
            return
        snapshot.verified_at = datetime.now(UTC)
        snapshot.verify_ok = report.passed
