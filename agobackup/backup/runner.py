"""Snapshot orchestration: the thing that actually runs a backup."""

from __future__ import annotations

import logging
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import __version__, events
from ..agol.client import AgolClient
from ..agol.errors import AgolError
from ..agol.export import (
    FORMAT_FILEGDB,
    ExportResult,
    data_fingerprint,
    export_item_data,
    layer_feature_count,
    query_layer_to_geojson,
)
from ..agol.inventory import InventoryItem, collect
from ..agol.items import capture_item
from ..config import get_settings
from ..crypto import decrypt
from ..db import session_scope
from ..models import (
    BackupPlan,
    EventKind,
    ItemStatus,
    LogLine,
    Organization,
    RunStatus,
    Snapshot,
    SnapshotItem,
)
from ..naming import sync_organization_slug, sync_plan_slug
from ..notify.healthcheck import ping_healthcheck
from ..schedule import resolve_timezone
from ..storage import StorageBackend, build_backend, sha256_file
from .manifest import MANIFEST_FILENAME, Manifest, ManifestItem
from .retention import RetentionPolicy, SnapshotRef, plan_retention

log = logging.getLogger(__name__)

#: Cancellation flags, keyed by snapshot id.
_cancel_flags: dict[int, threading.Event] = {}
_cancel_lock = threading.Lock()


def request_cancel(snapshot_id: int) -> bool:
    with _cancel_lock:
        event = _cancel_flags.get(snapshot_id)
    if event is None:
        return False
    event.set()
    return True


def is_running(snapshot_id: int) -> bool:
    with _cancel_lock:
        return snapshot_id in _cancel_flags


class PlanAlreadyRunning(RuntimeError):
    """Raised when a plan is asked to start while a run of it is in flight.

    A first full-organization backup can run for days. Left unguarded, the
    next night's schedule, or somebody pressing Run now, would start a
    second copy of the same work, doubling the load on an API quota that is
    already shared org-wide.
    """

    def __init__(self, plan_id: int, snapshot_id: int):
        super().__init__(f"Plan {plan_id} is already running as snapshot {snapshot_id}")
        self.plan_id = plan_id
        self.snapshot_id = snapshot_id


#: One lock per plan, so two requests arriving together can't both pass the
#: "is anything running?" check.
_start_locks: dict[int, threading.Lock] = {}
_start_locks_guard = threading.Lock()


def _start_lock(plan_id: int) -> threading.Lock:
    with _start_locks_guard:
        return _start_locks.setdefault(plan_id, threading.Lock())


def active_snapshot_id(plan_id: int) -> int | None:
    """The in-flight run for this plan, if there is one.

    Trustworthy because interrupted runs are reaped at startup, so a row
    still marked running really is running.
    """
    with session_scope() as session:
        return session.execute(
            select(Snapshot.id)
            .where(
                Snapshot.plan_id == plan_id,
                Snapshot.status.in_([RunStatus.RUNNING, RunStatus.PENDING]),
            )
            .order_by(Snapshot.started_at.desc())
            .limit(1)
        ).scalar_one_or_none()


@dataclass(slots=True)
class ItemOutcome:
    inventory: InventoryItem
    manifest_item: ManifestItem
    status: ItemStatus
    bytes_written: int = 0
    bytes_reused: int = 0
    duration_seconds: float = 0.0
    log_lines: list[tuple[str, str]] = field(default_factory=list)


def snapshot_key(
    org_slug: str,
    plan_slug: str,
    moment: datetime,
    snapshot_id: int,
    timezone_name: str = "UTC",
) -> str:
    """Where a snapshot lives in the repository.

    Named so it makes sense to somebody browsing the folder in Explorer a
    year from now: ``riverside/nightly-everything/2026-07-27_1712-14`` rather
    than ``plan-1/...``. The date and time are shown in the plan's own
    timezone, because a folder stamped 00:12 for a backup someone watched
    run at 17:12 is just a bug report waiting to happen.

    Still sorts chronologically, and the snapshot id keeps two runs that
    start in the same minute apart.
    """
    local = moment.astimezone(resolve_timezone(timezone_name))
    stamp = local.strftime("%Y-%m-%d_%H%M")
    return f"{org_slug or 'organization'}/{plan_slug or 'backup'}/{stamp}-{snapshot_id}"


def _actor_for(trigger: str) -> str:
    return {
        "manual": events.ACTOR_YOU,
        "schedule": events.ACTOR_SCHEDULE,
    }.get(trigger, events.ACTOR_SYSTEM)


def _create_snapshot_row(plan_id: int, started: datetime, trigger: str) -> int:
    """Claim the run by writing a RUNNING row before doing any work."""
    with session_scope() as session:
        snapshot = Snapshot(
            plan_id=plan_id,
            key_prefix="",
            status=RunStatus.RUNNING,
            trigger=trigger,
            started_at=started,
        )
        session.add(snapshot)
        session.flush()

        plan = session.get(BackupPlan, plan_id)
        events.record(
            EventKind.SNAPSHOT_STARTED,
            summary=f"Backup started, {_started_by(trigger)}.",
            actor=_actor_for(trigger),
            plan_id=plan_id,
            plan_name=plan.name if plan is not None else "",
            snapshot_id=snapshot.id,
            snapshot_label=events.label_for(snapshot),
            session=session,
            ts=started,
        )
        return snapshot.id


def _started_by(trigger: str) -> str:
    if trigger == "manual":
        return "run by hand"
    if trigger == "schedule":
        return "on schedule"
    return f"triggered by {trigger}"


def claim(plan_id: int, trigger: str) -> tuple[int, datetime]:
    """Reserve the run and create its row. Raises if one is already going.

    Separated from the work so a caller can learn the snapshot id
    immediately, so the web UI sends you straight to the running backup rather
    than to a list you then have to hunt through.
    """
    started = datetime.now(UTC)
    with _start_lock(plan_id):
        existing = active_snapshot_id(plan_id)
        if existing is not None:
            _log(
                existing,
                "WARNING",
                f"A {trigger} run was requested at "
                f"{started:%d %b %H:%M} UTC, but this backup is still going, so it "
                "was skipped. Nothing was missed, because this run is still capturing "
                "everything, and the next one will pick up any changes since.",
            )
            raise PlanAlreadyRunning(plan_id, existing)
        return _create_snapshot_row(plan_id, started, trigger), started


def start_plan(plan_id: int, *, trigger: str = "manual") -> int:
    """Claim the run, then carry it out on a worker thread.

    Returns the new snapshot id straight away so the caller can link to it.
    """
    snapshot_id, started = claim(plan_id, trigger)

    def work() -> None:
        try:
            _run_claimed(plan_id, snapshot_id, started, trigger)
        except Exception:  # noqa: BLE001 - recorded on the snapshot row
            log.exception("Run of plan %s failed", plan_id)

    threading.Thread(target=work, name=f"backup-plan-{plan_id}", daemon=True).start()
    return snapshot_id


def run_plan(plan_id: int, *, trigger: str = "schedule") -> int:
    """Execute a backup plan synchronously. Returns the snapshot id.

    Raises :class:`PlanAlreadyRunning` if a run of this plan is in flight.
    """
    snapshot_id, started = claim(plan_id, trigger)
    return _run_claimed(plan_id, snapshot_id, started, trigger)


def _run_claimed(plan_id: int, snapshot_id: int, started: datetime, trigger: str) -> int:
    settings = get_settings()

    with session_scope() as session:
        plan = session.get(BackupPlan, plan_id)
        if plan is None:
            raise ValueError(f"No backup plan with id {plan_id}")
        organization = session.get(Organization, plan.organization_id)
        if organization is None:
            raise ValueError(f"Plan {plan_id} has no organization")

        snapshot = session.get(Snapshot, snapshot_id)
        assert snapshot is not None
        # Slugs are kept current here as well as on save, so a plan created
        # before this existed still lands in a readable folder.
        org_slug = sync_organization_slug(session, organization)
        plan_slug = sync_plan_slug(session, plan)
        # The id goes into the key so two runs starting in the same minute,
        # a manual run racing the schedule for instance, cannot share a prefix and
        # overwrite each other's objects.
        snapshot.key_prefix = snapshot_key(
            org_slug, plan_slug, started, snapshot_id, plan.timezone_name
        )
        plan_name = plan.name
        portal_url = organization.portal_url
        org_id = organization.org_id
        username = organization.username
        password = decrypt(organization.password_encrypted, settings.secret_key)
        storage_target = plan.storage_target
        backend = build_backend(storage_target)
        policy = RetentionPolicy(
            keep_last=plan.keep_last,
            keep_daily=plan.keep_daily,
            keep_weekly=plan.keep_weekly,
            keep_monthly=plan.keep_monthly,
            keep_yearly=plan.keep_yearly,
        )
        plan_config = _PlanConfig(
            include_data=plan.include_data,
            data_format=plan.data_format,
            allow_query_fallback=plan.allow_query_fallback,
            skip_unchanged=plan.skip_unchanged,
            include_registered_services=plan.include_registered_services,
            selection_mode=plan.selection_mode.value,
            selection_value=plan.selection_value,
            healthcheck_url=plan.healthcheck_url,
        )
        # Pacing belongs to the portal, not to the plan: it's a property of
        # what the far end can survive.
        portal_kind = organization.portal_kind.value
        request_interval = organization.effective_interval_ms / 1000.0
        concurrency = organization.effective_concurrency

    cancel = threading.Event()
    with _cancel_lock:
        _cancel_flags[snapshot_id] = cancel

    scratch = settings.scratch_dir / f"snapshot-{snapshot_id}"
    scratch.mkdir(parents=True, exist_ok=True)

    try:
        _execute(
            snapshot_id=snapshot_id,
            plan_id=plan_id,
            plan_name=plan_name,
            plan_config=plan_config,
            portal_url=portal_url,
            username=username,
            password=password,
            org_id=org_id,
            backend=backend,
            policy=policy,
            scratch=scratch,
            cancel=cancel,
            concurrency=concurrency,
            request_interval=request_interval,
            portal_kind=portal_kind,
        )
    except Exception as exc:  # noqa: BLE001 - recorded on the snapshot row
        log.exception("Backup run %s failed", snapshot_id)
        _finish(snapshot_id, RunStatus.FAILED, error=str(exc))
        _ping(plan_config.healthcheck_url, success=False, message=str(exc))
        raise
    finally:
        with _cancel_lock:
            _cancel_flags.pop(snapshot_id, None)
        shutil.rmtree(scratch, ignore_errors=True)

    return snapshot_id


@dataclass(slots=True)
class _PlanConfig:
    include_data: bool
    data_format: str
    allow_query_fallback: bool
    skip_unchanged: bool
    include_registered_services: bool
    selection_mode: str
    selection_value: str | None
    healthcheck_url: str | None


def _execute(
    *,
    snapshot_id: int,
    plan_id: int,
    plan_name: str,
    plan_config: _PlanConfig,
    portal_url: str,
    username: str,
    password: str,
    org_id: str | None,
    backend: StorageBackend,
    policy: RetentionPolicy,
    scratch: Path,
    cancel: threading.Event,
    concurrency: int,
    request_interval: float,
    portal_kind: str,
) -> None:
    settings = get_settings()
    key_prefix = _snapshot_prefix(snapshot_id)

    _log(snapshot_id, "INFO", f"Starting backup of {portal_url} as {username}")
    if portal_kind == "enterprise":
        _log(
            snapshot_id,
            "INFO",
            f"This is an ArcGIS Enterprise portal, so requests are paced at one "
            f"every {request_interval:.2f}s with {concurrency} item(s) at a time to "
            "avoid overwhelming the server.",
        )

    with AgolClient(
        portal_url,
        username,
        password,
        quota_backoff_seconds=settings.quota_backoff_seconds,
        min_interval=request_interval,
    ) as client:
        info = client.verify()
        resolved_org_id = (info.get("id") or org_id) if info else org_id
        _log(snapshot_id, "INFO", f"Signed in to {info.get('name', 'portal')}")

        if plan_config.include_data and not client.is_org_admin:
            _log(
                snapshot_id,
                "WARNING",
                "Connected account does not hold the default administrator role. "
                "The portal export operation only works for items this account "
                "owns; other items will fall back to query export or metadata only.",
            )

        inventory = collect(
            client,
            plan_config.selection_mode,
            plan_config.selection_value,
            org_id=resolved_org_id,
        )
        _log(snapshot_id, "INFO", f"{len(inventory)} item(s) selected")

        previous = _previous_item_index(plan_id, snapshot_id)
        reusable = sum(1 for item in inventory if item.item_id in previous)
        if reusable and plan_config.skip_unchanged:
            _log(
                snapshot_id,
                "INFO",
                f"{reusable} item(s) were captured by an earlier run and will be "
                "reused if they haven't changed, so this run only has to fetch "
                f"the remaining {max(0, len(inventory) - reusable)}.",
            )

        manifest = Manifest.new(
            plan_id=plan_id,
            plan_name=plan_name,
            snapshot_key=key_prefix,
            portal_url=portal_url,
            org_id=resolved_org_id,
            version=__version__,
        )

        skipped_services = [
            item
            for item in inventory
            if item.is_registered_service and not plan_config.include_registered_services
        ]
        if skipped_services:
            _log(
                snapshot_id,
                "INFO",
                f"{len(skipped_services)} service(s) run on a server agobackup "
                "doesn't host. Their item definitions are being saved, but their "
                "data is not being read, because reading it would wake a process on that "
                "server for every service. Turn on 'Also read data from services "
                "on your own ArcGIS Server' in the plan if you need it.",
            )
            for line in describe_external_services(skipped_services):
                _log(snapshot_id, "INFO", line)

        outcomes: list[ItemOutcome] = []
        workers = max(1, concurrency)
        total = len(inventory)
        _set_total(snapshot_id, total)

        # Results are handled as they arrive rather than in submission order,
        # so one slow layer can't hold back every completed item's progress
        # from reaching the database, which is what makes a long run look
        # like a hung one.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    _capture_one,
                    client=client,
                    item=item,
                    plan_config=plan_config,
                    scratch=scratch,
                    backend=backend,
                    key_prefix=key_prefix,
                    previous=previous,
                    cancel=cancel,
                )
                for item in inventory
            ]
            for done, future in enumerate(as_completed(futures), start=1):
                outcome = future.result()
                outcomes.append(outcome)
                for level, message in outcome.log_lines:
                    _log(snapshot_id, level, message)
                _persist_item(snapshot_id, outcome)
                _log(snapshot_id, "INFO", _progress_line(done, total, outcome))
                _update_progress(snapshot_id, outcomes)

        if cancel.is_set():
            _finish(
                snapshot_id,
                RunStatus.CANCELLED,
                error="Cancelled by user",
                item_count=len(outcomes),
            )
            _log(snapshot_id, "WARNING", "Run cancelled")
            return

        for outcome in outcomes:
            manifest.add(outcome.manifest_item)
        manifest.finalize()
        backend.put_bytes(f"{key_prefix}/{MANIFEST_FILENAME}", manifest.to_json())

        failed = sum(1 for outcome in outcomes if outcome.status == ItemStatus.FAILED)
        status = RunStatus.SUCCESS if failed == 0 else RunStatus.PARTIAL
        _finish(
            snapshot_id,
            status,
            item_count=len(outcomes),
            failed_count=failed,
            bytes_written=sum(o.bytes_written for o in outcomes),
            bytes_reused=sum(o.bytes_reused for o in outcomes),
        )
        _log(
            snapshot_id,
            "INFO",
            f"Snapshot complete: {len(outcomes) - failed} ok, {failed} failed, "
            f"{_human_bytes(sum(o.bytes_written for o in outcomes))} written",
        )

    for removal in apply_retention(plan_id, policy, backend):
        _log(snapshot_id, "INFO", f"Retention deleted {removal}.")

    discarded = prune_old_failures(plan_id, backend)
    if discarded:
        _log(
            snapshot_id,
            "INFO",
            f"Cleared out {discarded} old failed or cancelled run(s), keeping the "
            f"most recent {KEEP_RECENT_FAILURES} for diagnosis.",
        )

    _ping(plan_config.healthcheck_url, success=failed == 0, message=f"{failed} failed")


def _capture_one(
    *,
    client: AgolClient,
    item: InventoryItem,
    plan_config: _PlanConfig,
    scratch: Path,
    backend: StorageBackend,
    key_prefix: str,
    previous: dict[str, SnapshotItem],
    cancel: threading.Event,
) -> ItemOutcome:
    """Capture one item. Runs on a worker thread; never touches the database."""
    started = datetime.now(UTC)
    lines: list[tuple[str, str]] = []
    manifest_item = ManifestItem(
        item_id=item.item_id,
        title=item.title,
        item_type=item.item_type,
        owner=item.owner,
        folder=item.folder,
        source_modified=item.modified,
    )

    if cancel.is_set():
        manifest_item.status = "skipped"
        return ItemOutcome(item, manifest_item, ItemStatus.SKIPPED)

    item_dir = scratch / "items" / item.item_id
    item_key = f"{key_prefix}/items/{item.item_id}"

    try:
        capture = capture_item(client, item.item_id, item_dir)
        manifest_item.warnings.extend(capture.warnings)
        manifest_item.definition_sha256 = capture.definition_sha256
        for relative, path in _walk(item_dir):
            stored = backend.put_file(f"{item_key}/{relative}", path)
            manifest_item.files[relative] = stored.sha256 or ""
        written = capture.bytes_written
    except Exception as exc:  # noqa: BLE001
        manifest_item.status = "failed"
        manifest_item.error = f"definition capture failed: {exc}"
        lines.append(("ERROR", f"{item.title} ({item.item_id}): {exc}"))
        return ItemOutcome(item, manifest_item, ItemStatus.FAILED, log_lines=lines)

    reused_bytes = 0

    if item.is_registered_service and not plan_config.include_registered_services:
        # Deliberately never touched. This service's REST endpoint lives on
        # somebody's ArcGIS Server; requesting it wakes an ArcSOC process,
        # and doing that across a thousand services is how a backup tool
        # takes a production site down. The item definition is still saved.
        manifest_item.method = "external-not-read"
        manifest_item.warnings.append(
            "Data not read: this service runs on a server agobackup does not host."
        )
        lines.append(
            (
                "INFO",
                f"{item.title}: runs on {_host_of(item.url)}, which agobackup doesn't "
                "host, so the definition is saved but the data is not read.",
            )
        )
        return ItemOutcome(
            item,
            manifest_item,
            ItemStatus.OK,
            bytes_written=written,
            duration_seconds=_elapsed(started),
            log_lines=lines,
        )

    if plan_config.include_data and item.has_data:
        prior = previous.get(item.item_id)

        # Recorded on every run, including the first: a run that doesn't
        # write down what it saw leaves the next run with nothing to compare
        # against, and skip-unchanged could never engage at all.
        fingerprint: str | None = None
        if plan_config.skip_unchanged:
            fingerprint = data_fingerprint(
                client, {"url": item.url, "modified": item.modified, **(item.raw or {})}
            )
        manifest_item.data_fingerprint = fingerprint

        # Note what is *not* in this condition: the item's `modified`
        # timestamp on its own. It does not move when features are edited,
        # so trusting it would quietly ship stale data. A fingerprint of
        # None means "couldn't tell", and that always re-exports.
        unchanged = (
            fingerprint is not None
            and prior is not None
            and prior.data_fingerprint is not None
            and prior.data_fingerprint == fingerprint
        )

        if unchanged and prior is not None and prior.data_key:
            destination_key = f"{item_key}/{Path(prior.data_key).name}"
            try:
                backend.copy_within(prior.data_key, destination_key)
                manifest_item.status = "reused"
                manifest_item.method = prior.method
                manifest_item.data_key = destination_key
                manifest_item.data_sha256 = prior.data_sha256
                manifest_item.data_bytes = prior.data_bytes
                manifest_item.feature_count = prior.feature_count
                manifest_item.reused_from = prior.data_key
                reused_bytes = prior.data_bytes
                lines.append(
                    ("INFO", f"{item.title}: no edits since the last backup, copy reused")
                )
                return ItemOutcome(
                    item,
                    manifest_item,
                    ItemStatus.REUSED,
                    bytes_written=written,
                    bytes_reused=reused_bytes,
                    duration_seconds=_elapsed(started),
                    log_lines=lines,
                )
            except NotImplementedError:
                lines.append(("DEBUG", f"{item.title}: backend cannot dedup, re-exporting"))
            except Exception as exc:  # noqa: BLE001
                lines.append(("WARNING", f"{item.title}: reuse failed ({exc}), re-exporting"))

        result = _export_data(client, item, item_dir, plan_config, lines)
        if result is not None:
            digest = sha256_file(result.path)
            stored_key = f"{item_key}/{result.path.name}"
            backend.put_file(stored_key, result.path)
            manifest_item.method = result.method
            manifest_item.data_key = stored_key
            manifest_item.data_sha256 = digest
            manifest_item.data_bytes = result.bytes_written
            manifest_item.feature_count = result.feature_count
            written += result.bytes_written
        else:
            manifest_item.method = "metadata-only"
    else:
        manifest_item.method = "metadata-only"

    return ItemOutcome(
        item,
        manifest_item,
        ItemStatus.OK,
        bytes_written=written,
        duration_seconds=_elapsed(started),
        log_lines=lines,
    )


def _export_data(
    client: AgolClient,
    item: InventoryItem,
    item_dir: Path,
    plan_config: _PlanConfig,
    lines: list[tuple[str, str]],
) -> ExportResult | None:
    """Export path with query fallback, recording why a fallback happened."""
    data_dir = item_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    if not item.is_view:
        try:
            result = export_item_data(
                client,
                item.item_id,
                item.title,
                data_dir,
                export_format=plan_config.data_format or FORMAT_FILEGDB,
            )
            if item.url:
                result.feature_count = layer_feature_count(client, f"{item.url}/0")
            return result
        except AgolError as exc:
            lines.append(("WARNING", f"{item.title}: export failed ({exc})"))
            if not plan_config.allow_query_fallback:
                return None
    elif not plan_config.allow_query_fallback:
        lines.append(("INFO", f"{item.title}: view layer, data lives in the parent service"))
        return None

    if not item.url:
        lines.append(("WARNING", f"{item.title}: no service URL, captured definition only"))
        return None

    try:
        result = query_layer_to_geojson(client, f"{item.url}/0", data_dir / "layer0.geojson")
        lines.append(
            ("INFO", f"{item.title}: captured {result.feature_count} features via query fallback")
        )
        return result
    except Exception as exc:  # noqa: BLE001
        lines.append(("ERROR", f"{item.title}: query fallback failed ({exc})"))
        return None


# ----------------------------------------------------------------------
# Retention
# ----------------------------------------------------------------------


#: Failed runs are kept for diagnosis, but not forever, or a plan
#: that fails nightly quietly fills the disk with wreckage nobody reads.
KEEP_RECENT_FAILURES = 3


def prune_old_failures(plan_id: int, backend: StorageBackend) -> int:
    """Delete all but the most recent few failed or cancelled runs.

    Retention proper only considers successful snapshots, because you don't want a
    string of failures to satisfy your "keep 7 daily" rule and let good
    backups age out. But failures still take up space, so they get their own
    simple rule.
    """
    with session_scope() as session:
        ids = list(
            session.execute(
                select(Snapshot.id)
                .where(
                    Snapshot.plan_id == plan_id,
                    Snapshot.status.in_([RunStatus.FAILED, RunStatus.CANCELLED]),
                )
                .order_by(Snapshot.started_at.desc())
                .offset(KEEP_RECENT_FAILURES)
            )
            .scalars()
            .all()
        )

    removed = 0
    for snapshot_id in ids:
        ok, _ = delete_snapshot(
            snapshot_id,
            actor=events.ACTOR_CLEANUP,
            reason=(
                "an old failed or cancelled run, and only the "
                f"{KEEP_RECENT_FAILURES} most recent are kept for diagnosis"
            ),
        )
        removed += 1 if ok else 0
    return removed


@dataclass(frozen=True, slots=True)
class Removal:
    """One snapshot retention deleted, and why."""

    snapshot_id: int
    label: str
    reason: str

    def __str__(self) -> str:
        return f"the backup from {self.label}: {self.reason}"


def apply_retention(
    plan_id: int, policy: RetentionPolicy, backend: StorageBackend, *, dry_run: bool = False
) -> list[Removal]:
    """Prune snapshots that no retention rule keeps.

    Returns what was removed and why, rather than a count. A count is what
    produced "Retention removed 1 old backup(s)", technically true and
    completely useless to somebody wondering which one, and why it and not
    another.
    """
    with session_scope() as session:
        rows = (
            session.execute(
                select(Snapshot)
                .where(
                    Snapshot.plan_id == plan_id,
                    Snapshot.status.in_([RunStatus.SUCCESS, RunStatus.PARTIAL]),
                )
                .order_by(Snapshot.started_at.desc())
            )
            .scalars()
            .all()
        )
        refs = [SnapshotRef(id=row.id, timestamp=row.started_at) for row in rows]
        decision = plan_retention(refs, policy)
        by_id = {row.id: row for row in rows}

        if dry_run:
            return [
                Removal(ref.id, events.label_for(by_id[ref.id]), decision.reasons[ref.id])
                for ref in decision.prune
            ]

        removed: list[Removal] = []
        for ref in decision.prune:
            row = by_id[ref.id]
            reason = decision.reasons[ref.id]
            label = events.label_for(row)
            try:
                backend.delete_prefix(row.key_prefix)
            except Exception as exc:  # noqa: BLE001
                log.error("Could not delete %s from storage: %s", row.key_prefix, exc)
                continue
            events.record(
                EventKind.SNAPSHOT_DELETED,
                summary=f"Deleted by retention: {reason}.",
                actor=events.ACTOR_RETENTION,
                detail=f"Retention policy in force: {policy.describe()}",
                **events.snapshot_context(row),
                session=session,
            )
            session.delete(row)
            removed.append(Removal(ref.id, label, reason))
        return removed


def delete_snapshot(
    snapshot_id: int,
    *,
    actor: str = events.ACTOR_YOU,
    reason: str = "deleted from the Backups page",
) -> tuple[bool, str]:
    """Remove a snapshot's stored files and its record.

    Snapshots are self-contained: a reused item is copied (hard-linked on
    local disk, server-side copied on S3) into its own snapshot rather than
    pointed at an older one, so deleting an old snapshot can never hollow
    out a newer one.

    ``actor`` and ``reason`` end up in the activity log, which is the only
    thing that will still be able to explain this deletion afterwards.

    Returns ``(deleted, message)``. The message is shown to the user.
    """
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is None:
            return False, "That backup no longer exists."
        if snapshot.status == RunStatus.RUNNING:
            return False, "That backup is still running. Cancel it first, then delete it."

        label = f"{snapshot.plan.name} ({snapshot.started_at:%d %b %Y %H:%M})"
        prefix = snapshot.key_prefix
        try:
            backend = build_backend(snapshot.plan.storage_target)
        except Exception as exc:  # noqa: BLE001
            return False, f"Could not reach the storage for that backup: {exc}"

        removed = 0
        if prefix:
            try:
                removed = backend.delete_prefix(prefix)
            except Exception as exc:  # noqa: BLE001
                log.error("Could not delete %s from storage: %s", prefix, exc)
                return False, f"Could not delete the saved files: {exc}"

        events.record(
            EventKind.SNAPSHOT_DELETED,
            summary=f"Deleted: {reason}.",
            actor=actor,
            detail=f"{removed} saved file(s) removed from storage.",
            **events.snapshot_context(snapshot),
            session=session,
        )
        session.delete(snapshot)

    return True, f"Deleted '{label}' and its {removed} saved file(s)."


def delete_unsuccessful_snapshots(plan_id: int | None = None) -> tuple[int, int]:
    """Delete every failed or cancelled run. Returns (deleted, failed to delete).

    The common cleanup after a few false starts, which is otherwise a lot of
    clicking. Successful runs are never touched.
    """
    with session_scope() as session:
        query = select(Snapshot.id).where(
            Snapshot.status.in_([RunStatus.FAILED, RunStatus.CANCELLED])
        )
        if plan_id is not None:
            query = query.where(Snapshot.plan_id == plan_id)
        ids = list(session.execute(query).scalars().all())

    deleted = 0
    problems = 0
    for snapshot_id in ids:
        ok, _ = delete_snapshot(
            snapshot_id,
            actor=events.ACTOR_YOU,
            reason="cleared out with 'delete failed backups'",
        )
        if ok:
            deleted += 1
        else:
            problems += 1
    return deleted, problems


def count_unsuccessful_snapshots(plan_id: int | None = None) -> int:
    with session_scope() as session:
        query = select(func.count(Snapshot.id)).where(
            Snapshot.status.in_([RunStatus.FAILED, RunStatus.CANCELLED])
        )
        if plan_id is not None:
            query = query.where(Snapshot.plan_id == plan_id)
        return int(session.execute(query).scalar() or 0)


def preview_retention(
    plan_id: int, policy: RetentionPolicy
) -> tuple[list[Snapshot], list[Snapshot], dict[int, str]]:
    """What retention *would* do, shown in the UI before anything is deleted.

    The third element maps snapshot id to the reason it would go, so the form
    can say which backup and why rather than just how many.
    """
    with session_scope() as session:
        rows = (
            session.execute(
                select(Snapshot)
                .where(
                    Snapshot.plan_id == plan_id,
                    Snapshot.status.in_([RunStatus.SUCCESS, RunStatus.PARTIAL]),
                )
                .order_by(Snapshot.started_at.desc())
            )
            .scalars()
            .all()
        )
        by_id = {row.id: row for row in rows}
        decision = plan_retention(
            [SnapshotRef(id=row.id, timestamp=row.started_at) for row in rows], policy
        )
        return (
            [by_id[ref.id] for ref in decision.keep],
            [by_id[ref.id] for ref in decision.prune],
            dict(decision.reasons),
        )


# ----------------------------------------------------------------------
# Persistence helpers
# ----------------------------------------------------------------------


def _snapshot_prefix(snapshot_id: int) -> str:
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        assert snapshot is not None
        return snapshot.key_prefix


#: How many past runs to consider when looking for a copy of an item we
#: already hold. More than one because a first full-organization backup can
#: take days and be interrupted repeatedly before it ever completes.
RESUME_LOOKBACK_SNAPSHOTS = 10


def _previous_item_index(plan_id: int, current_snapshot_id: int) -> dict[str, SnapshotItem]:
    """The most recent good copy of each item, across recent runs.

    Crucially this includes runs that **failed or were cancelled**. A first
    backup of a whole organization can run for days; if it dies at hour 40,
    ignoring what it captured would mean starting from nothing, and a plan
    that can never finish is worse than no plan at all. Reading partial runs
    turns the next attempt into a resume: everything already captured and
    unchanged is re-linked in seconds, and work continues where it stopped.
    """
    with session_scope() as session:
        recent = (
            session.execute(
                select(Snapshot.id)
                .where(Snapshot.plan_id == plan_id, Snapshot.id != current_snapshot_id)
                .order_by(Snapshot.started_at.desc())
                .limit(RESUME_LOOKBACK_SNAPSHOTS)
            )
            .scalars()
            .all()
        )
        if not recent:
            return {}

        # Newest first, so the first copy seen of an item is the freshest.
        items = (
            session.execute(
                select(SnapshotItem)
                .where(
                    SnapshotItem.snapshot_id.in_(recent),
                    SnapshotItem.status.in_([ItemStatus.OK, ItemStatus.REUSED]),
                    SnapshotItem.data_key.is_not(None),
                )
                .order_by(SnapshotItem.snapshot_id.desc(), SnapshotItem.id.desc())
            )
            .scalars()
            .all()
        )
        session.expunge_all()

        index: dict[str, SnapshotItem] = {}
        for item in items:
            index.setdefault(item.item_id, item)
        return index


#: How many external services to name individually before summarising.
MAX_NAMED_SERVICES = 25


def describe_external_services(items: list[InventoryItem]) -> list[str]:
    """Name the services whose data was left alone, grouped by server.

    "2 services were skipped" is not actionable. Which two, and on whose
    server, is. That's the difference between a note and something you can
    go and look at.
    """
    from urllib.parse import urlsplit

    by_host: dict[str, list[InventoryItem]] = {}
    for item in items:
        host = urlsplit(item.url or "").netloc or "an unknown server"
        by_host.setdefault(host, []).append(item)

    lines: list[str] = []
    for host in sorted(by_host):
        group = sorted(by_host[host], key=lambda i: (i.title or "").lower())
        lines.append(f"  On {host} ({len(group)} item(s)):")
        for item in group[:MAX_NAMED_SERVICES]:
            lines.append(f"    - {item.title or item.item_id} ({item.item_type})")
        if len(group) > MAX_NAMED_SERVICES:
            lines.append(f"    - ...and {len(group) - MAX_NAMED_SERVICES} more")
    return lines


def _progress_line(done: int, total: int, outcome: ItemOutcome) -> str:
    manifest_item = outcome.manifest_item
    title = manifest_item.title or manifest_item.item_id
    if outcome.status == ItemStatus.FAILED:
        detail = "failed"
    elif outcome.status == ItemStatus.REUSED:
        detail = "unchanged"
    elif manifest_item.data_bytes:
        detail = f"{_human_bytes(manifest_item.data_bytes)} via {manifest_item.method}"
    else:
        detail = manifest_item.method or "captured"
    return f"[{done}/{total}] {title}: {detail}"


def _set_total(snapshot_id: int, total: int) -> None:
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is not None:
            snapshot.total_items = total


def _update_progress(snapshot_id: int, outcomes: list[ItemOutcome]) -> None:
    """Keep the dashboard honest while a long run is in flight."""
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is None:
            return
        snapshot.item_count = len(outcomes)
        snapshot.failed_count = sum(1 for o in outcomes if o.status == ItemStatus.FAILED)
        snapshot.bytes_written = sum(o.bytes_written for o in outcomes)
        snapshot.bytes_reused = sum(o.bytes_reused for o in outcomes)


def _persist_item(snapshot_id: int, outcome: ItemOutcome) -> None:
    manifest_item = outcome.manifest_item
    with session_scope() as session:
        session.add(
            SnapshotItem(
                snapshot_id=snapshot_id,
                item_id=manifest_item.item_id,
                title=manifest_item.title,
                item_type=manifest_item.item_type,
                owner=manifest_item.owner,
                folder=manifest_item.folder,
                source_modified=manifest_item.source_modified,
                data_fingerprint=manifest_item.data_fingerprint,
                status=outcome.status,
                method=manifest_item.method,
                definition_sha256=manifest_item.definition_sha256,
                data_key=manifest_item.data_key,
                data_sha256=manifest_item.data_sha256,
                data_bytes=manifest_item.data_bytes,
                feature_count=manifest_item.feature_count,
                duration_seconds=outcome.duration_seconds,
                error=manifest_item.error,
            )
        )


def reap_interrupted_runs() -> int:
    """Fail any run left mid-flight by a restart or crash.

    Backups execute inside this process, so a snapshot still marked running
    at startup cannot actually be running. It died with the last process.
    Leaving it as "running" makes a dead job look alive forever, which is
    worse than no status at all.
    """
    with session_scope() as session:
        stale = (
            session.execute(
                select(Snapshot).where(
                    Snapshot.status.in_([RunStatus.RUNNING, RunStatus.PENDING])
                )
            )
            .scalars()
            .all()
        )
        for snapshot in stale:
            snapshot.status = RunStatus.FAILED
            snapshot.finished_at = snapshot.finished_at or datetime.now(UTC)
            snapshot.error = (
                "Interrupted. agobackup stopped while this backup was running "
                "(restart, container update, or host shutdown). Anything already "
                "written is still on disk, but the snapshot is incomplete."
            )
            session.add(
                LogLine(
                    snapshot_id=snapshot.id,
                    level="ERROR",
                    message="Run interrupted: agobackup restarted before this backup finished.",
                )
            )
            events.record(
                EventKind.SNAPSHOT_FINISHED,
                summary="Backup interrupted. agobackup restarted while it was running.",
                actor=events.ACTOR_SYSTEM,
                detail=snapshot.error,
                **events.snapshot_context(snapshot),
                session=session,
            )
        return len(stale)


def _finish(snapshot_id: int, status: RunStatus, **fields: object) -> None:
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        if snapshot is None:
            return
        snapshot.status = status
        snapshot.finished_at = datetime.now(UTC)
        for key, value in fields.items():
            setattr(snapshot, key, value)

        events.record(
            EventKind.SNAPSHOT_FINISHED,
            summary=_finished_summary(snapshot),
            actor=_actor_for(snapshot.trigger),
            detail=snapshot.error,
            **events.snapshot_context(snapshot),
            session=session,
        )


def _finished_summary(snapshot: Snapshot) -> str:
    written = _human_bytes(snapshot.bytes_written)
    if snapshot.status == RunStatus.SUCCESS:
        return f"Backup finished: {snapshot.item_count} item(s), {written} written."
    if snapshot.status == RunStatus.PARTIAL:
        return (
            f"Backup finished with {snapshot.failed_count} failure(s): "
            f"{snapshot.item_count} item(s), {written} written."
        )
    if snapshot.status == RunStatus.CANCELLED:
        return f"Backup cancelled after {snapshot.item_count} item(s)."
    return f"Backup failed after {snapshot.item_count} item(s)."


def _log(snapshot_id: int, level: str, message: str) -> None:
    log.log(getattr(logging, level, logging.INFO), "[snapshot %s] %s", snapshot_id, message)
    with session_scope() as session:
        session.add(LogLine(snapshot_id=snapshot_id, level=level, message=message))


def _ping(url: str | None, *, success: bool, message: str = "") -> None:
    if url:
        ping_healthcheck(url, success=success, message=message)


def _walk(root: Path):
    for path in sorted(root.rglob("*")):
        if path.is_file():
            yield path.relative_to(root).as_posix(), path


def _host_of(url: str | None) -> str:
    from urllib.parse import urlsplit

    return urlsplit(url or "").netloc or "an unknown server"


def _elapsed(started: datetime) -> float:
    return (datetime.now(UTC) - started).total_seconds()


def _human_bytes(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def session_for_tests() -> Session:  # pragma: no cover - convenience for tests
    from ..db import SessionLocal

    return SessionLocal()
