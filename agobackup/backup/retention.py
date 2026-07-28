"""Grandfather-father-son retention.

Semantics follow restic/borg, which is what anyone who has run backups
before will expect: buckets are *calendar* periods, not sliding windows, and
within each bucket the newest snapshot survives. Rules combine with OR — a
snapshot kept by any rule is kept.

Two safety rails that restic does not have, added deliberately because this
tool prunes the only copy of somebody's GIS data:

* An all-zero policy keeps everything rather than deleting everything.
* The most recent successful snapshot is never pruned.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    keep_last: int = 0
    keep_daily: int = 7
    keep_weekly: int = 4
    keep_monthly: int = 12
    keep_yearly: int = 0

    @property
    def keeps_nothing(self) -> bool:
        return not any(
            (
                self.keep_last,
                self.keep_daily,
                self.keep_weekly,
                self.keep_monthly,
                self.keep_yearly,
            )
        )

    def describe(self) -> str:
        if self.keeps_nothing:
            return "Keep every snapshot forever."
        parts = []
        if self.keep_last:
            parts.append(f"the {self.keep_last} most recent")
        if self.keep_daily:
            parts.append(f"{self.keep_daily} daily")
        if self.keep_weekly:
            parts.append(f"{self.keep_weekly} weekly")
        if self.keep_monthly:
            parts.append(f"{self.keep_monthly} monthly")
        if self.keep_yearly:
            parts.append(f"{self.keep_yearly} yearly")
        return "Keep " + ", ".join(parts) + "."


#: Plain-language presets, so nobody has to reason about bucket arithmetic
#: to answer "how long do you want to keep backups?".
RETENTION_PRESETS: dict[str, tuple[str, RetentionPolicy]] = {
    "week": (
        "About a week",
        RetentionPolicy(keep_daily=7, keep_weekly=0, keep_monthly=0, keep_yearly=0),
    ),
    "month": (
        "About a month",
        RetentionPolicy(keep_daily=7, keep_weekly=4, keep_monthly=0, keep_yearly=0),
    ),
    "year": (
        "About a year (recommended)",
        RetentionPolicy(keep_daily=7, keep_weekly=4, keep_monthly=12, keep_yearly=0),
    ),
    "years": (
        "Several years",
        RetentionPolicy(keep_daily=7, keep_weekly=4, keep_monthly=12, keep_yearly=5),
    ),
    "forever": (
        "Keep every backup forever",
        RetentionPolicy(keep_last=0, keep_daily=0, keep_weekly=0, keep_monthly=0, keep_yearly=0),
    ),
}


def preset_for(policy: RetentionPolicy) -> str:
    """Which preset a saved policy corresponds to, or ``"custom"``."""
    for name, (_, preset) in RETENTION_PRESETS.items():
        if preset == policy:
            return name
    return "custom"


def policy_for_preset(name: str) -> RetentionPolicy | None:
    entry = RETENTION_PRESETS.get(name)
    return entry[1] if entry else None


@dataclass(frozen=True, slots=True)
class SnapshotRef:
    """Minimal view of a snapshot, so retention stays testable in isolation."""

    id: int
    timestamp: datetime


@dataclass(slots=True)
class RetentionPlan:
    keep: list[SnapshotRef]
    prune: list[SnapshotRef]
    reasons: dict[int, str]

    @property
    def is_noop(self) -> bool:
        return not self.prune


def _bucket_keys(moment: datetime) -> dict[str, tuple]:
    iso_year, iso_week, _ = moment.isocalendar()
    return {
        "daily": (moment.year, moment.month, moment.day),
        "weekly": (iso_year, iso_week),
        "monthly": (moment.year, moment.month),
        "yearly": (moment.year,),
    }


def plan_retention(
    snapshots: Iterable[SnapshotRef], policy: RetentionPolicy
) -> RetentionPlan:
    """Decide which snapshots to keep.

    ``snapshots`` may arrive in any order; they are sorted newest-first here.
    """
    ordered: Sequence[SnapshotRef] = sorted(
        snapshots, key=lambda snapshot: snapshot.timestamp, reverse=True
    )
    if not ordered:
        return RetentionPlan(keep=[], prune=[], reasons={})

    if policy.keeps_nothing:
        return RetentionPlan(
            keep=list(ordered),
            prune=[],
            reasons={snapshot.id: "no retention policy set" for snapshot in ordered},
        )

    limits = {
        "daily": policy.keep_daily,
        "weekly": policy.keep_weekly,
        "monthly": policy.keep_monthly,
        "yearly": policy.keep_yearly,
    }
    seen: dict[str, list[tuple]] = {name: [] for name in limits}

    keep: list[SnapshotRef] = []
    prune: list[SnapshotRef] = []
    reasons: dict[int, str] = {}

    for index, snapshot in enumerate(ordered):
        matched: list[str] = []

        if index == 0:
            matched.append("latest")
        if index < policy.keep_last:
            matched.append("last")

        keys = _bucket_keys(snapshot.timestamp)
        for name, limit in limits.items():
            if limit <= 0:
                continue
            bucket = keys[name]
            if bucket in seen[name]:
                continue
            if len(seen[name]) >= limit:
                continue
            seen[name].append(bucket)
            matched.append(name)

        if matched:
            keep.append(snapshot)
            reasons[snapshot.id] = ", ".join(matched)
        else:
            prune.append(snapshot)
            reasons[snapshot.id] = "no rule matched"

    return RetentionPlan(keep=keep, prune=prune, reasons=reasons)
