"""A first backup of a whole organization can run for days.

Two things have to hold for that to be survivable: the next night's schedule
must not start a second copy of the same work, and an interrupted run must
be resumable rather than starting from nothing. A plan that can never finish
is worse than no plan at all.
"""

from __future__ import annotations

import pytest
from conftest import ITEM_ID, FakePortal

from agobackup.backup.runner import (
    PlanAlreadyRunning,
    active_snapshot_id,
    reap_interrupted_runs,
    run_plan,
)
from agobackup.db import session_scope
from agobackup.models import ItemStatus, RunStatus, Snapshot, SnapshotItem


def snapshot_items(snapshot_id: int) -> dict[str, SnapshotItem]:
    with session_scope() as session:
        items = (
            session.execute(
                SnapshotItem.__table__.select().where(SnapshotItem.snapshot_id == snapshot_id)
            )
            .mappings()
            .all()
        )
        return {row["item_id"]: row for row in items}


# ----------------------------------------------------------------------
# Overlap
# ----------------------------------------------------------------------


def test_a_second_run_is_refused_while_one_is_in_flight(portal: FakePortal, plan: int):
    """The exact case: nightly schedule fires while the first run is still going."""
    from datetime import UTC, datetime

    from agobackup.backup.runner import _create_snapshot_row

    in_flight = _create_snapshot_row(plan, datetime.now(UTC), "manual")

    with pytest.raises(PlanAlreadyRunning) as excinfo:
        run_plan(plan, trigger="schedule")

    assert excinfo.value.snapshot_id == in_flight

    with session_scope() as session:
        # No second snapshot was created.
        count = session.query(Snapshot).filter(Snapshot.plan_id == plan).count()
    assert count == 1


def test_the_skip_is_recorded_where_someone_will_see_it(portal: FakePortal, plan: int):
    """A silently missing nightly run is indistinguishable from a broken one."""
    from datetime import UTC, datetime

    from agobackup.backup.runner import _create_snapshot_row
    from agobackup.models import LogLine

    in_flight = _create_snapshot_row(plan, datetime.now(UTC), "manual")
    with pytest.raises(PlanAlreadyRunning):
        run_plan(plan, trigger="schedule")

    with session_scope() as session:
        messages = [
            line.message
            for line in session.query(LogLine).filter(LogLine.snapshot_id == in_flight)
        ]
    assert any("still going, so it was skipped" in message for message in messages)
    assert any("Nothing was missed" in message for message in messages)


def test_active_snapshot_id_is_none_once_the_run_finishes(portal: FakePortal, plan: int):
    run_plan(plan, trigger="test")
    assert active_snapshot_id(plan) is None


# ----------------------------------------------------------------------
# Resuming
# ----------------------------------------------------------------------


def test_an_interrupted_run_is_resumed_not_restarted(portal: FakePortal, plan: int):
    """The multi-day first backup case.

    Run 1 is killed part-way. Run 2 must reuse what run 1 already captured
    instead of downloading it all again — otherwise a backup longer than the
    gap between restarts can never complete.
    """
    first = run_plan(plan, trigger="test")

    # Pretend that run died mid-flight, as a container restart would leave it.
    with session_scope() as session:
        snapshot = session.get(Snapshot, first)
        snapshot.status = RunStatus.RUNNING
    reap_interrupted_runs()
    with session_scope() as session:
        assert session.get(Snapshot, first).status == RunStatus.FAILED

    exports_after_first = portal.export_calls

    second = run_plan(plan, trigger="test")

    items = snapshot_items(second)
    assert items[ITEM_ID]["status"] == ItemStatus.REUSED
    # The layer was not exported a second time.
    assert portal.export_calls == exports_after_first


def test_resumed_items_keep_their_checksums_and_counts(portal: FakePortal, plan: int):
    """A reused item must still be verifiable, not a hole in the manifest."""
    first = run_plan(plan, trigger="test")
    with session_scope() as session:
        session.get(Snapshot, first).status = RunStatus.RUNNING
    reap_interrupted_runs()

    second = run_plan(plan, trigger="test")

    original = snapshot_items(first)[ITEM_ID]
    resumed = snapshot_items(second)[ITEM_ID]
    assert resumed["data_sha256"] == original["data_sha256"]
    assert resumed["feature_count"] == original["feature_count"]
    assert resumed["data_bytes"] == original["data_bytes"]
    assert resumed["data_key"] != original["data_key"]  # its own copy in the new snapshot


def test_the_run_log_explains_what_is_being_reused(portal: FakePortal, plan: int):
    from agobackup.models import LogLine

    first = run_plan(plan, trigger="test")
    with session_scope() as session:
        session.get(Snapshot, first).status = RunStatus.RUNNING
    reap_interrupted_runs()

    second = run_plan(plan, trigger="test")

    with session_scope() as session:
        messages = [
            line.message for line in session.query(LogLine).filter(LogLine.snapshot_id == second)
        ]
    assert any("captured by an earlier run" in message for message in messages)


def test_failed_items_are_retried_not_treated_as_done(portal: FakePortal, plan: int):
    """Resuming must not inherit failures — those are exactly what to retry."""
    first = run_plan(plan, trigger="test")
    with session_scope() as session:
        item = (
            session.query(SnapshotItem)
            .filter(SnapshotItem.snapshot_id == first, SnapshotItem.item_id == ITEM_ID)
            .one()
        )
        item.status = ItemStatus.FAILED
        session.get(Snapshot, first).status = RunStatus.RUNNING
    reap_interrupted_runs()

    exports_before = portal.export_calls
    second = run_plan(plan, trigger="test")

    assert snapshot_items(second)[ITEM_ID]["status"] == ItemStatus.OK
    assert portal.export_calls == exports_before + 1  # actually re-fetched
