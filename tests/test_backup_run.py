"""End-to-end backup run against a mocked ArcGIS portal.

This is the test that matters: it exercises inventory → item capture →
export → storage → manifest → database, and asserts the temporary export
item is cleaned up (leaving those behind quietly burns credits).

The fake portal and the plan it backs up live in conftest.py, shared with
the long-running-plan tests.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from conftest import EXPORT_ID, ITEM_ID, WEBMAP_ID, FakePortal

from agobackup.db import session_scope
from agobackup.models import ItemStatus, RunStatus, Snapshot, SnapshotItem


def test_full_backup_run(portal: FakePortal, plan: int, tmp_path: Path):
    from agobackup.backup.runner import run_plan

    snapshot_id = run_plan(plan, trigger="test")

    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        assert snapshot is not None
        assert snapshot.status == RunStatus.SUCCESS
        assert snapshot.item_count == 2
        assert snapshot.failed_count == 0
        items = {
            item.item_id: item
            for item in session.execute(
                SnapshotItem.__table__.select().where(SnapshotItem.snapshot_id == snapshot_id)
            ).all()
        }
        assert len(items) == 2

    repo = tmp_path / "repo"
    manifests = list(repo.rglob("manifest.json"))
    assert len(manifests) == 1

    manifest = json.loads(manifests[0].read_text())
    assert manifest["totals"]["items"] == 2
    assert manifest["totals"]["failed"] == 0

    hydrants = next(i for i in manifest["items"] if i["item_id"] == ITEM_ID)
    assert hydrants["method"] == "export"
    assert hydrants["data_sha256"]
    assert hydrants["feature_count"] == 1200

    webmap = next(i for i in manifest["items"] if i["item_id"] == WEBMAP_ID)
    assert webmap["method"] == "metadata-only"
    assert "item.json" in webmap["files"]
    assert "data.json" in webmap["files"]

    # The web map definition is on disk and readable without agobackup.
    definition = next(repo.rglob(f"items/{WEBMAP_ID}/data.json"))
    assert json.loads(definition.read_text())["operationalLayers"][0]["itemId"] == ITEM_ID

    # The exported geodatabase landed intact.
    archive = next(repo.rglob("data.gdb.zip"))
    assert zipfile.is_zipfile(archive)


def test_progress_is_recorded_as_the_run_goes(portal: FakePortal, plan: int):
    """A long run must show movement, not a frozen 0 until the very end."""
    from agobackup.backup.runner import run_plan
    from agobackup.models import LogLine

    snapshot_id = run_plan(plan, trigger="test")

    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        assert snapshot.total_items == 2  # known as soon as the selection resolves
        assert snapshot.item_count == 2
        assert snapshot.percent_complete == 100

        messages = [
            line.message
            for line in session.execute(
                LogLine.__table__.select().where(LogLine.snapshot_id == snapshot_id)
            ).all()
        ]

    # Every item reports as it completes, numbered against the total.
    progress = [message for message in messages if message.startswith("[")]
    assert len(progress) == 2
    assert progress[0].startswith("[1/2]")
    assert progress[1].startswith("[2/2]")
    assert any("Hydrants" in message for message in progress)


def test_temporary_export_item_is_deleted(portal: FakePortal, plan: int):
    """Left-behind export items silently consume file storage credits."""
    from agobackup.backup.runner import run_plan

    run_plan(plan, trigger="test")
    assert portal.deleted_export_items == [EXPORT_ID]
    assert portal.export_calls == 1


def test_second_run_reuses_unchanged_layer(portal: FakePortal, plan: int):
    from agobackup.backup.runner import run_plan

    run_plan(plan, trigger="test")
    second = run_plan(plan, trigger="test")

    with session_scope() as session:
        item = session.execute(
            SnapshotItem.__table__.select().where(
                SnapshotItem.snapshot_id == second, SnapshotItem.item_id == ITEM_ID
            )
        ).one()
        assert item.status == ItemStatus.REUSED

    # The layer was exported once, not twice.
    assert portal.export_calls == 1
