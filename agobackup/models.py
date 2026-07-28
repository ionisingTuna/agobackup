"""Database models (SQLAlchemy 2.0 declarative)."""

from __future__ import annotations

import enum
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class SelectionMode(str, enum.Enum):
    """How a plan decides which items to back up."""

    ALL = "all"
    FOLDER = "folder"
    TAG = "tag"
    OWNER = "owner"
    GROUP = "group"
    ITEMS = "items"


class PortalKind(str, enum.Enum):
    """ArcGIS Online is elastic and Esri-run. ArcGIS Enterprise is somebody's
    server, and hitting every service on it wakes an ArcSOC process for each
    one, and enough of those at once takes the site down. The two need very
    different pacing, so we detect which we're talking to."""

    ARCGIS_ONLINE = "arcgis_online"
    ENTERPRISE = "enterprise"


class StorageKind(str, enum.Enum):
    LOCAL = "local"
    S3 = "s3"


class RunStatus(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RestoreMode(str, enum.Enum):
    """How to put something back.

    Ordered by how disruptive they are. ``OVERWRITE`` is the only one that
    keeps an item's ID and service URL, and is therefore the only one that
    doesn't break every map and app pointing at it.
    """

    OVERWRITE = "overwrite"  # replace the data inside the existing layer
    DEFINITION = "definition"  # push a saved web map / app JSON back
    NEW_ITEM = "new_item"  # publish the backup as a brand-new item
    REWIRE = "rewire"  # point maps and apps at a restored copy


class ItemStatus(str, enum.Enum):
    OK = "ok"
    REUSED = "reused"  # unchanged since previous snapshot; payload deduped
    SKIPPED = "skipped"
    FAILED = "failed"


class EventKind(str, enum.Enum):
    """Things worth being able to look up long after they happened."""

    SNAPSHOT_STARTED = "snapshot.started"
    SNAPSHOT_FINISHED = "snapshot.finished"
    SNAPSHOT_DELETED = "snapshot.deleted"
    PLAN_DELETED = "plan.deleted"
    ORGANIZATION_DELETED = "organization.deleted"
    RESTORE_FINISHED = "restore.finished"


class User(Base):
    """A login for the web UI."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(150), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Organization(Base):
    """A connected ArcGIS Online (or Enterprise portal) organization."""

    __tablename__ = "organizations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    #: Folder name used in the backup repository, e.g. "riverside-county".
    slug: Mapped[str] = mapped_column(String(80), default="", index=True)
    portal_url: Mapped[str] = mapped_column(String(500), default="https://www.arcgis.com")
    username: Mapped[str] = mapped_column(String(200))
    password_encrypted: Mapped[str] = mapped_column(Text)

    #: Cached from /sharing/rest/portals/self so the UI can show context.
    org_id: Mapped[str | None] = mapped_column(String(64))
    org_name: Mapped[str | None] = mapped_column(String(300))
    is_admin_account: Mapped[bool] = mapped_column(Boolean, default=False)

    #: Detected on connection test. Drives how gently we treat the portal.
    portal_kind: Mapped[PortalKind] = mapped_column(
        Enum(PortalKind), default=PortalKind.ARCGIS_ONLINE
    )
    #: Minimum gap between requests, in milliseconds. 0 means "use the
    #: default for this portal kind".
    request_interval_ms: Mapped[int] = mapped_column(Integer, default=0)
    #: How many items to work on at once. 0 means "use the default".
    max_concurrent_items: Mapped[int] = mapped_column(Integer, default=0)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)

    plans: Mapped[list[BackupPlan]] = relationship(
        back_populates="organization", cascade="all, delete-orphan"
    )

    #: Deliberately cautious. A commercial backup product, run against a real
    #: Enterprise site, hit the REST endpoint of every registered service,
    #: woke an ArcSOC process for each of 1,000+ services, and took the site
    #: down. Backing off costs hours; not backing off costs an outage.
    ENTERPRISE_INTERVAL_MS = 1000
    ENTERPRISE_CONCURRENCY = 1
    ONLINE_INTERVAL_MS = 50
    ONLINE_CONCURRENCY = 2

    @property
    def effective_interval_ms(self) -> int:
        if self.request_interval_ms:
            return self.request_interval_ms
        if self.portal_kind == PortalKind.ENTERPRISE:
            return self.ENTERPRISE_INTERVAL_MS
        return self.ONLINE_INTERVAL_MS

    @property
    def effective_concurrency(self) -> int:
        if self.max_concurrent_items:
            return self.max_concurrent_items
        if self.portal_kind == PortalKind.ENTERPRISE:
            return self.ENTERPRISE_CONCURRENCY
        return self.ONLINE_CONCURRENCY


class StorageTarget(Base):
    """Where snapshots are written."""

    __tablename__ = "storage_targets"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    kind: Mapped[StorageKind] = mapped_column(Enum(StorageKind), default=StorageKind.LOCAL)

    #: Non-secret settings (path, bucket, endpoint, region, prefix).
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    #: Encrypted secrets (access key id / secret access key).
    secrets_encrypted: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text)

    @property
    def config(self) -> dict[str, Any]:
        return json.loads(self.config_json or "{}")

    @config.setter
    def config(self, value: dict[str, Any]) -> None:
        self.config_json = json.dumps(value)


class BackupPlan(Base):
    """A scheduled backup job: what to back up, where to, how long to keep."""

    __tablename__ = "backup_plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    #: Folder name used in the backup repository, e.g. "nightly-everything".
    slug: Mapped[str] = mapped_column(String(80), default="", index=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    storage_target_id: Mapped[int] = mapped_column(ForeignKey("storage_targets.id"))

    selection_mode: Mapped[SelectionMode] = mapped_column(
        Enum(SelectionMode), default=SelectionMode.ALL
    )
    #: Meaning depends on selection_mode (folder name, tag, owner username,
    #: group id, or a comma-separated list of item ids).
    selection_value: Mapped[str | None] = mapped_column(Text)

    #: Back up feature layer *data*, not just the item definition.
    include_data: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Preferred export format for hosted feature layers.
    data_format: Mapped[str] = mapped_column(String(50), default="File Geodatabase")
    #: Fall back to paged /query -> GeoJSON when export is unavailable
    #: (view layers, non-owned items, export failures).
    allow_query_fallback: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Skip re-exporting layers whose `modified` timestamp is unchanged and
    #: reference the previous snapshot's payload instead.
    skip_unchanged: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Whether to read data from services agobackup does not host, i.e.
    #: services running on somebody's ArcGIS Server. Off by default: each
    #: one touched wakes an ArcSOC process, and the underlying data lives in
    #: a geodatabase the organization is presumably already backing up.
    include_registered_services: Mapped[bool] = mapped_column(Boolean, default=False)

    schedule_cron: Mapped[str | None] = mapped_column(String(100), default="0 2 * * *")
    timezone_name: Mapped[str] = mapped_column(String(100), default="UTC")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    #: Three, not zero: with zero, two backups on the same calendar day share
    #: one daily slot and the older is deleted the moment the newer finishes.
    keep_last: Mapped[int] = mapped_column(Integer, default=3)
    keep_daily: Mapped[int] = mapped_column(Integer, default=7)
    keep_weekly: Mapped[int] = mapped_column(Integer, default=4)
    keep_monthly: Mapped[int] = mapped_column(Integer, default=12)
    keep_yearly: Mapped[int] = mapped_column(Integer, default=0)

    #: Optional dead-man's-switch ping (healthchecks.io, Uptime Kuma, ...).
    healthcheck_url: Mapped[str | None] = mapped_column(String(500))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    organization: Mapped[Organization] = relationship(back_populates="plans")
    storage_target: Mapped[StorageTarget] = relationship()
    snapshots: Mapped[list[Snapshot]] = relationship(
        back_populates="plan", cascade="all, delete-orphan", order_by="Snapshot.started_at.desc()"
    )


class Snapshot(Base):
    """One execution of a plan: a point-in-time copy of the selected content."""

    __tablename__ = "snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("backup_plans.id", ondelete="CASCADE"))

    #: Repository key prefix, e.g. "plan-3/2026-07-27T090000Z".
    key_prefix: Mapped[str] = mapped_column(String(500))

    status: Mapped[RunStatus] = mapped_column(Enum(RunStatus), default=RunStatus.PENDING)
    trigger: Mapped[str] = mapped_column(String(20), default="schedule")  # schedule | manual

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    #: How many items this run intends to capture. Set as soon as the
    #: selection is resolved so the UI can show "12 of 31" while it works.
    total_items: Mapped[int] = mapped_column(Integer, default=0)
    item_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    bytes_written: Mapped[int] = mapped_column(Integer, default=0)
    bytes_reused: Mapped[int] = mapped_column(Integer, default=0)

    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verify_ok: Mapped[bool | None] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(Text)

    plan: Mapped[BackupPlan] = relationship(back_populates="snapshots")
    items: Mapped[list[SnapshotItem]] = relationship(
        back_populates="snapshot", cascade="all, delete-orphan"
    )
    logs: Mapped[list[LogLine]] = relationship(
        back_populates="snapshot", cascade="all, delete-orphan", order_by="LogLine.id"
    )

    @property
    def duration_seconds(self) -> float | None:
        if not self.finished_at:
            return None
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def percent_complete(self) -> int:
        if not self.total_items:
            return 0
        return min(100, round(100 * self.item_count / self.total_items))


class SnapshotItem(Base):
    """One ArcGIS item captured within a snapshot."""

    __tablename__ = "snapshot_items"
    __table_args__ = (UniqueConstraint("snapshot_id", "item_id", name="uq_snapshot_item"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("snapshots.id", ondelete="CASCADE"))

    item_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(500), default="")
    item_type: Mapped[str] = mapped_column(String(120), default="")
    owner: Mapped[str] = mapped_column(String(200), default="")
    folder: Mapped[str | None] = mapped_column(String(300))
    #: ArcGIS `modified` epoch-millis. Shown to people; NOT trusted for
    #: change detection, because it does not move when features are edited.
    source_modified: Mapped[int | None] = mapped_column(Integer)
    #: Combines the item's timestamp with the newest `lastEditDate` across
    #: the service's layers. This is what decides whether an export can be
    #: reused. Null means "couldn't tell", which always forces a re-export.
    data_fingerprint: Mapped[str | None] = mapped_column(String(200))

    status: Mapped[ItemStatus] = mapped_column(Enum(ItemStatus), default=ItemStatus.OK)
    method: Mapped[str | None] = mapped_column(String(50))  # export | query | metadata-only
    #: Digest of the item's saved configuration (its ``data.json``). Lets the
    #: history view answer "did this map actually change?" without reading
    #: every snapshot back out of storage.
    definition_sha256: Mapped[str | None] = mapped_column(String(64))
    data_key: Mapped[str | None] = mapped_column(String(700))
    data_sha256: Mapped[str | None] = mapped_column(String(64))
    data_bytes: Mapped[int] = mapped_column(Integer, default=0)
    feature_count: Mapped[int | None] = mapped_column(Integer)
    #: When status == REUSED, the snapshot whose payload this points at.
    reused_from_snapshot_id: Mapped[int | None] = mapped_column(Integer)
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    error: Mapped[str | None] = mapped_column(Text)

    snapshot: Mapped[Snapshot] = relationship(back_populates="items")


class LogLine(Base):
    """Run log, surfaced live in the UI."""

    __tablename__ = "log_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("snapshots.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    level: Mapped[str] = mapped_column(String(10), default="INFO")
    message: Mapped[str] = mapped_column(Text)

    snapshot: Mapped[Snapshot] = relationship(back_populates="logs")


class RestoreJob(Base):
    """One attempt to put something back into ArcGIS.

    Restores are recorded rather than fired and forgotten: they are the
    destructive half of this tool, and "what did we change, and when?" needs
    an answer that isn't somebody's memory.
    """

    __tablename__ = "restore_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("snapshots.id", ondelete="CASCADE"))
    #: The ArcGIS item this came from.
    item_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(500), default="")

    mode: Mapped[RestoreMode] = mapped_column(Enum(RestoreMode))
    #: Dry runs report what would happen and change nothing. The default.
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True)

    status: Mapped[RunStatus] = mapped_column(Enum(RunStatus), default=RunStatus.PENDING)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    #: Where the data ended up. Differs from ``item_id`` for a new-item
    #: restore. For a rewire job it's the item everything is being pointed
    #: *at*, while ``item_id`` is the dead reference being replaced.
    target_item_id: Mapped[str | None] = mapped_column(String(64))
    log: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str | None] = mapped_column(Text)

    snapshot: Mapped[Snapshot] = relationship()

    @property
    def duration_seconds(self) -> float | None:
        if not self.finished_at:
            return None
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def log_lines(self) -> list[str]:
        return [line for line in (self.log or "").splitlines() if line.strip()]


class Event(Base):
    """A durable record of something happening, kept after the thing is gone.

    Every other table here cascades: delete a snapshot and its log, its items
    and its restore history go with it, which means the moment somebody asks
    "where did my backup go?" the only records that could answer have already
    been destroyed. For a backup tool that is the wrong way round.

    So this table has **no foreign keys on purpose**. Ids are stored as plain
    integers and the human-readable labels are copied in rather than joined
    to, so a row still reads correctly when the snapshot, the plan and even
    the organization it describes have all been deleted. Nothing cascades
    into it, and nothing should ever be added that does.
    """

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    kind: Mapped[EventKind] = mapped_column(Enum(EventKind), index=True)

    #: Deliberately not ForeignKey. See the class docstring.
    plan_id: Mapped[int | None] = mapped_column(Integer, index=True)
    plan_name: Mapped[str] = mapped_column(String(200), default="")
    snapshot_id: Mapped[int | None] = mapped_column(Integer, index=True)
    #: How the snapshot was shown to people, e.g. "28 Jul 2026 14:18".
    snapshot_label: Mapped[str] = mapped_column(String(120), default="")
    #: Where it lived in the repository, so a deleted backup can still be
    #: hunted for in object storage or in an off-site copy of it.
    snapshot_key: Mapped[str] = mapped_column(String(500), default="")

    #: Who or what did this: "you", "the schedule", "retention", "cleanup".
    actor: Mapped[str] = mapped_column(String(60), default="")
    #: One plain-English line. This is what the Activity page shows.
    summary: Mapped[str] = mapped_column(Text, default="")
    detail: Mapped[str | None] = mapped_column(Text)


class Setting(Base):
    """Small key/value store for app-level settings."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
