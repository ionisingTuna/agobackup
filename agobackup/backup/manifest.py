"""Snapshot manifests.

Every snapshot writes a ``manifest.json`` describing exactly what was
captured: item ids, types, byte sizes, SHA-256 digests, and — for feature
layers — the feature count reported by the service at capture time.

That last field is the one nobody bothers with, and it is the difference
between "we have a file" and "we have the data". A zip that opens but holds
zero features is a silent, total backup failure; comparing the recorded
count against the source count catches it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

MANIFEST_VERSION = 1
MANIFEST_FILENAME = "manifest.json"


@dataclass(slots=True)
class ManifestItem:
    item_id: str
    title: str
    item_type: str
    owner: str
    folder: str | None = None
    source_modified: int | None = None
    status: str = "ok"
    method: str | None = None
    #: Digest of the item's saved configuration, for change detection.
    definition_sha256: str | None = None
    #: Item timestamp + newest layer edit date; decides export reuse.
    data_fingerprint: str | None = None
    data_key: str | None = None
    data_sha256: str | None = None
    data_bytes: int = 0
    feature_count: int | None = None
    reused_from: str | None = None
    files: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass(slots=True)
class Manifest:
    plan_id: int
    plan_name: str
    snapshot_key: str
    portal_url: str
    org_id: str | None
    created_at: str
    agobackup_version: str
    version: int = MANIFEST_VERSION
    items: list[ManifestItem] = field(default_factory=list)
    totals: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def new(
        cls,
        *,
        plan_id: int,
        plan_name: str,
        snapshot_key: str,
        portal_url: str,
        org_id: str | None,
        version: str,
    ) -> Manifest:
        return cls(
            plan_id=plan_id,
            plan_name=plan_name,
            snapshot_key=snapshot_key,
            portal_url=portal_url,
            org_id=org_id,
            created_at=datetime.now(UTC).isoformat(),
            agobackup_version=version,
        )

    def add(self, item: ManifestItem) -> None:
        self.items.append(item)

    def finalize(self) -> None:
        self.totals = {
            "items": len(self.items),
            "ok": sum(1 for i in self.items if i.status == "ok"),
            "reused": sum(1 for i in self.items if i.status == "reused"),
            "skipped": sum(1 for i in self.items if i.status == "skipped"),
            "failed": sum(1 for i in self.items if i.status == "failed"),
            "bytes": sum(i.data_bytes for i in self.items),
            "features": sum(i.feature_count or 0 for i in self.items),
        }

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), indent=2, sort_keys=True).encode("utf-8")

    @classmethod
    def from_json(cls, payload: bytes | str) -> Manifest:
        data = json.loads(payload)
        items = [ManifestItem(**item) for item in data.pop("items", [])]
        manifest = cls(**data)
        manifest.items = items
        return manifest
