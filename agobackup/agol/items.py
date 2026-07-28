"""Capturing the item *definition* — the part nobody else backs up well.

Web maps, dashboards, Experience Builder apps and forms are all just JSON
documents in the portal. They are tiny, so we snapshot them in full on every
run and keep the entire history. Being able to diff a web map against last
Tuesday's copy is, on its own, worth more to most teams than the feature
data — and it is exactly what the community has been asking Esri for.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .client import AgolClient

log = logging.getLogger(__name__)


@dataclass(slots=True)
class ItemCapture:
    files: dict[str, Path] = field(default_factory=dict)
    bytes_written: int = 0
    warnings: list[str] = field(default_factory=list)
    #: Digest of ``data.json`` — the item's configuration. Deliberately not
    #: of ``item.json``, whose `modified` timestamp changes whenever anything
    #: about the item changes, including its data.
    definition_sha256: str | None = None


def _write_json(path: Path, payload: Any) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    path.write_text(text, encoding="utf-8")
    return len(text.encode("utf-8"))


def capture_item(client: AgolClient, item_id: str, destination_dir: Path) -> ItemCapture:
    """Write everything defining an item, short of its feature data."""
    capture = ItemCapture()
    destination_dir.mkdir(parents=True, exist_ok=True)

    description = client.get(f"/content/items/{item_id}")
    path = destination_dir / "item.json"
    capture.bytes_written += _write_json(path, description)
    capture.files["item.json"] = path

    # /data is the web map / dashboard / form JSON, or the file payload for
    # file items. Not every item type has one.
    try:
        data = client.get(f"/content/items/{item_id}/data")
        if data:
            path = destination_dir / "data.json"
            capture.bytes_written += _write_json(path, data)
            capture.files["data.json"] = path
            capture.definition_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    except Exception as exc:  # noqa: BLE001
        capture.warnings.append(f"item data unavailable: {exc}")

    # Sharing state. Restored items revert to private, so recording who this
    # was shared with is what makes a restore actually complete.
    try:
        groups = client.get(f"/content/items/{item_id}/groups")
        path = destination_dir / "sharing.json"
        capture.bytes_written += _write_json(
            path,
            {
                "access": description.get("access"),
                "groups": groups,
                "owner": description.get("owner"),
                "ownerFolder": description.get("ownerFolder"),
            },
        )
        capture.files["sharing.json"] = path
    except Exception as exc:  # noqa: BLE001
        capture.warnings.append(f"sharing unavailable: {exc}")

    try:
        related = _related_items(client, item_id)
        if related:
            path = destination_dir / "related.json"
            capture.bytes_written += _write_json(path, related)
            capture.files["related.json"] = path
    except Exception as exc:  # noqa: BLE001
        capture.warnings.append(f"related items unavailable: {exc}")

    try:
        written = _capture_resources(client, item_id, destination_dir / "resources")
        capture.bytes_written += written
    except Exception as exc:  # noqa: BLE001
        capture.warnings.append(f"resources unavailable: {exc}")

    thumbnail = description.get("thumbnail")
    if thumbnail:
        try:
            path = destination_dir / "thumbnail" / Path(thumbnail).name
            written = client.download(
                f"{client.rest_url}/content/items/{item_id}/info/{thumbnail}", path
            )
            capture.bytes_written += written
            capture.files["thumbnail"] = path
        except Exception as exc:  # noqa: BLE001
            capture.warnings.append(f"thumbnail unavailable: {exc}")

    return capture


def _related_items(client: AgolClient, item_id: str) -> dict[str, Any]:
    """Relationships that a restore has to re-establish (Survey2Service, etc.)."""
    found: dict[str, Any] = {}
    for relationship in ("Service2Data", "Survey2Service", "Map2Service", "Service2Service"):
        for direction in ("forward", "reverse"):
            try:
                payload = client.get(
                    f"/content/items/{item_id}/relatedItems",
                    relationshipType=relationship,
                    direction=direction,
                )
            except Exception:  # noqa: BLE001
                continue
            related = payload.get("relatedItems") or []
            if related:
                found[f"{relationship}:{direction}"] = [
                    {"id": r.get("id"), "title": r.get("title"), "type": r.get("type")}
                    for r in related
                ]
    return found


def _capture_resources(client: AgolClient, item_id: str, destination_dir: Path) -> int:
    """Item resources hold app config, custom styles, Survey123 payloads."""
    written = 0
    start = 1
    manifest: list[dict[str, Any]] = []

    while True:
        payload = client.get(f"/content/items/{item_id}/resources", num=100, start=start)
        resources = payload.get("resources") or []
        for resource in resources:
            name = resource.get("resource")
            if not name:
                continue
            target = destination_dir / name
            try:
                written += client.download(
                    f"{client.rest_url}/content/items/{item_id}/resources/{name}", target
                )
                manifest.append(resource)
            except Exception as exc:  # noqa: BLE001
                log.debug("Resource %s of %s could not be downloaded: %s", name, item_id, exc)

        next_start = int(payload.get("nextStart", -1))
        if next_start <= 0:
            break
        start = next_start

    if manifest:
        written += _write_json(destination_dir / "_resources.json", manifest)
    return written
