"""Deciding whether a layer changed.

This is the highest-stakes logic in the whole tool. Getting it wrong in the
"nothing changed" direction means quietly shipping a backup that doesn't
contain the data somebody edited — a failure they will only discover when
they need the backup, which is the worst possible moment.

The trap: **an ArcGIS item's `modified` timestamp does not move when
features are edited.** Verified against a real organization — four of eight
hosted layers had data edited months after their item timestamp last moved.
"""

from __future__ import annotations

from conftest import ITEM_ID, FakePortal  # noqa: F401

from agobackup.backup.runner import run_plan
from agobackup.db import session_scope
from agobackup.models import BackupPlan, ItemStatus, SnapshotItem


def keep_all(plan_id: int) -> None:
    with session_scope() as session:
        backup_plan = session.get(BackupPlan, plan_id)
        backup_plan.keep_daily = 0
        backup_plan.keep_weekly = 0
        backup_plan.keep_monthly = 0


def status_of(snapshot_id: int, item_id: str = ITEM_ID) -> ItemStatus:
    with session_scope() as session:
        return (
            session.query(SnapshotItem)
            .filter(SnapshotItem.snapshot_id == snapshot_id, SnapshotItem.item_id == item_id)
            .one()
            .status
        )


def test_editing_features_forces_a_fresh_export(portal: FakePortal, plan: int):
    """The bug this whole mechanism exists for.

    The item's `modified` timestamp is deliberately left alone here, exactly
    as ArcGIS Online leaves it alone when somebody edits features. If the
    second run reuses the old export, the backup silently loses the edits.
    """
    keep_all(plan)
    run_plan(plan, trigger="test")
    exports_after_first = portal.export_calls

    portal.last_edit_date = 1799999999999  # features edited; item untouched
    second = run_plan(plan, trigger="test")

    assert status_of(second) == ItemStatus.OK, "a data edit was mistaken for no change"
    assert portal.export_calls == exports_after_first + 1


def test_nothing_changing_still_reuses_the_export(portal: FakePortal, plan: int):
    """The optimisation has to actually work, or every run is a full run."""
    keep_all(plan)
    run_plan(plan, trigger="test")
    exports_after_first = portal.export_calls

    second = run_plan(plan, trigger="test")

    assert status_of(second) == ItemStatus.REUSED
    assert portal.export_calls == exports_after_first


def test_an_unknowable_edit_date_forces_a_fresh_export(portal: FakePortal, plan: int):
    """Fail safe. Re-exporting costs time; skipping wrongly costs the data."""
    keep_all(plan)
    run_plan(plan, trigger="test")
    exports_after_first = portal.export_calls

    portal.last_edit_date = None  # layer reports no editingInfo at all
    second = run_plan(plan, trigger="test")

    assert status_of(second) == ItemStatus.OK
    assert portal.export_calls == exports_after_first + 1


def test_the_fingerprint_is_recorded_for_the_next_run(portal: FakePortal, plan: int):
    keep_all(plan)
    run_plan(plan, trigger="test")
    second = run_plan(plan, trigger="test")

    with session_scope() as session:
        item = (
            session.query(SnapshotItem)
            .filter(SnapshotItem.snapshot_id == second, SnapshotItem.item_id == ITEM_ID)
            .one()
        )
    assert item.data_fingerprint
    assert "e1753600000000" in item.data_fingerprint  # the layer's edit date


def test_the_first_run_records_a_fingerprint_so_later_runs_can_skip(
    portal: FakePortal, plan: int
):
    """A run that doesn't write down what it saw leaves the next one blind."""
    first = run_plan(plan, trigger="test")

    with session_scope() as session:
        item = (
            session.query(SnapshotItem)
            .filter(SnapshotItem.snapshot_id == first, SnapshotItem.item_id == ITEM_ID)
            .one()
        )
    assert item.data_fingerprint is not None


def test_a_definition_change_alone_also_forces_a_fresh_export(portal: FakePortal, plan: int):
    """Schema and configuration edits do move the item timestamp, and the
    fingerprint includes it, so those are caught too."""
    keep_all(plan)
    run_plan(plan, trigger="test")
    exports_after_first = portal.export_calls

    from agobackup.backup import runner

    original = runner.data_fingerprint
    runner.data_fingerprint = lambda client, item: "m9999|e1753600000000|n1"
    try:
        second = run_plan(plan, trigger="test")
    finally:
        runner.data_fingerprint = original

    assert status_of(second) == ItemStatus.OK
    assert portal.export_calls == exports_after_first + 1
