"""Lists of real things in the organization, for the plan form's pickers.

Typing a folder name or a username from memory is how backups end up
silently covering nothing. Everything selectable here is fetched from the
portal so it can only be a value that actually exists.

Results are cached briefly: the plan form re-fetches on every change of the
selection dropdown, and the ArcGIS Online API quota is org-wide.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from .client import AgolClient

log = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 300
#: Cap on items pulled for the "specific items" and tag pickers.
ITEM_SAMPLE_LIMIT = 500


@dataclass(frozen=True, slots=True)
class Choice:
    value: str
    label: str
    hint: str = ""


_cache: dict[tuple[int, str], tuple[float, list[Choice]]] = {}
_cache_lock = threading.Lock()


def _cached(org_key: int, mode: str, loader) -> list[Choice]:
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get((org_key, mode))
        if entry and now - entry[0] < CACHE_TTL_SECONDS:
            return entry[1]
    choices = loader()
    with _cache_lock:
        _cache[(org_key, mode)] = (now, choices)
    return choices


def invalidate(org_key: int | None = None) -> None:
    with _cache_lock:
        if org_key is None:
            _cache.clear()
        else:
            for key in [k for k in _cache if k[0] == org_key]:
                del _cache[key]


def choices_for(client: AgolClient, mode: str, org_key: int, org_id: str | None) -> list[Choice]:
    """Selectable values for a selection mode, or an empty list if it takes none."""
    mode = (mode or "").lower()
    if mode == "folder":
        return _cached(org_key, mode, lambda: folders(client))
    if mode == "owner":
        return _cached(org_key, mode, lambda: owners(client, org_id))
    if mode == "group":
        return _cached(org_key, mode, lambda: groups(client, org_id))
    if mode == "tag":
        return _cached(org_key, mode, lambda: tags(client, org_id))
    if mode == "items":
        return _cached(org_key, mode, lambda: items(client, org_id))
    return []


def folders(client: AgolClient) -> list[Choice]:
    """Folders belonging to the connected account.

    ArcGIS Online exposes no cross-organization folder listing, so this is
    genuinely limited to the account agobackup signs in with.
    """
    found = [Choice(value="/", label="Root folder (no folder)")]
    for folder in client.user_folders(client.username):
        title = folder.get("title") or folder.get("id", "")
        if title:
            found.append(Choice(value=title, label=title))
    return found


def owners(client: AgolClient, org_id: str | None) -> list[Choice]:
    """Members of the organization. Requires an administrator account."""
    found: list[Choice] = []
    start = 1
    while start > 0:
        try:
            payload = client.get("/portals/self/users", num=100, start=start)
        except Exception as exc:  # noqa: BLE001
            log.info("Could not list organization members (%s); falling back to item owners", exc)
            return _owners_from_items(client, org_id)
        for user in payload.get("users", []):
            username = user.get("username")
            if not username:
                continue
            # No role hint: ArcGIS reports custom roles as opaque ids
            # ("2EnxaWTQx0Ix8gTc"), which tells nobody anything.
            full_name = user.get("fullName") or username
            found.append(
                Choice(
                    value=username,
                    label=full_name if full_name == username else f"{full_name} ({username})",
                )
            )
        start = int(payload.get("nextStart", -1))
    return sorted(found, key=lambda choice: choice.label.lower())


def _owners_from_items(client: AgolClient, org_id: str | None) -> list[Choice]:
    """Distinct owners seen in org content. Works without admin rights."""
    seen: set[str] = set()
    for result in client.search(_org_scope(client, org_id), max_items=ITEM_SAMPLE_LIMIT):
        owner = result.get("owner")
        if owner:
            seen.add(owner)
    return [Choice(value=owner, label=owner) for owner in sorted(seen)]


def groups(client: AgolClient, org_id: str | None) -> list[Choice]:
    found: list[Choice] = []
    query = f"orgid:{org_id}" if org_id else f"owner:{client.username}"
    start = 1
    while start > 0:
        payload = client.get(
            "/community/groups", q=query, num=100, start=start, sortField="title", sortOrder="asc"
        )
        for group in payload.get("results", []):
            title = group.get("title")
            if title:
                found.append(
                    Choice(value=group["id"], label=title, hint=group.get("owner", ""))
                )
        start = int(payload.get("nextStart", -1))
    return found


def tags(client: AgolClient, org_id: str | None) -> list[Choice]:
    """Tags actually in use.

    ArcGIS Online has no "list all tags" endpoint, so this samples recent
    content. It is a convenience list, not an exhaustive one, because the field
    stays typeable.
    """
    counts: dict[str, int] = {}
    for result in client.search(_org_scope(client, org_id), max_items=ITEM_SAMPLE_LIMIT):
        for tag in result.get("tags") or []:
            cleaned = tag.strip()
            if cleaned:
                counts[cleaned] = counts.get(cleaned, 0) + 1
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0].lower()))
    return [
        Choice(value=tag, label=tag, hint=f"{count} item{'s' if count != 1 else ''}")
        for tag, count in ordered
    ]


def items(client: AgolClient, org_id: str | None) -> list[Choice]:
    """Individual items, for the "specific items" picker."""
    found: list[Choice] = []
    for result in client.search(
        _org_scope(client, org_id), max_items=ITEM_SAMPLE_LIMIT, sort_field="title"
    ):
        found.append(
            Choice(
                value=result["id"],
                label=result.get("title") or result["id"],
                hint=f"{result.get('type', '')} · {result.get('owner', '')}",
            )
        )
    return sorted(found, key=lambda choice: choice.label.lower())


def _org_scope(client: AgolClient, org_id: str | None) -> str:
    return f"orgid:{org_id}" if org_id else f'owner:"{client.username}"'
