"""A dead run must not look alive.

Backups execute in-process, so a snapshot still marked "running" after a
restart died with the previous process. Leaving it as running is worse than
no status at all — somebody sits watching a progress display that will never
move.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from agobackup.backup.runner import reap_interrupted_runs
from agobackup.db import init_db, session_scope
from agobackup.models import (
    BackupPlan,
    LogLine,
    Organization,
    RunStatus,
    Snapshot,
    StorageKind,
    StorageTarget,
)


@pytest.fixture
def plan_id(request: pytest.FixtureRequest) -> int:
    # Storage target names are unique, and these tests share one database.
    unique = request.node.name
    init_db()
    with session_scope() as session:
        organization = Organization(
            name="Reaper Org", username="svc", password_encrypted="x", slug="reaper-org"
        )
        target = StorageTarget(name=f"Reaper storage {unique}", kind=StorageKind.LOCAL)
        session.add_all([organization, target])
        session.flush()
        plan = BackupPlan(
            name="Reaper plan",
            slug="reaper-plan",
            organization_id=organization.id,
            storage_target_id=target.id,
        )
        session.add(plan)
        session.flush()
        return plan.id


def make_snapshot(plan_id: int, status: RunStatus) -> int:
    with session_scope() as session:
        snapshot = Snapshot(
            plan_id=plan_id,
            key_prefix="reaper-org/reaper-plan/2026-07-27_1712-1",
            status=status,
            started_at=datetime(2026, 7, 27, 17, 12, tzinfo=UTC),
        )
        session.add(snapshot)
        session.flush()
        return snapshot.id


def test_running_snapshots_are_failed_on_startup(plan_id: int):
    snapshot_id = make_snapshot(plan_id, RunStatus.RUNNING)

    assert reap_interrupted_runs() >= 1

    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        assert snapshot.status == RunStatus.FAILED
        assert snapshot.finished_at is not None
        assert "Interrupted" in snapshot.error


def test_pending_snapshots_are_failed_too(plan_id: int):
    snapshot_id = make_snapshot(plan_id, RunStatus.PENDING)
    reap_interrupted_runs()
    with session_scope() as session:
        assert session.get(Snapshot, snapshot_id).status == RunStatus.FAILED


def test_the_interruption_is_written_to_the_run_log(plan_id: int):
    snapshot_id = make_snapshot(plan_id, RunStatus.RUNNING)
    reap_interrupted_runs()
    with session_scope() as session:
        messages = [
            line.message
            for line in session.query(LogLine).filter(LogLine.snapshot_id == snapshot_id)
        ]
    assert any("interrupted" in message.lower() for message in messages)


def test_finished_snapshots_are_left_alone(plan_id: int):
    done = make_snapshot(plan_id, RunStatus.SUCCESS)
    cancelled = make_snapshot(plan_id, RunStatus.CANCELLED)

    reap_interrupted_runs()

    with session_scope() as session:
        assert session.get(Snapshot, done).status == RunStatus.SUCCESS
        assert session.get(Snapshot, done).error is None
        assert session.get(Snapshot, cancelled).status == RunStatus.CANCELLED


def test_reaping_is_idempotent(plan_id: int):
    make_snapshot(plan_id, RunStatus.RUNNING)
    assert reap_interrupted_runs() >= 1
    assert reap_interrupted_runs() == 0


def test_percent_complete_is_safe_before_the_total_is_known(plan_id: int):
    snapshot_id = make_snapshot(plan_id, RunStatus.RUNNING)
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        assert snapshot.percent_complete == 0  # no division by zero
        snapshot.total_items = 31
        snapshot.item_count = 12
        assert snapshot.percent_complete == 39
        snapshot.item_count = 40  # more than expected; never exceeds 100
        assert snapshot.percent_complete == 100
