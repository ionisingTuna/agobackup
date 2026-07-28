"""What changed, and when.

Every backup already captures the full configuration of every web map,
dashboard and app, which are small, so there's no reason not to. This module
turns that pile of JSON into the thing people actually want from it: a
history of an item, and a readable answer to "what's different between
Tuesday's version and today's?"

ArcGIS Online has nothing like this. Neither, in any useful form, do the
commercial backup tools. It's the most valuable thing in here that isn't
disaster recovery.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select

from .db import session_scope
from .models import Snapshot, SnapshotItem
from .storage import build_backend

#: Keys whose value is noise in a diff. They change on every save without
#: meaning anything changed.
IGNORED_KEYS = {"modified", "lastModified", "timestamp", "_ssl"}

#: Fields used to line up items in a list so a diff can say "the Parcels
#: layer changed" instead of "element 3 changed".
IDENTITY_KEYS = ("id", "itemId", "layerId", "url", "title", "name", "label")

MAX_VALUE_LENGTH = 300


@dataclass(slots=True)
class HistoryEntry:
    snapshot_id: int
    plan_name: str
    captured_at: datetime
    status: str
    definition_sha256: str | None
    data_bytes: int
    feature_count: int | None
    #: True when the configuration differs from the previous (older) capture.
    definition_changed: bool = False
    #: True for the oldest entry, where there's nothing to compare against.
    first_seen: bool = False


@dataclass(slots=True)
class Change:
    path: str
    kind: str  # added | removed | changed
    before: str | None = None
    after: str | None = None


@dataclass(slots=True)
class Diff:
    changes: list[Change] = field(default_factory=list)
    note: str | None = None

    @property
    def added(self) -> list[Change]:
        return [c for c in self.changes if c.kind == "added"]

    @property
    def removed(self) -> list[Change]:
        return [c for c in self.changes if c.kind == "removed"]

    @property
    def changed(self) -> list[Change]:
        return [c for c in self.changes if c.kind == "changed"]

    @property
    def is_empty(self) -> bool:
        return not self.changes


def item_history(item_id: str, *, plan_id: int | None = None) -> list[HistoryEntry]:
    """Every capture of one item, newest first, flagged where it changed.

    Spans plans by default: the same item backed up by two plans still has
    one history. Pass ``plan_id`` to narrow it to a single plan.
    """
    with session_scope() as session:
        query = (
            select(SnapshotItem, Snapshot)
            .join(Snapshot, SnapshotItem.snapshot_id == Snapshot.id)
            .where(SnapshotItem.item_id == item_id)
        )
        if plan_id is not None:
            query = query.where(Snapshot.plan_id == plan_id)
        rows = session.execute(query.order_by(Snapshot.started_at.desc())).tuples().all()
        entries = [
            HistoryEntry(
                snapshot_id=snapshot.id,
                plan_name=snapshot.plan.name,
                captured_at=snapshot.started_at,
                status=item.status.value,
                definition_sha256=item.definition_sha256,
                data_bytes=item.data_bytes,
                feature_count=item.feature_count,
            )
            for item, snapshot in rows
        ]

    # Walk oldest-to-newest so "changed" means "differs from the one before".
    for newer, older in zip(entries, entries[1:], strict=False):
        newer.definition_changed = newer.definition_sha256 != older.definition_sha256
    if entries:
        entries[-1].first_seen = True
    return entries


def item_titles(item_id: str) -> str:
    with session_scope() as session:
        row = session.execute(
            select(SnapshotItem)
            .where(SnapshotItem.item_id == item_id)
            .order_by(SnapshotItem.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        return row.title if row else item_id


def load_definition(snapshot_id: int, item_id: str) -> Any | None:
    """The saved configuration of an item in one backup."""
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is None:
            return None
        backend = build_backend(snapshot.plan.storage_target)
        key = f"{snapshot.key_prefix}/items/{item_id}/data.json"

    if not backend.exists(key):
        return None
    return json.loads(b"".join(backend.open_stream(key)))


def compare(snapshot_a: int, snapshot_b: int, item_id: str) -> Diff:
    """What changed between two captures of the same item.

    ``snapshot_a`` is the older one.
    """
    before = load_definition(snapshot_a, item_id)
    after = load_definition(snapshot_b, item_id)

    if before is None and after is None:
        return Diff(note="Neither backup holds a saved configuration for this item.")
    if before is None:
        return Diff(note="The older backup holds no saved configuration to compare against.")
    if after is None:
        return Diff(note="The newer backup holds no saved configuration to compare.")

    diff = Diff()
    _walk(before, after, "", diff)
    if not diff.changes:
        diff.note = "These two versions are identical."
    return diff


# ----------------------------------------------------------------------
# The diff itself
# ----------------------------------------------------------------------


def _label(value: Any, index: int) -> str:
    """Name a list element by something a human recognises."""
    if isinstance(value, dict):
        for key in ("title", "name", "label", "id", "itemId"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate
    return f"#{index + 1}"


def _identity(value: Any) -> Any:
    """A stable key for matching list elements across versions."""
    if not isinstance(value, dict):
        return None
    for key in IDENTITY_KEYS:
        candidate = value.get(key)
        if isinstance(candidate, str | int) and str(candidate).strip():
            return (key, str(candidate))
    return None


def _render(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    if len(text) > MAX_VALUE_LENGTH:
        return text[:MAX_VALUE_LENGTH] + "..."
    return text


def _join(prefix: str, part: str) -> str:
    return f"{prefix} → {part}" if prefix else part


def _walk(before: Any, after: Any, path: str, diff: Diff) -> None:
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            if key in IGNORED_KEYS:
                continue
            here = _join(path, key)
            if key not in after:
                diff.changes.append(Change(here, "removed", before=_render(before[key])))
            elif key not in before:
                diff.changes.append(Change(here, "added", after=_render(after[key])))
            else:
                _walk(before[key], after[key], here, diff)
        return

    if isinstance(before, list) and isinstance(after, list):
        _walk_lists(before, after, path, diff)
        return

    if before != after:
        diff.changes.append(
            Change(path or "(document)", "changed", before=_render(before), after=_render(after))
        )


def _walk_lists(before: list, after: list, path: str, diff: Diff) -> None:
    """Match list elements by identity where possible.

    Web maps are lists of layers. Comparing them positionally reports a
    reordered map as though every layer changed, which is worse than useless.
    """
    before_ids = {_identity(v): (i, v) for i, v in enumerate(before) if _identity(v)}
    after_ids = {_identity(v): (i, v) for i, v in enumerate(after) if _identity(v)}

    if before_ids and after_ids:
        for key in before_ids.keys() - after_ids.keys():
            index, value = before_ids[key]
            diff.changes.append(
                Change(_join(path, _label(value, index)), "removed", before=_render(value))
            )
        for key in after_ids.keys() - before_ids.keys():
            index, value = after_ids[key]
            diff.changes.append(
                Change(_join(path, _label(value, index)), "added", after=_render(value))
            )
        for key in before_ids.keys() & after_ids.keys():
            (old_index, old_value) = before_ids[key]
            (new_index, new_value) = after_ids[key]
            _walk(old_value, new_value, _join(path, _label(new_value, new_index)), diff)
            if old_index != new_index:
                diff.changes.append(
                    Change(
                        _join(path, _label(new_value, new_index)),
                        "changed",
                        before=f"position {old_index + 1}",
                        after=f"position {new_index + 1}",
                    )
                )
        # Anything without an identity falls back to positional comparison.
        _positional(
            [v for v in before if not _identity(v)],
            [v for v in after if not _identity(v)],
            path,
            diff,
        )
        return

    _positional(before, after, path, diff)


def _positional(before: list, after: list, path: str, diff: Diff) -> None:
    for index in range(max(len(before), len(after))):
        here = _join(path, f"#{index + 1}")
        if index >= len(after):
            diff.changes.append(Change(here, "removed", before=_render(before[index])))
        elif index >= len(before):
            diff.changes.append(Change(here, "added", after=_render(after[index])))
        else:
            _walk(before[index], after[index], here, diff)
