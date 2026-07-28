"""Deleting a backup has to remove the files too.

A delete that only removes the database row leaves gigabytes of orphaned
geodatabases on disk that nothing will ever clean up, and a repository whose
contents no longer match what the app says it holds.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakePortal  # noqa: F401

from agobackup.backup.runner import (
    count_unsuccessful_snapshots,
    delete_snapshot,
    delete_unsuccessful_snapshots,
    run_plan,
)
from agobackup.db import session_scope
from agobackup.models import RunStatus, Snapshot, SnapshotItem


def repo_files(tmp_path: Path) -> list[Path]:
    root = tmp_path / "repo"
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


@pytest.fixture
def keep_everything(plan: int) -> int:
    """Disable retention for this plan.

    Two runs on the same day are one "daily" bucket, so the default policy
    correctly prunes the older one — which would otherwise delete the very
    snapshot these tests are about.
    """
    from agobackup.models import BackupPlan

    with session_scope() as session:
        backup_plan = session.get(BackupPlan, plan)
        backup_plan.keep_last = 0
        backup_plan.keep_daily = 0
        backup_plan.keep_weekly = 0
        backup_plan.keep_monthly = 0
        backup_plan.keep_yearly = 0
    return plan


def test_deleting_a_snapshot_removes_its_files(portal, plan: int, tmp_path: Path):
    snapshot_id = run_plan(plan, trigger="test")
    assert repo_files(tmp_path)

    ok, message = delete_snapshot(snapshot_id)

    assert ok
    assert "Deleted" in message
    assert repo_files(tmp_path) == []


def test_deleting_a_snapshot_removes_its_records(portal, plan: int):
    snapshot_id = run_plan(plan, trigger="test")
    delete_snapshot(snapshot_id)

    with session_scope() as session:
        assert session.get(Snapshot, snapshot_id) is None
        remaining = (
            session.query(SnapshotItem).filter(SnapshotItem.snapshot_id == snapshot_id).count()
        )
    assert remaining == 0


def test_empty_folders_are_not_left_behind(portal, plan: int, tmp_path: Path):
    """Browsing the repository should show backups that exist, not ghosts."""
    snapshot_id = run_plan(plan, trigger="test")
    delete_snapshot(snapshot_id)

    root = tmp_path / "repo"
    leftovers = list(root.rglob("*")) if root.exists() else []
    assert leftovers == []


def test_deleting_an_old_snapshot_does_not_hollow_out_a_newer_one(
    portal, keep_everything: int, tmp_path: Path
):
    """Snapshots are self-contained even when one reused another's data."""
    plan = keep_everything
    first = run_plan(plan, trigger="test")
    second = run_plan(plan, trigger="test")  # reuses the unchanged layer

    with session_scope() as session:
        reused = (
            session.query(SnapshotItem)
            .filter(SnapshotItem.snapshot_id == second, SnapshotItem.data_key.is_not(None))
            .first()
        )
        kept_key = reused.data_key

    assert delete_snapshot(first)[0]

    surviving = (tmp_path / "repo" / kept_key)
    assert surviving.exists(), "the newer snapshot lost data when an older one was deleted"
    assert surviving.stat().st_size > 0


def test_a_running_snapshot_cannot_be_deleted(plan: int):
    from datetime import UTC, datetime

    from agobackup.backup.runner import _create_snapshot_row

    snapshot_id = _create_snapshot_row(plan, datetime.now(UTC), "manual")
    ok, message = delete_snapshot(snapshot_id)

    assert not ok
    assert "Cancel it first" in message
    with session_scope() as session:
        assert session.get(Snapshot, snapshot_id) is not None


def test_deleting_something_that_is_already_gone_is_not_an_error():
    ok, message = delete_snapshot(999999)
    assert not ok
    assert "no longer exists" in message


# ----------------------------------------------------------------------
# Bulk cleanup
# ----------------------------------------------------------------------


@pytest.fixture
def mixed_history(portal, keep_everything: int) -> int:
    """One good run plus two false starts, exactly the usual mess."""
    good = run_plan(keep_everything, trigger="test")
    for status in (RunStatus.FAILED, RunStatus.CANCELLED):
        bad = run_plan(keep_everything, trigger="test")
        with session_scope() as session:
            session.get(Snapshot, bad).status = status
    return good


def test_counting_unsuccessful_runs(mixed_history: int, plan: int):
    assert count_unsuccessful_snapshots(plan) == 2


def test_cleanup_removes_only_the_unsuccessful_runs(mixed_history: int, plan: int):
    good = mixed_history

    deleted, problems = delete_unsuccessful_snapshots(plan)

    assert (deleted, problems) == (2, 0)
    with session_scope() as session:
        remaining = [s.id for s in session.query(Snapshot).filter(Snapshot.plan_id == plan)]
    assert remaining == [good]


def test_cleanup_keeps_the_successful_backup_intact(mixed_history: int, plan: int, tmp_path: Path):
    good = mixed_history
    delete_unsuccessful_snapshots(plan)

    with session_scope() as session:
        snapshot = session.get(Snapshot, good)
        prefix = snapshot.key_prefix
        items = (
            session.query(SnapshotItem)
            .filter(SnapshotItem.snapshot_id == good, SnapshotItem.data_key.is_not(None))
            .all()
        )
        keys = [item.data_key for item in items]

    assert (tmp_path / "repo" / prefix / "manifest.json").exists()
    for key in keys:
        assert (tmp_path / "repo" / key).exists()


def test_cleanup_with_nothing_to_do_is_harmless(portal, plan: int):
    run_plan(plan, trigger="test")
    assert delete_unsuccessful_snapshots(plan) == (0, 0)


def test_old_failures_are_cleared_out_automatically(portal, keep_everything: int):
    """A plan that fails nightly shouldn't fill the disk with wreckage.

    Retention proper ignores failed runs on purpose — a string of failures
    must not satisfy "keep 7 daily" and let good backups age out — so
    failures get their own rule.
    """
    from agobackup.backup.runner import KEEP_RECENT_FAILURES, prune_old_failures
    from agobackup.models import StorageTarget
    from agobackup.storage import build_backend

    plan = keep_everything
    for _ in range(KEEP_RECENT_FAILURES + 3):
        snapshot_id = run_plan(plan, trigger="test")
        with session_scope() as session:
            session.get(Snapshot, snapshot_id).status = RunStatus.FAILED

    with session_scope() as session:
        backend = build_backend(session.query(StorageTarget).first())

    # Each completed run already prunes on its way out, so most are gone by
    # now; this last call clears whatever the final run left behind.
    prune_old_failures(plan, backend)

    assert count_unsuccessful_snapshots(plan) == KEEP_RECENT_FAILURES


def test_recent_failures_are_kept_for_diagnosis(portal, keep_everything: int):
    from agobackup.backup.runner import prune_old_failures
    from agobackup.models import StorageTarget
    from agobackup.storage import build_backend

    plan = keep_everything
    snapshot_id = run_plan(plan, trigger="test")
    with session_scope() as session:
        session.get(Snapshot, snapshot_id).status = RunStatus.FAILED
        backend = build_backend(session.query(StorageTarget).first())

    assert prune_old_failures(plan, backend) == 0
    with session_scope() as session:
        assert session.get(Snapshot, snapshot_id) is not None
