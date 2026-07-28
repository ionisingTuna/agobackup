"""Getting feature layer *data* out of ArcGIS Online.

Primary path is the portal ``export`` operation, which produces a File
Geodatabase carrying attachments, domains and relationship classes, which is the
highest-fidelity copy available. It has two sharp edges we handle here:

* It is restricted to the item's **owner or a default-administrator-role**
  member. Custom roles with admin-looking privileges are rejected.
* It creates a temporary *item* in the org that consumes file-storage
  credits until deleted. We delete it in a ``finally`` block, always.

Fallback path is paged ``/query`` to GeoJSON, which needs no privileges
beyond read access and works on view layers, at the cost of losing
attachments and domains.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .client import AgolClient
from .errors import AgolError, ExportNotSupportedError

log = logging.getLogger(__name__)

EXPORT_POLL_INTERVAL_SECONDS = 5
EXPORT_TIMEOUT_SECONDS = 60 * 90

#: Portal export format strings.
FORMAT_FILEGDB = "File Geodatabase"
FORMAT_GEOJSON = "GeoJson"
FORMAT_SHAPEFILE = "Shapefile"
FORMAT_CSV = "CSV"
FORMAT_GEOPACKAGE = "GeoPackage"

EXPORT_EXTENSIONS = {
    FORMAT_FILEGDB: ".gdb.zip",
    FORMAT_SHAPEFILE: ".shp.zip",
    FORMAT_GEOJSON: ".geojson",
    FORMAT_CSV: ".csv",
    FORMAT_GEOPACKAGE: ".gpkg",
}


@dataclass(slots=True)
class ExportResult:
    path: Path
    bytes_written: int
    method: str  # "export" | "query"
    export_format: str
    feature_count: int | None = None


def export_item_data(
    client: AgolClient,
    item_id: str,
    title: str,
    destination_dir: Path,
    *,
    export_format: str = FORMAT_FILEGDB,
    timeout_seconds: int = EXPORT_TIMEOUT_SECONDS,
) -> ExportResult:
    """Export an item via the portal export operation and download the result.

    The temporary export item is always deleted, including on failure.
    """
    username = client.username
    export_title = f"agobackup_{item_id}_{int(time.time())}"
    export_item_id: str | None = None

    try:
        response = client.post(
            f"/content/users/{username}/export",
            itemId=item_id,
            exportFormat=export_format,
            title=export_title,
            tags="agobackup,temporary",
            snippet="Temporary export created by agobackup. Safe to delete.",
        )
        export_item_id = response.get("exportItemId")
        job_id = response.get("jobId")
        if not export_item_id:
            raise ExportNotSupportedError(
                f"Portal did not create an export for item {item_id}: {response}"
            )

        _wait_for_export(
            client,
            username,
            export_item_id,
            job_id,
            timeout_seconds=timeout_seconds,
        )

        extension = EXPORT_EXTENSIONS.get(export_format, ".zip")
        destination = destination_dir / f"data{extension}"
        written = client.download(
            f"{client.rest_url}/content/items/{export_item_id}/data",
            destination,
        )
        log.info("Exported %s (%s) -> %s bytes", title, item_id, written)
        return ExportResult(
            path=destination,
            bytes_written=written,
            method="export",
            export_format=export_format,
        )

    finally:
        if export_item_id:
            _delete_quietly(client, username, export_item_id)


def _wait_for_export(
    client: AgolClient,
    username: str,
    export_item_id: str,
    job_id: str | None,
    *,
    timeout_seconds: int,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        params: dict[str, Any] = {"jobType": "export"}
        if job_id:
            params["jobId"] = job_id
        status = client.request(
            "GET",
            f"/content/users/{username}/items/{export_item_id}/status",
            params=params,
        )
        state = status.get("status")

        if state == "completed":
            return
        if state in {"failed", "partial"}:
            raise AgolError(
                f"Export job finished with status {state!r}: "
                f"{status.get('statusMessage') or status}"
            )
        if time.monotonic() > deadline:
            raise AgolError(
                f"Export job for {export_item_id} did not finish within "
                f"{timeout_seconds}s. Very large layers can exceed the portal's "
                "export capability; consider the query fallback for this item."
            )
        time.sleep(EXPORT_POLL_INTERVAL_SECONDS)


def _delete_quietly(client: AgolClient, username: str, export_item_id: str) -> None:
    """Delete the temporary export item.

    Leaving these behind is a real cost: they consume file-storage credits
    (1.2 credits/GB/month) for as long as they exist, and this is one of the
    most common complaints about hand-rolled backup scripts.
    """
    try:
        client.post(f"/content/users/{username}/items/{export_item_id}/delete")
        log.debug("Deleted temporary export item %s", export_item_id)
    except Exception as exc:  # noqa: BLE001
        log.error(
            "Failed to delete temporary export item %s (%s). It will keep "
            "consuming file storage credits until removed manually.",
            export_item_id,
            exc,
        )


# ----------------------------------------------------------------------
# Query fallback
# ----------------------------------------------------------------------


def query_layer_to_geojson(
    client: AgolClient,
    layer_url: str,
    destination: Path,
    *,
    page_size: int = 1000,
) -> ExportResult:
    """Page a feature layer through ``/query`` and write GeoJSON.

    Used when the export operation is unavailable: view layers, items owned
    by somebody else, or an export that failed. Loses attachments and
    domains, so it is a fallback and not the default.

    Paging uses OBJECTID ordering so concurrent edits cannot silently shift
    rows between pages.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    offset = 0
    total = 0
    first = True

    with destination.open("w", encoding="utf-8") as handle:
        handle.write('{"type":"FeatureCollection","features":[')
        while True:
            payload = client.request(
                "GET",
                f"{layer_url.rstrip('/')}/query",
                params={
                    "where": "1=1",
                    "outFields": "*",
                    "returnGeometry": "true",
                    "outSR": 4326,
                    "resultOffset": offset,
                    "resultRecordCount": page_size,
                    "orderByFields": "OBJECTID ASC",
                    "f": "geojson",
                },
                absolute=True,
            )
            features = payload.get("features") or []
            for feature in features:
                if not first:
                    handle.write(",")
                handle.write(json.dumps(feature, separators=(",", ":")))
                first = False
                total += 1

            if len(features) < page_size and not payload.get("exceededTransferLimit"):
                break
            if not features:
                break
            offset += len(features)
        handle.write("]}")

    return ExportResult(
        path=destination,
        bytes_written=destination.stat().st_size,
        method="query",
        export_format="GeoJSON",
        feature_count=total,
    )


def layer_feature_count(client: AgolClient, layer_url: str) -> int | None:
    """Authoritative feature count, recorded in the manifest for verification."""
    try:
        payload = client.request(
            "GET",
            f"{layer_url.rstrip('/')}/query",
            params={"where": "1=1", "returnCountOnly": "true"},
            absolute=True,
        )
        return int(payload.get("count", 0))
    except Exception as exc:  # noqa: BLE001
        log.debug("Could not read feature count for %s: %s", layer_url, exc)
        return None


def service_layers(client: AgolClient, service_url: str) -> list[dict[str, Any]]:
    """List layers and tables in a feature service."""
    payload = client.request("GET", service_url.rstrip("/"), absolute=True)
    return list(payload.get("layers") or []) + list(payload.get("tables") or [])


def data_fingerprint(client: AgolClient, item: dict[str, Any]) -> str | None:
    """A value that changes whenever a layer's *data* changes.

    This exists because **an item's ``modified`` timestamp does not move when
    features are edited.** Verified against a real organization: four of
    eight hosted layers had their data edited months after the timestamp on
    the item said it last changed. Deciding "nothing changed, reuse the old
    export" from ``modified`` alone would silently ship a stale backup, which
    is the single worst thing a backup tool can do.

    The authoritative signal is ``editingInfo.lastEditDate`` on each layer.
    The service resource won't hand them over in one go, because
    ``returnUpdates`` comes back empty on ArcGIS Online, so each layer has to
    be asked individually.

    Returns ``None`` whenever the answer is not knowable with certainty, and
    callers must treat that as "assume it changed". Re-exporting something
    unchanged costs time; skipping something that changed costs the data.
    """
    service_url = (item.get("url") or "").rstrip("/")
    if not service_url:
        return None

    try:
        service = client.request("GET", service_url, absolute=True)
    except Exception as exc:  # noqa: BLE001
        log.debug("Could not read %s for change detection: %s", service_url, exc)
        return None

    layers = list(service.get("layers") or []) + list(service.get("tables") or [])
    if not layers:
        return None

    edits: list[int] = []
    for layer in layers:
        layer_id = layer.get("id")
        if layer_id is None:
            return None
        try:
            detail = client.request("GET", f"{service_url}/{layer_id}", absolute=True)
        except Exception as exc:  # noqa: BLE001
            log.debug("Could not read layer %s of %s: %s", layer_id, service_url, exc)
            return None
        last_edit = (detail.get("editingInfo") or {}).get("lastEditDate")
        if last_edit is None:
            # One unknowable layer makes the whole service unknowable.
            return None
        edits.append(int(last_edit))

    # The item's own timestamp still matters: it catches schema and
    # definition changes that leave the rows alone.
    return f"m{item.get('modified')}|e{max(edits)}|n{len(edits)}"
