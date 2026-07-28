"""Retention is the one place a bug silently destroys data. Test it hard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agobackup.backup.retention import (
    RETENTION_PRESETS,
    RetentionPolicy,
    SnapshotRef,
    explain,
    plan_retention,
)


def daily_snapshots(count: int, *, start: datetime | None = None) -> list[SnapshotRef]:
    start = start or datetime(2026, 7, 27, 2, 0, tzinfo=UTC)
    return [SnapshotRef(id=i, timestamp=start - timedelta(days=i)) for i in range(count)]


def test_empty_input_is_a_noop():
    plan = plan_retention([], RetentionPolicy())
    assert plan.keep == []
    assert plan.prune == []


def test_zero_policy_keeps_everything():
    snapshots = daily_snapshots(50)
    plan = plan_retention(
        snapshots,
        RetentionPolicy(keep_last=0, keep_daily=0, keep_weekly=0, keep_monthly=0, keep_yearly=0),
    )
    assert plan.prune == []
    assert len(plan.keep) == 50


def test_keep_daily_keeps_newest_per_calendar_day():
    base = datetime(2026, 7, 27, 12, 0, tzinfo=UTC)
    snapshots = [
        SnapshotRef(id=1, timestamp=base),
        SnapshotRef(id=2, timestamp=base - timedelta(hours=6)),  # same day
        SnapshotRef(id=3, timestamp=base - timedelta(days=1)),
        SnapshotRef(id=4, timestamp=base - timedelta(days=2)),
    ]
    plan = plan_retention(
        snapshots,
        # keep_last pinned to zero: this is a test of the calendar bucket on
        # its own, and the default keep_last would rescue the duplicate.
        RetentionPolicy(
            keep_last=0, keep_daily=2, keep_weekly=0, keep_monthly=0, keep_yearly=0
        ),
    )
    kept = {snapshot.id for snapshot in plan.keep}
    assert 1 in kept  # newest of today
    assert 3 in kept  # newest of yesterday
    assert 2 not in kept  # older duplicate within the same day
    assert 4 not in kept  # beyond the daily limit


def test_latest_snapshot_is_never_pruned():
    """Safety rail: a policy must never leave zero copies."""
    snapshots = daily_snapshots(30)
    plan = plan_retention(
        snapshots,
        RetentionPolicy(keep_last=0, keep_daily=1, keep_weekly=0, keep_monthly=0, keep_yearly=0),
    )
    newest = max(snapshots, key=lambda s: s.timestamp)
    assert newest in plan.keep
    assert "latest" in plan.reasons[newest.id]


def test_weekly_and_monthly_buckets_combine():
    base = datetime(2026, 7, 27, 2, 0, tzinfo=UTC)
    snapshots = [SnapshotRef(id=i, timestamp=base - timedelta(days=i)) for i in range(120)]
    policy = RetentionPolicy(keep_daily=7, keep_weekly=4, keep_monthly=3, keep_yearly=0)
    plan = plan_retention(snapshots, policy)

    # 7 daily + 4 weekly + 3 monthly, minus overlap where one snapshot
    # satisfies several rules at once.
    assert 7 <= len(plan.keep) <= 14
    assert len(plan.keep) + len(plan.prune) == len(snapshots)
    # Everything kept has a recorded reason; nothing is kept by accident.
    for snapshot in plan.keep:
        assert plan.reasons[snapshot.id] != "no rule matched"


def test_keep_last_is_independent_of_calendar():
    base = datetime(2026, 7, 27, 12, 0, tzinfo=UTC)
    snapshots = [SnapshotRef(id=i, timestamp=base - timedelta(hours=i)) for i in range(10)]
    plan = plan_retention(
        snapshots,
        RetentionPolicy(keep_last=5, keep_daily=0, keep_weekly=0, keep_monthly=0, keep_yearly=0),
    )
    assert {s.id for s in plan.keep} == {0, 1, 2, 3, 4}


def test_unsorted_input_is_handled():
    snapshots = daily_snapshots(10)
    shuffled = [snapshots[3], snapshots[9], snapshots[0], snapshots[5]]
    plan = plan_retention(shuffled, RetentionPolicy(keep_daily=2))
    assert plan.keep[0].timestamp > plan.keep[-1].timestamp


def test_policy_description_is_readable():
    assert "7 daily" in RetentionPolicy().describe()
    assert RetentionPolicy(0, 0, 0, 0, 0).describe().startswith("Keep every")


# ----------------------------------------------------------------------
# The same-day trap
#
# A backup run by hand at 14:18 and the nightly schedule at 14:30 land in the
# same daily bucket, so with keep_last at zero the deliberate one is deleted
# minutes after it was taken. This actually happened. These tests are here so
# it cannot happen again quietly.
# ----------------------------------------------------------------------


def _same_day_pair() -> list[SnapshotRef]:
    base = datetime(2026, 7, 28, 14, 30, tzinfo=UTC)
    return [
        SnapshotRef(id=2, timestamp=base - timedelta(minutes=12)),  # run by hand
        SnapshotRef(id=3, timestamp=base),  # the schedule, right after
    ]


def test_default_policy_protects_a_backup_taken_by_hand():
    plan = plan_retention(_same_day_pair(), RetentionPolicy())
    assert {s.id for s in plan.keep} == {2, 3}
    assert plan.prune == []


def test_every_preset_except_forever_protects_it_too():
    for name, (_, policy) in RETENTION_PRESETS.items():
        if name == "forever":
            continue
        plan = plan_retention(_same_day_pair(), policy)
        assert plan.prune == [], f"preset {name!r} would delete a same-day backup"


def test_pruning_says_which_backup_displaced_it():
    """A deletion has to be able to explain itself; a count cannot."""
    plan = plan_retention(_same_day_pair(), RetentionPolicy(keep_last=0, keep_daily=7))
    (doomed,) = plan.prune
    reason = plan.reasons[doomed.id]

    assert doomed.id == 2
    assert "same day" in reason
    assert "28 Jul 2026 14:30" in reason  # names the backup that took the slot


def test_pruning_beyond_the_limit_says_so():
    plan = plan_retention(
        daily_snapshots(10),
        RetentionPolicy(keep_last=0, keep_daily=3, keep_weekly=0, keep_monthly=0, keep_yearly=0),
    )
    assert plan.prune
    assert "older than the 3 days" in plan.reasons[plan.prune[0].id]


def test_explanation_warns_about_the_same_day_trap():
    warned = explain(RetentionPolicy(keep_last=0, keep_daily=7))
    assert warned.warning is not None
    assert "same day" in warned.warning

    safe = explain(RetentionPolicy(keep_last=3, keep_daily=7))
    assert safe.warning is None
    assert any("3 most recent" in line for line in safe.lines)


def test_explanation_avoids_jargon():
    """Nobody should have to know what a grandfather-father-son scheme is."""
    text = " ".join(explain(RetentionPolicy()).lines).lower()
    for jargon in ("bucket", "gfs", "cron", "grandfather", "policy"):
        assert jargon not in text


def test_keeping_everything_still_says_something_useful():
    forever = explain(RetentionPolicy(0, 0, 0, 0, 0))
    assert "Every backup is kept" in forever.lines[0]
    assert forever.warning is not None  # the disk will fill; say so
