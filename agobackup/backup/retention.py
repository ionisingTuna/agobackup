"""Grandfather-father-son retention.

Semantics follow restic/borg, which is what anyone who has run backups
before will expect: buckets are *calendar* periods, not sliding windows, and
within each bucket the newest snapshot survives. Rules combine with OR, so a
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
    #: Defaults to 3 rather than 0 on purpose. With ``keep_last`` at zero,
    #: recency counts for nothing: two backups on the same calendar day both
    #: land in one daily bucket and the older one is deleted the moment the
    #: newer finishes. That is correct GFS behaviour and a nasty surprise:
    #: somebody runs a backup by hand before making a change, the nightly
    #: schedule fires, and the backup they took deliberately is gone.
    keep_last: int = 3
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
        RetentionPolicy(keep_last=3, keep_daily=7, keep_weekly=0, keep_monthly=0, keep_yearly=0),
    ),
    "month": (
        "About a month",
        RetentionPolicy(keep_last=3, keep_daily=7, keep_weekly=4, keep_monthly=0, keep_yearly=0),
    ),
    "year": (
        "About a year (recommended)",
        RetentionPolicy(keep_last=3, keep_daily=7, keep_weekly=4, keep_monthly=12, keep_yearly=0),
    ),
    "years": (
        "Several years",
        RetentionPolicy(keep_last=3, keep_daily=7, keep_weekly=4, keep_monthly=12, keep_yearly=5),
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


#: Bucket names, finest period first. Order matters: it decides which rule
#: gets blamed when a snapshot is pruned, and "a newer backup the same day"
#: is a more useful explanation than "a newer backup the same year".
PERIODS = ("daily", "weekly", "monthly", "yearly")

_PERIOD_NOUN = {"daily": "day", "weekly": "week", "monthly": "month", "yearly": "year"}
_PERIOD_PLURAL = {"daily": "days", "weekly": "weeks", "monthly": "months", "yearly": "years"}


@dataclass(frozen=True, slots=True)
class Explanation:
    """What a policy means, in sentences rather than bucket arithmetic."""

    lines: list[str]
    warning: str | None = None


def explain(policy: RetentionPolicy) -> Explanation:
    """Describe a policy the way it will actually behave.

    Written for somebody who has never heard of grandfather-father-son and
    should not have to. The warning is the important half: the surprising
    part of calendar buckets is not what they keep, it's that a second backup
    inside one bucket silently displaces the first.
    """
    if policy.keeps_nothing:
        return Explanation(
            lines=["Every backup is kept. Nothing is ever deleted automatically."],
            warning=(
                "Nothing is ever removed, so the space these backups use will keep "
                "growing. Fine to start with, but worth revisiting once you know how "
                "big a backup of your organization is."
            ),
        )

    limits = {
        "daily": policy.keep_daily,
        "weekly": policy.keep_weekly,
        "monthly": policy.keep_monthly,
        "yearly": policy.keep_yearly,
    }

    lines: list[str] = []
    if policy.keep_last == 1:
        lines.append("The most recent backup is always kept, however old it is.")
    elif policy.keep_last > 1:
        lines.append(
            f"The {policy.keep_last} most recent backups are always kept, "
            "however old they are."
        )

    for name in PERIODS:
        count = limits[name]
        if count <= 0:
            continue
        if count == 1:
            lines.append(f"One backup from the current {_PERIOD_NOUN[name]}.")
        else:
            lines.append(
                f"One backup from each of the last {count} {_PERIOD_PLURAL[name]}."
            )

    lines.append("The newest backup is never deleted, whatever else is set here.")

    warning = None
    finest = next((name for name in PERIODS if limits[name] > 0), None)
    if finest is not None and policy.keep_last < 2:
        noun = _PERIOD_NOUN[finest]
        warning = (
            f"Only one backup per {noun} is kept, so running a second backup in the "
            f"same {noun} replaces the first. A backup you take by hand before "
            f"making a change would be deleted by that {noun}'s scheduled run. "
            "Set 'Most recent' to 2 or more to stop that happening."
        )
    return Explanation(lines=lines, warning=warning)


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
    #: bucket key -> the snapshot already holding that slot.
    claimed: dict[str, dict[tuple, SnapshotRef]] = {name: {} for name in limits}

    keep: list[SnapshotRef] = []
    prune: list[SnapshotRef] = []
    reasons: dict[int, str] = {}

    for index, snapshot in enumerate(ordered):
        matched: list[str] = []
        #: Rules that rejected this snapshot, and why, kept so a deletion
        #: can explain itself rather than reporting a bare count.
        displaced_by: list[tuple[str, SnapshotRef]] = []
        exhausted: list[str] = []

        if index == 0:
            matched.append("latest")
        if index < policy.keep_last:
            matched.append("last")

        keys = _bucket_keys(snapshot.timestamp)
        for name in PERIODS:
            limit = limits[name]
            if limit <= 0:
                continue
            bucket = keys[name]
            holder = claimed[name].get(bucket)
            if holder is not None:
                displaced_by.append((name, holder))
                continue
            if len(claimed[name]) >= limit:
                exhausted.append(name)
                continue
            claimed[name][bucket] = snapshot
            matched.append(name)

        if matched:
            keep.append(snapshot)
            reasons[snapshot.id] = ", ".join(matched)
        else:
            prune.append(snapshot)
            reasons[snapshot.id] = _prune_reason(displaced_by, exhausted, limits)

    return RetentionPlan(keep=keep, prune=prune, reasons=reasons)


def _prune_reason(
    displaced_by: list[tuple[str, SnapshotRef]],
    exhausted: list[str],
    limits: dict[str, int],
) -> str:
    """Why this snapshot is going, in words somebody can act on.

    "Retention removed 1 old backup" is not an explanation; it's the reason
    people conclude a backup tool ate their data. The finest period wins,
    because "a newer backup from the same day" is the case that actually
    surprises people.
    """
    if displaced_by:
        # Built in PERIODS order, so the first entry is the finest period.
        name, holder = displaced_by[0]
        noun = _PERIOD_NOUN[name]
        return (
            f"a newer backup from the same {noun} "
            f"({holder.timestamp:%d %b %Y %H:%M}) is being kept instead, and only "
            f"one backup per {noun} is kept"
        )
    for name in PERIODS:
        if name in exhausted:
            return f"it is older than the {limits[name]} {_PERIOD_PLURAL[name]} being kept"
    return "no retention rule keeps it"
