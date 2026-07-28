"""Putting things back.

This is the destructive half of the tool, so it is built to be boring:
every restore is recorded, dry runs are the default, and the consequences of
each mode are stated before anything happens rather than discovered after.

The one fact that shapes all of it: **ArcGIS Online will not let you keep an
item's ID.** Anything that creates a new item silently orphans every web map,
dashboard and app that referenced the old one. So the modes are ranked by how
much they break, and the least destructive one that can work is the default.
"""

from __future__ import annotations

import json
import logging
import shutil
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from .. import events
from ..agol.client import AgolClient
from ..agol.errors import AgolError
from ..agol.restore import (
    overwrite_service,
    restore_item_definition,
    upload_and_publish,
)
from ..config import get_settings
from ..crypto import decrypt
from ..db import session_scope
from ..models import (
    EventKind,
    Organization,
    RestoreJob,
    RestoreMode,
    RunStatus,
    Snapshot,
    SnapshotItem,
)
from ..storage import build_backend

log = logging.getLogger(__name__)

#: Short names for the activity log, where there is no room to explain.
RESTORE_MODE_LABELS = {
    RestoreMode.OVERWRITE: "into the existing layer",
    RestoreMode.DEFINITION: "over the existing item's configuration",
    RestoreMode.NEW_ITEM: "as a new item",
    RestoreMode.REWIRE: "repointing references",
}

#: Item types whose saved JSON can be pushed back over the live version.
DEFINITION_TYPES = {
    "Web Map",
    "Web Scene",
    "Dashboard",
    "Web Mapping Application",
    "Web Experience",
    "StoryMap",
    "Form",
    "Feature Collection",
}


@dataclass(slots=True)
class ModeOption:
    """One restore mode, as offered to somebody about to press a button."""

    mode: RestoreMode
    label: str
    detail: str
    available: bool = True
    unavailable_reason: str = ""
    warnings: list[str] = field(default_factory=list)
    recommended: bool = False


@dataclass(slots=True)
class Preflight:
    """What we know before anybody commits to anything."""

    item: SnapshotItem
    snapshot: Snapshot
    live_exists: bool = False
    live_type: str | None = None
    live_modified: int | None = None
    live_title: str | None = None
    modes: list[ModeOption] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def changed_since_backup(self) -> bool:
        if self.live_modified is None or self.item.source_modified is None:
            return False
        return self.live_modified > self.item.source_modified


def _client_for(organization: Organization) -> AgolClient:
    settings = get_settings()
    return AgolClient(
        organization.portal_url,
        organization.username,
        decrypt(organization.password_encrypted, settings.secret_key),
        min_interval=organization.effective_interval_ms / 1000.0,
    )


def preflight(snapshot_id: int, item_id: str) -> Preflight:
    """Work out what can be restored, and what each option would cost.

    Deliberately reads the *live* item too: restoring over something that
    changed after the backup is a legitimate thing to want, but nobody should
    do it without being told.
    """
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is None:
            raise ValueError(f"No backup with id {snapshot_id}")
        item = session.execute(
            select(SnapshotItem).where(
                SnapshotItem.snapshot_id == snapshot_id, SnapshotItem.item_id == item_id
            )
        ).scalar_one_or_none()
        if item is None:
            raise ValueError(f"{item_id} isn't in that backup")
        organization = snapshot.plan.organization
        session.expunge_all()

    result = Preflight(item=item, snapshot=snapshot)

    try:
        with _client_for(organization) as client:
            live = client.get(f"/content/items/{item_id}")
            result.live_exists = True
            result.live_type = live.get("type")
            result.live_modified = live.get("modified")
            result.live_title = live.get("title")
    except AgolError as exc:
        result.notes.append(
            f"The original item is no longer in ArcGIS Online ({exc}). "
            "It can only be restored as a new item."
        )
    except Exception as exc:  # noqa: BLE001
        result.error = f"Couldn't check the current state of this item: {exc}"

    result.modes = _modes_for(result)
    return result


def _modes_for(pre: Preflight) -> list[ModeOption]:
    item = pre.item
    has_data = bool(item.data_key)
    is_feature_service = item.item_type == "Feature Service"
    has_definition = item.item_type in DEFINITION_TYPES

    overwrite_warnings: list[str] = []
    if pre.changed_since_backup:
        overwrite_warnings.append(
            "The live item has been edited since this backup was taken. Restoring "
            "replaces those edits."
        )
    overwrite_warnings.append(
        "Everything currently in the layer is replaced by the backup's contents."
    )

    modes = [
        ModeOption(
            mode=RestoreMode.OVERWRITE,
            label="Put the data back into this layer",
            detail=(
                "Replaces the layer's contents in place. The item keeps its ID and "
                "its service URL, so every web map, app and dashboard using it keeps "
                "working. This is the only restore that doesn't break anything."
            ),
            available=has_data and is_feature_service and pre.live_exists,
            unavailable_reason=(
                "This backup has no feature data for that item."
                if not has_data
                else "The original layer no longer exists in ArcGIS Online."
                if not pre.live_exists
                else "Only hosted feature layers can be replaced in place."
            ),
            warnings=overwrite_warnings,
            recommended=has_data and is_feature_service and pre.live_exists,
        ),
        ModeOption(
            mode=RestoreMode.DEFINITION,
            label="Put the saved version of this map or app back",
            detail=(
                "Replaces the item's configuration, meaning its layers, symbology, "
                "popups and layout, with the copy in this backup. The item keeps "
                "its ID. "
                "This is the thing people currently do by hand in ArcGIS Assistant."
            ),
            available=has_definition and pre.live_exists,
            unavailable_reason=(
                "The original item no longer exists in ArcGIS Online."
                if not pre.live_exists
                else "This item type doesn't have a saved configuration to restore."
            ),
            warnings=(
                ["The live configuration has changed since this backup was taken."]
                if pre.changed_since_backup
                else []
            ),
            recommended=has_definition and pre.live_exists and not is_feature_service,
        ),
        ModeOption(
            mode=RestoreMode.NEW_ITEM,
            label="Publish the backup as a new, separate item",
            detail=(
                "Creates a brand-new layer from the backup and leaves the original "
                "alone. Useful for comparing, or when the original is gone."
            ),
            available=has_data,
            unavailable_reason="This backup has no feature data for that item.",
            warnings=[
                "ArcGIS Online always gives a new item a new ID and cannot be told "
                "to reuse the old one. Maps and apps that referenced the original "
                "will still point at the original, not at this copy.",
            ],
            recommended=has_data and not pre.live_exists,
        ),
    ]
    return modes


def available_mode(pre: Preflight, mode: RestoreMode) -> ModeOption | None:
    for option in pre.modes:
        if option.mode == mode:
            return option
    return None


# ----------------------------------------------------------------------
# Running a restore
# ----------------------------------------------------------------------


def create_job(
    snapshot_id: int,
    item_id: str,
    mode: RestoreMode,
    *,
    dry_run: bool,
    target_item_id: str | None = None,
) -> int:
    with session_scope() as session:
        item = session.execute(
            select(SnapshotItem).where(
                SnapshotItem.snapshot_id == snapshot_id, SnapshotItem.item_id == item_id
            )
        ).scalar_one_or_none()
        job = RestoreJob(
            snapshot_id=snapshot_id,
            item_id=item_id,
            title=item.title if item else item_id,
            mode=mode,
            dry_run=dry_run,
            status=RunStatus.RUNNING,
            target_item_id=target_item_id,
        )
        session.add(job)
        session.flush()
        return job.id


def start(
    snapshot_id: int,
    item_id: str,
    mode: RestoreMode,
    *,
    dry_run: bool,
    target_item_id: str | None = None,
) -> int:
    """Create the job and run it on a worker thread. Returns the job id."""
    job_id = create_job(
        snapshot_id, item_id, mode, dry_run=dry_run, target_item_id=target_item_id
    )
    threading.Thread(
        target=run_job, args=(job_id,), name=f"restore-{job_id}", daemon=True
    ).start()
    return job_id


def _append(job_id: int, message: str) -> None:
    stamp = datetime.now(UTC).strftime("%H:%M:%S")
    with session_scope() as session:
        job = session.get(RestoreJob, job_id)
        if job is not None:
            job.log = (job.log or "") + f"{stamp}  {message}\n"
    log.info("[restore %s] %s", job_id, message)


def _finish(job_id: int, status: RunStatus, *, target: str | None = None, error: str | None = None):
    with session_scope() as session:
        job = session.get(RestoreJob, job_id)
        if job is None:
            return
        job.status = status
        job.finished_at = datetime.now(UTC)
        if target:
            job.target_item_id = target
        if error:
            job.error = error

        # Dry runs are deliberately not recorded: nothing changed, so there is
        # nothing anybody will need to account for later. Real restores are
        # recorded here as well as on the job, because the job row is attached
        # to a snapshot and dies with it, and "who put this back, and when?"
        # has to remain answerable after that backup ages out.
        if not job.dry_run:
            outcome = "completed" if status == RunStatus.SUCCESS else status.value
            events.record(
                EventKind.RESTORE_FINISHED,
                summary=(
                    f"Restore of '{job.title or job.item_id}' {outcome} "
                    f"({RESTORE_MODE_LABELS.get(job.mode, job.mode.value)})."
                ),
                actor=events.ACTOR_YOU,
                detail=error,
                **events.snapshot_context(job.snapshot),
                session=session,
            )


def run_job(job_id: int) -> None:
    """Execute a restore job. Never raises: failures are recorded on the job."""
    settings = get_settings()
    scratch = settings.scratch_dir / f"restore-{job_id}"
    scratch.mkdir(parents=True, exist_ok=True)

    try:
        with session_scope() as session:
            job = session.get(RestoreJob, job_id)
            if job is None:
                return
            snapshot = job.snapshot
            organization = snapshot.plan.organization
            backend = build_backend(snapshot.plan.storage_target)
            item = session.execute(
                select(SnapshotItem).where(
                    SnapshotItem.snapshot_id == snapshot.id,
                    SnapshotItem.item_id == job.item_id,
                )
            ).scalar_one_or_none()
            mode = job.mode
            dry_run = job.dry_run
            title = job.title
            prefix = snapshot.key_prefix
            snapshot_id = snapshot.id
            old_item_id = job.item_id
            target_item_id = job.target_item_id
            session.expunge_all()

        if mode == RestoreMode.REWIRE:
            if not target_item_id:
                _finish(job_id, RunStatus.FAILED, error="No replacement item was given.")
                return
            _append(
                job_id,
                f"{'Dry run: ' if dry_run else ''}pointing items that referenced "
                f"{old_item_id} at {target_item_id} instead.",
            )
            with _client_for(organization) as client:
                _restore_rewire(
                    job_id, client, snapshot_id, old_item_id, target_item_id, dry_run
                )
            return

        if item is None:
            _finish(job_id, RunStatus.FAILED, error="That item isn't in this backup any more.")
            return

        _append(
            job_id,
            f"{'Dry run: ' if dry_run else ''}{mode.value} restore of '{title}' "
            f"from the backup taken {snapshot.started_at:%d %b %Y %H:%M}.",
        )

        with _client_for(organization) as client:
            if mode == RestoreMode.OVERWRITE:
                _restore_overwrite(job_id, client, item, backend, scratch, dry_run)
            elif mode == RestoreMode.DEFINITION:
                _restore_definition(job_id, client, item, backend, prefix, scratch, dry_run)
            elif mode == RestoreMode.NEW_ITEM:
                _restore_new_item(job_id, client, item, backend, scratch, dry_run, title)
            else:
                raise ValueError(f"Unknown restore mode {mode}")

    except Exception as exc:  # noqa: BLE001 - recorded on the job
        log.exception("Restore job %s failed", job_id)
        _append(job_id, f"Failed: {exc}")
        _finish(job_id, RunStatus.FAILED, error=str(exc))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _fetch(backend, key: str, destination: Path, job_id: int) -> Path:
    _append(job_id, f"Fetching {key} from storage...")
    backend.get_file(key, destination)
    _append(job_id, f"Fetched {destination.stat().st_size:,} bytes.")
    return destination


def _restore_overwrite(job_id, client, item: SnapshotItem, backend, scratch: Path, dry_run: bool):
    if not item.data_key:
        raise ValueError("This backup holds no feature data for that item.")

    if dry_run:
        _append(
            job_id,
            f"Would replace the contents of item {item.item_id} with "
            f"{item.data_bytes:,} bytes captured from the backup"
            + (f" ({item.feature_count:,} features)." if item.feature_count else "."),
        )
        _append(job_id, "The item would keep its ID and service URL; nothing else breaks.")
        _append(job_id, "Nothing was changed. Re-run with the dry run switched off to apply.")
        _finish(job_id, RunStatus.SUCCESS, target=item.item_id)
        return

    archive = _fetch(backend, item.data_key, scratch / Path(item.data_key).name, job_id)
    _append(job_id, "Uploading and replacing the layer's contents...")
    result = overwrite_service(client, item.item_id, archive)
    for warning in result.warnings:
        _append(job_id, f"Note: {warning}")
    _append(job_id, f"Done. Item {item.item_id} keeps its ID and service URL.")
    _finish(job_id, RunStatus.SUCCESS, target=item.item_id)


def _restore_definition(
    job_id, client, item: SnapshotItem, backend, prefix: str, scratch: Path, dry_run: bool
):
    definition_dir = scratch / "definition"
    definition_dir.mkdir(parents=True, exist_ok=True)

    for name in ("item.json", "data.json"):
        key = f"{prefix}/items/{item.item_id}/{name}"
        if backend.exists(key):
            _fetch(backend, key, definition_dir / name, job_id)

    data_path = definition_dir / "data.json"
    if not data_path.exists():
        raise ValueError("This backup holds no saved configuration for that item.")

    saved = json.loads(data_path.read_text(encoding="utf-8"))
    live = client.get(f"/content/items/{item.item_id}/data")
    if saved == live:
        _append(job_id, "The saved version and the live version are identical, nothing to do.")
        _finish(job_id, RunStatus.SUCCESS, target=item.item_id)
        return

    _append(job_id, "The saved version differs from what's live now.")
    result = restore_item_definition(client, item.item_id, definition_dir, dry_run=dry_run)
    for warning in result.warnings:
        _append(job_id, f"Note: {warning}")
    if dry_run:
        _append(job_id, "Nothing was changed. Re-run with the dry run switched off to apply.")
    else:
        _append(job_id, f"Restored the saved configuration onto item {item.item_id}.")
    _finish(job_id, RunStatus.SUCCESS, target=item.item_id)


def _restore_new_item(
    job_id, client, item: SnapshotItem, backend, scratch: Path, dry_run: bool, title: str
):
    if not item.data_key:
        raise ValueError("This backup holds no feature data for that item.")

    new_title = f"{title} (restored {datetime.now(UTC):%Y-%m-%d})"
    if dry_run:
        _append(job_id, f"Would publish a new hosted feature layer called '{new_title}'.")
        _append(
            job_id,
            "It would get a new item ID. Maps and apps that referenced the original "
            "would keep pointing at the original, not at the copy.",
        )
        _append(job_id, "Nothing was changed. Re-run with the dry run switched off to apply.")
        _finish(job_id, RunStatus.SUCCESS)
        return

    archive = _fetch(backend, item.data_key, scratch / Path(item.data_key).name, job_id)
    _append(job_id, f"Uploading and publishing '{new_title}'...")
    result = upload_and_publish(client, archive, title=new_title)
    for warning in result.warnings:
        _append(job_id, f"Note: {warning}")
    _append(job_id, f"Published as new item {result.item_id}.")
    _append(job_id, _references_note(item))
    _finish(job_id, RunStatus.SUCCESS, target=result.item_id)


def _references_note(item: SnapshotItem) -> str:
    """How many other items in the backup referenced this one."""
    hits = find_references(item.snapshot_id, item.item_id)
    if not hits:
        return "No other items in this backup referenced the original."
    titles = ", ".join(hit.title for hit in hits[:5])
    more = f" and {len(hits) - 5} more" if len(hits) > 5 else ""
    return (
        f"{len(hits)} item(s) referenced the original: {titles}{more}. "
        "Use 'Point other items at this copy' to update them."
    )


# ----------------------------------------------------------------------
# Rewiring: making other items point at a restored copy
# ----------------------------------------------------------------------


@dataclass(slots=True)
class ReferenceHit:
    """An item whose saved configuration mentions another item."""

    item_id: str
    title: str
    item_type: str
    occurrences: int = 0


def find_references(snapshot_id: int, item_id: str) -> list[ReferenceHit]:
    """Items in this backup whose configuration mentions ``item_id``.

    Read from the stored JSON rather than from ArcGIS: it's free, it's fast,
    and it doesn't spend an organization's API quota just to draw a list.
    The live documents are only fetched for items that actually match.
    """
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is None:
            return []
        backend = build_backend(snapshot.plan.storage_target)
        prefix = snapshot.key_prefix
        source = session.execute(
            select(SnapshotItem).where(
                SnapshotItem.snapshot_id == snapshot_id, SnapshotItem.item_id == item_id
            )
        ).scalar_one_or_none()
        others = (
            session.execute(
                select(SnapshotItem).where(
                    SnapshotItem.snapshot_id == snapshot_id,
                    SnapshotItem.item_id != item_id,
                )
            )
            .scalars()
            .all()
        )
        session.expunge_all()

    needles = [item_id]
    if source is not None:
        service_url = _stored_service_url(backend, prefix, item_id)
        if service_url:
            needles.append(service_url)

    hits: list[ReferenceHit] = []
    for other in others:
        key = f"{prefix}/items/{other.item_id}/data.json"
        try:
            if not backend.exists(key):
                continue
            text = b"".join(backend.open_stream(key)).decode("utf-8", "ignore")
        except Exception as exc:  # noqa: BLE001 - a missing file is not fatal
            log.debug("Could not read %s: %s", key, exc)
            continue
        count = sum(text.count(needle) for needle in needles)
        if count:
            hits.append(
                ReferenceHit(
                    item_id=other.item_id,
                    title=other.title or other.item_id,
                    item_type=other.item_type,
                    occurrences=count,
                )
            )
    return sorted(hits, key=lambda hit: hit.title.lower())


def _stored_service_url(backend, prefix: str, item_id: str) -> str | None:
    """The service URL an item had when it was backed up.

    Web maps reference layers by item id *and* by hard-coded service URL, so
    rewiring has to replace both or the map still points at the dead service.
    """
    key = f"{prefix}/items/{item_id}/item.json"
    try:
        if not backend.exists(key):
            return None
        document = json.loads(b"".join(backend.open_stream(key)))
    except Exception:  # noqa: BLE001
        return None
    url = document.get("url")
    return url.rstrip("/") if isinstance(url, str) and url else None


def _restore_rewire(job_id, client, snapshot_id: int, old_id: str, new_id: str, dry_run: bool):
    from ..agol.restore import rewrite_references, update_item_data

    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is None:
            _finish(job_id, RunStatus.FAILED, error="That backup no longer exists.")
            return
        backend = build_backend(snapshot.plan.storage_target)
        prefix = snapshot.key_prefix

    old_url = _stored_service_url(backend, prefix, old_id)

    new_item = client.get(f"/content/items/{new_id}")
    new_url = (new_item.get("url") or "").rstrip("/") or None

    mapping = {old_id: new_id}
    if old_url and new_url:
        mapping[old_url] = new_url
        _append(job_id, f"Replacing references to {old_id} and its old service URL.")
    else:
        _append(job_id, f"Replacing references to {old_id}.")
        if old_url and not new_url:
            _append(
                job_id,
                "The restored copy has no service URL yet, so only item references "
                "can be updated. Re-run this once the layer has finished publishing.",
            )

    hits = find_references(snapshot_id, old_id)
    if not hits:
        _append(job_id, "Nothing in this backup referenced the original, nothing to do.")
        _finish(job_id, RunStatus.SUCCESS, target=new_id)
        return

    _append(job_id, f"{len(hits)} item(s) referenced the original.")
    changed = 0
    skipped = 0

    for hit in hits:
        try:
            live = client.get(f"/content/items/{hit.item_id}/data")
        except Exception as exc:  # noqa: BLE001
            _append(job_id, f"  {hit.title}: couldn't read the live version ({exc}); skipped.")
            skipped += 1
            continue

        rewritten = rewrite_references(live, mapping)
        if rewritten == live:
            _append(job_id, f"  {hit.title}: already points at the copy; left alone.")
            continue

        if dry_run:
            _append(
                job_id,
                f"  {hit.title} ({hit.item_type}): would update "
                f"{hit.occurrences} reference(s).",
            )
            changed += 1
            continue

        try:
            update_item_data(client, hit.item_id, rewritten)
            _append(job_id, f"  {hit.title}: updated to point at {new_id}.")
            changed += 1
        except Exception as exc:  # noqa: BLE001
            _append(job_id, f"  {hit.title}: could not be updated ({exc}).")
            skipped += 1

    if dry_run:
        _append(job_id, f"Would update {changed} item(s). Nothing was changed.")
    else:
        _append(job_id, f"Updated {changed} item(s); {skipped} could not be updated.")

    status = RunStatus.PARTIAL if skipped and not dry_run else RunStatus.SUCCESS
    _finish(job_id, status, target=new_id)
