"""Deciding *which* items a plan should back up.

ArcGIS Online has no API filter for "everything in this folder", which is
why so many community backup scripts resort to tagging items. We paper over
that here: folder selection walks the owner's content listing, everything
else uses the search endpoint.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from .client import AgolClient

log = logging.getLogger(__name__)

#: Item types whose *data* we attempt to export. Everything else is captured
#: as item definition + resources, which is all that exists to capture.
DATA_ITEM_TYPES = {"Feature Service", "Feature Collection", "Table"}

#: Types that are references to something we do not host and cannot export.
NON_EXPORTABLE_TYPES = {"Map Service", "Image Service", "Scene Service", "Vector Tile Service"}


@dataclass(slots=True)
class InventoryItem:
    item_id: str
    title: str
    item_type: str
    owner: str
    modified: int | None = None
    folder: str | None = None
    url: str | None = None
    type_keywords: list[str] = field(default_factory=list)
    size: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_view(self) -> bool:
        """Hosted views cannot be exported; their data lives in the parent."""
        return "View Service" in self.type_keywords

    @property
    def is_hosted(self) -> bool:
        """True for services the portal itself hosts.

        The distinction matters enormously on ArcGIS Enterprise. A hosted
        layer is served by the hosting server and is ours to export. A
        *registered* service runs on somebody's ArcGIS Server, and touching
        its REST endpoint wakes an ArcSOC process, and doing that across a
        thousand services and the site falls over.
        """
        return "Hosted Service" in self.type_keywords

    @property
    def has_data(self) -> bool:
        return self.item_type in DATA_ITEM_TYPES and not self.is_view

    @property
    def is_registered_service(self) -> bool:
        """A service item pointing at a server we don't host."""
        return bool(self.url) and not self.is_hosted and self.item_type.endswith("Service")

    @classmethod
    def from_search(cls, result: dict[str, Any], folder: str | None = None) -> InventoryItem:
        return cls(
            item_id=result["id"],
            title=result.get("title", ""),
            item_type=result.get("type", ""),
            owner=result.get("owner", ""),
            modified=result.get("modified"),
            folder=folder,
            url=result.get("url"),
            type_keywords=list(result.get("typeKeywords") or []),
            size=result.get("size"),
            raw=result,
        )


def _quote(value: str) -> str:
    return '"' + value.replace('"', '\\"') + '"'


def collect(
    client: AgolClient,
    mode: str,
    value: str | None,
    *,
    org_id: str | None = None,
) -> list[InventoryItem]:
    """Resolve a plan's selection into a concrete list of items."""
    mode = mode.lower()

    if mode == "items":
        return list(_by_ids(client, _split(value)))
    if mode == "folder":
        return list(_by_folder(client, value or ""))
    if mode == "group":
        return list(_search(client, f"group:{value}"))
    if mode == "owner":
        return list(_search(client, f"owner:{_quote(value or client.username)}"))
    if mode == "tag":
        return list(_search(client, f"tags:{_quote(value or '')}"))
    if mode == "all":
        scope = f"orgid:{org_id}" if org_id else f"owner:{_quote(client.username)}"
        return list(_search(client, scope))

    raise ValueError(f"Unknown selection mode: {mode}")


def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.replace("\n", ",").split(",") if part.strip()]


def _search(client: AgolClient, query: str) -> Iterator[InventoryItem]:
    seen: set[str] = set()
    for result in client.search(query):
        if result["id"] in seen:
            continue
        seen.add(result["id"])
        yield InventoryItem.from_search(result)


def _by_ids(client: AgolClient, item_ids: Iterable[str]) -> Iterator[InventoryItem]:
    for item_id in item_ids:
        try:
            yield InventoryItem.from_search(client.get(f"/content/items/{item_id}"))
        except Exception as exc:  # noqa: BLE001 - one bad id shouldn't kill the run
            log.warning("Could not read item %s: %s", item_id, exc)


def _by_folder(client: AgolClient, folder_name: str) -> Iterator[InventoryItem]:
    """Walk a named folder belonging to the signed-in user.

    ArcGIS exposes no search filter for folders, so this is the only route.
    """
    username = client.username
    if folder_name in ("", "/", "root"):
        payload = client.user_content(username)
        for result in payload.get("items", []):
            yield InventoryItem.from_search(result, folder=None)
        return

    for folder in client.user_folders(username):
        if folder.get("title") == folder_name or folder.get("id") == folder_name:
            payload = client.user_content(username, folder["id"])
            for result in payload.get("items", []):
                yield InventoryItem.from_search(result, folder=folder.get("title"))
            return

    raise ValueError(
        f"Folder {folder_name!r} not found for user {username!r}. "
        "Folder selection only covers folders owned by the connected account."
    )
