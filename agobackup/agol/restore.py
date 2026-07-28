"""Restore paths back into ArcGIS Online.

Three honest facts shape this module, and the UI should repeat all of them:

1. **Item IDs cannot be preserved.** ArcGIS Online always mints a new id on
   upload. Only ArcGIS Enterprise honours ``preserve_item_id``. Any restore
   that creates a new item therefore breaks every web map, dashboard and app
   that referenced the old one — unless the references are rewritten.
2. **In-place overwrite is the only true restore.** ``overwrite`` keeps the
   item id *and* the service URL, so dependents keep working. It requires a
   schema-compatible source and fails when views depend on the layer.
3. **Truncate + append** is the middle ground: same item, same URL, data
   replaced. ``truncate`` is refused while sync is enabled or replicas are
   outstanding, and upsert is refused when sync or change tracking is on.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .client import AgolClient
from .errors import AgolError

log = logging.getLogger(__name__)

UPLOAD_CHUNK_BYTES = 50 * 1024 * 1024


@dataclass(slots=True)
class RestoreResult:
    item_id: str
    mode: str
    created: bool
    warnings: list[str]


def upload_and_publish(
    client: AgolClient,
    archive: Path,
    *,
    title: str,
    item_type: str = "File Geodatabase",
    folder_id: str | None = None,
    publish: bool = True,
) -> RestoreResult:
    """Add a backup artifact as a new item and optionally publish it.

    Produces a **new item id**. Use :func:`overwrite_service` when the goal
    is to restore data into the existing item.
    """
    username = client.username
    path = f"/content/users/{username}"
    if folder_id:
        path = f"{path}/{folder_id}"

    upload_response = _add_item(client, path, archive, title=title, item_type=item_type)
    new_item_id = upload_response.get("id")
    if not new_item_id:
        raise AgolError(f"Upload did not return an item id: {upload_response}")

    warnings = [
        "A new item id was created. Web maps, apps and dashboards that "
        "referenced the original item still point at the old id and will "
        "need their references rewritten."
    ]

    if not publish:
        return RestoreResult(item_id=new_item_id, mode="upload", created=True, warnings=warnings)

    published = client.post(
        f"/content/users/{username}/publish",
        itemId=new_item_id,
        filetype="fileGeodatabase",
        publishParameters=json.dumps({"name": title, "hasStaticData": True}),
    )
    services = published.get("services") or []
    if not services:
        raise AgolError(f"Publish returned no services: {published}")
    service_item_id = services[0].get("serviceItemId", new_item_id)
    return RestoreResult(
        item_id=service_item_id, mode="publish", created=True, warnings=warnings
    )


def _add_item(
    client: AgolClient, path: str, archive: Path, *, title: str, item_type: str
) -> dict[str, Any]:
    """Multipart add. Large archives should move to the chunked uploads API."""
    with archive.open("rb") as handle:
        files = {"file": (archive.name, handle, "application/octet-stream")}
        data = {
            "title": title,
            "type": item_type,
            "tags": "agobackup,restore",
            "f": "json",
            "token": client.token,
        }
        response = client._client.post(  # noqa: SLF001 - intentional reuse of the session
            f"{client.rest_url}{path}/addItem",
            data=data,
            files=files,
            timeout=None,
        )
    response.raise_for_status()
    return client._check_payload(response.json())  # noqa: SLF001


def overwrite_service(client: AgolClient, item_id: str, archive: Path) -> RestoreResult:
    """Replace a hosted feature service's data in place.

    Preserves the item id and service URL, so dependent maps and apps keep
    working. This is the restore mode to prefer whenever it is available.
    """
    warnings: list[str] = []
    item = client.get(f"/content/items/{item_id}")
    if item.get("type") != "Feature Service":
        raise AgolError(f"Item {item_id} is a {item.get('type')}, not a hosted feature service.")

    service_url = item.get("url")
    if not service_url:
        raise AgolError(f"Item {item_id} has no service URL.")

    dependents = _dependent_views(client, item_id)
    if dependents:
        warnings.append(
            "This service has dependent view layers "
            f"({', '.join(dependents)}); overwrite may be refused by the portal."
        )

    upload = _add_item(
        client,
        f"/content/users/{client.username}",
        archive,
        title=f"agobackup_overwrite_{item_id}_{int(time.time())}",
        item_type="File Geodatabase",
    )
    source_item_id = upload.get("id")
    try:
        client.post(
            f"{service_url}/overwrite",
            itemId=source_item_id,
        )
    finally:
        if source_item_id:
            try:
                client.post(f"/content/users/{client.username}/items/{source_item_id}/delete")
            except Exception as exc:  # noqa: BLE001
                log.error("Could not clean up temporary upload %s: %s", source_item_id, exc)

    return RestoreResult(item_id=item_id, mode="overwrite", created=False, warnings=warnings)


def _dependent_views(client: AgolClient, item_id: str) -> list[str]:
    try:
        payload = client.get(
            f"/content/items/{item_id}/relatedItems",
            relationshipType="Service2Service",
            direction="forward",
        )
    except Exception:  # noqa: BLE001
        return []
    return [r.get("title", r.get("id", "?")) for r in payload.get("relatedItems") or []]


def update_item_data(client: AgolClient, item_id: str, document: Any) -> None:
    """Replace an item's JSON payload.

    The update endpoint lives under the *owner's* user path, not the caller's.
    An administrator updating somebody else's web map has to post to
    ``/content/users/<their name>/items/<id>/update`` — posting to their own
    path returns a baffling "item does not exist".
    """
    item = client.get(f"/content/items/{item_id}")
    owner = item.get("owner") or client.username
    client.post(
        f"/content/users/{owner}/items/{item_id}/update",
        text=json.dumps(document),
    )


def restore_item_definition(
    client: AgolClient, item_id: str, definition_dir: Path, *, dry_run: bool = True
) -> RestoreResult:
    """Push a saved web map / dashboard / app JSON back onto an existing item.

    This is the operation people currently perform by hand in ArcGIS
    Assistant. Defaults to a dry run because it overwrites live content.
    """
    data_path = definition_dir / "data.json"
    item_path = definition_dir / "item.json"
    if not data_path.exists():
        raise AgolError(f"No data.json in {definition_dir}; nothing to restore.")

    payload = json.loads(data_path.read_text(encoding="utf-8"))
    warnings: list[str] = []
    if item_path.exists():
        saved = json.loads(item_path.read_text(encoding="utf-8"))
        if saved.get("type") != client.get(f"/content/items/{item_id}").get("type"):
            warnings.append("Saved item type differs from the target item type.")

    if dry_run:
        warnings.insert(0, "Dry run: nothing was written.")
        return RestoreResult(item_id=item_id, mode="definition", created=False, warnings=warnings)

    update_item_data(client, item_id, payload)
    return RestoreResult(item_id=item_id, mode="definition", created=False, warnings=warnings)


def rewrite_references(document: Any, mapping: dict[str, str]) -> Any:
    """Recursively swap old item ids / service URLs for new ones.

    This is the "rewiring" that commercial tools charge for, and the thing
    that makes a restore-to-a-new-item actually usable. Applied to a saved
    web map or app JSON before pushing it back.
    """
    if isinstance(document, dict):
        return {key: rewrite_references(value, mapping) for key, value in document.items()}
    if isinstance(document, list):
        return [rewrite_references(value, mapping) for value in document]
    if isinstance(document, str):
        result = document
        for old, new in mapping.items():
            if old and old in result:
                result = result.replace(old, new)
        return result
    return document
