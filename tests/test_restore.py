"""Restore is the destructive half of the tool.

Three things are load-bearing and tested here: a dry run must change
absolutely nothing, the least-destructive available mode must be the one
pre-selected, and the fact that ArcGIS Online cannot reuse an item ID must
be stated before somebody presses the button rather than discovered after.
"""

from __future__ import annotations

import json
import zipfile
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import ITEM_ID, WEBMAP_ID, FakePortal  # noqa: F401

from agobackup.backup import restorer
from agobackup.backup.runner import run_plan
from agobackup.db import session_scope
from agobackup.models import RestoreJob, RestoreMode, RunStatus

NEW_ITEM_ID = "n" * 32
OLD_SERVICE_URL = "https://services.arcgis.com/org123/arcgis/rest/services/Hydrants/FeatureServer"
NEW_SERVICE_URL = (
    "https://services.arcgis.com/org123/arcgis/rest/services/Hydrants_restored/FeatureServer"
)


class RestorePortal(FakePortal):
    """The backup portal, plus the endpoints a restore needs."""

    def __init__(self, *, live_items: set[str] | None = None) -> None:
        super().__init__()
        self.live_items = {ITEM_ID, WEBMAP_ID} if live_items is None else live_items
        self.writes: list[str] = []
        self.uploaded: list[str] = []
        #: Set to simulate somebody having edited the live web map since the
        #: backup, the case a definition restore actually exists for.
        self.live_webmap: dict | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path

        if self.live_webmap is not None and path.endswith(f"/items/{WEBMAP_ID}/data"):
            return httpx.Response(200, json=self.live_webmap)

        # A missing item must 404 the way the portal really does: an error
        # body under HTTP 200.
        for missing in ({ITEM_ID, WEBMAP_ID} - self.live_items):
            if path.endswith(f"/items/{missing}") or f"/items/{missing}/" in path:
                return httpx.Response(
                    200, json={"error": {"code": 400, "message": "Item does not exist"}}
                )

        if path.endswith("/overwrite"):
            self.writes.append(path)
            return httpx.Response(200, json={"success": True})
        if path.endswith("/addItem"):
            self.uploaded.append(path)
            return httpx.Response(200, json={"success": True, "id": NEW_ITEM_ID})
        if path.endswith("/publish"):
            self.writes.append(path)
            return httpx.Response(200, json={"services": [{"serviceItemId": NEW_ITEM_ID}]})
        if path.endswith(f"/items/{WEBMAP_ID}/update"):
            self.writes.append(path)
            # A real portal serves back what you just wrote. Remembering it
            # is what makes "run the rewire twice" a meaningful test.
            self.live_webmap = json.loads(parse_qs(request.content.decode())["text"][0])
            return httpx.Response(200, json={"success": True, "id": WEBMAP_ID})
        if path.endswith(f"/items/{NEW_ITEM_ID}/delete"):
            return httpx.Response(200, json={"success": True})
        if path.endswith(f"/items/{NEW_ITEM_ID}"):
            return httpx.Response(
                200,
                json={
                    "id": NEW_ITEM_ID,
                    "title": "Hydrants (restored)",
                    "type": "Feature Service",
                    "owner": "svc_backup",
                    "url": NEW_SERVICE_URL,
                    "typeKeywords": ["Hosted Service"],
                },
            )

        return super().__call__(request)


@pytest.fixture
def restore_portal(monkeypatch) -> RestorePortal:
    from agobackup.agol.client import AgolClient
    from agobackup.backup import runner

    fake = RestorePortal()

    def factory(*args, **kwargs):
        kwargs.pop("client", None)
        kwargs["min_interval"] = 0
        kwargs["max_retries"] = 0
        return AgolClient(
            *args, client=httpx.Client(transport=httpx.MockTransport(fake)), **kwargs
        )

    monkeypatch.setattr(runner, "AgolClient", factory)
    monkeypatch.setattr(restorer, "AgolClient", factory)
    return fake


@pytest.fixture
def backed_up(restore_portal: RestorePortal, plan: int) -> tuple[int, RestorePortal]:
    """A completed backup, with ArcGIS still matching what was captured."""
    return run_plan(plan, trigger="test"), restore_portal


def break_live_webmap(portal: RestorePortal) -> None:
    """Pretend somebody wrecked the live web map after the backup ran.

    That's the situation a definition restore exists to undo.
    """
    portal.live_webmap = {"operationalLayers": [], "note": "someone deleted the layers"}


def run_restore(snapshot_id: int, item_id: str, mode: RestoreMode, *, dry_run: bool) -> RestoreJob:
    job_id = restorer.create_job(snapshot_id, item_id, mode, dry_run=dry_run)
    restorer.run_job(job_id)
    with session_scope() as session:
        job = session.get(RestoreJob, job_id)
        session.expunge_all()
        return job


# ----------------------------------------------------------------------
# Preflight: what are we about to do?
# ----------------------------------------------------------------------


def test_in_place_restore_is_the_recommended_option(backed_up):
    """The only mode that doesn't break every map pointing at the layer."""
    snapshot_id, _ = backed_up
    pre = restorer.preflight(snapshot_id, ITEM_ID)

    recommended = [option for option in pre.modes if option.recommended]
    assert len(recommended) == 1
    assert recommended[0].mode == RestoreMode.OVERWRITE
    assert recommended[0].available


def test_new_item_mode_warns_that_ids_cannot_be_reused(backed_up):
    snapshot_id, _ = backed_up
    pre = restorer.preflight(snapshot_id, ITEM_ID)

    option = restorer.available_mode(pre, RestoreMode.NEW_ITEM)
    warnings = " ".join(option.warnings).lower()
    assert "new id" in warnings
    assert "still point" in warnings


def test_overwrite_is_unavailable_when_the_item_is_gone(restore_portal, plan: int, monkeypatch):
    """A deleted layer can only come back as a new item, so say so up front."""
    snapshot_id = run_plan(plan, trigger="test")
    restore_portal.live_items = set()  # somebody deleted it

    pre = restorer.preflight(snapshot_id, ITEM_ID)

    overwrite = restorer.available_mode(pre, RestoreMode.OVERWRITE)
    new_item = restorer.available_mode(pre, RestoreMode.NEW_ITEM)
    assert not overwrite.available
    assert "no longer exists" in overwrite.unavailable_reason
    assert new_item.available and new_item.recommended
    assert any("no longer in ArcGIS Online" in note for note in pre.notes)


def test_definition_restore_is_offered_for_web_maps_not_layers(backed_up):
    snapshot_id, _ = backed_up

    webmap = restorer.preflight(snapshot_id, WEBMAP_ID)
    assert restorer.available_mode(webmap, RestoreMode.DEFINITION).available
    assert restorer.available_mode(webmap, RestoreMode.DEFINITION).recommended

    layer = restorer.preflight(snapshot_id, ITEM_ID)
    assert not restorer.available_mode(layer, RestoreMode.DEFINITION).available


# ----------------------------------------------------------------------
# Dry runs change nothing
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "item_id,mode",
    [
        (ITEM_ID, RestoreMode.OVERWRITE),
        (ITEM_ID, RestoreMode.NEW_ITEM),
        (WEBMAP_ID, RestoreMode.DEFINITION),
    ],
)
def test_a_dry_run_writes_nothing_to_arcgis(backed_up, item_id: str, mode: RestoreMode):
    snapshot_id, portal = backed_up
    if mode is RestoreMode.DEFINITION:
        break_live_webmap(portal)  # otherwise there's nothing to restore

    job = run_restore(snapshot_id, item_id, mode, dry_run=True)

    assert job.status == RunStatus.SUCCESS
    assert portal.writes == []
    assert portal.uploaded == []
    assert "Nothing was changed" in job.log


def test_a_dry_run_explains_what_would_happen(backed_up):
    snapshot_id, _ = backed_up
    job = run_restore(snapshot_id, ITEM_ID, RestoreMode.OVERWRITE, dry_run=True)
    assert "Would replace the contents" in job.log
    assert "keeps its ID and service URL" in job.log or "keep its ID" in job.log


# ----------------------------------------------------------------------
# Real restores
# ----------------------------------------------------------------------


def test_in_place_restore_keeps_the_item_id(backed_up):
    snapshot_id, portal = backed_up

    job = run_restore(snapshot_id, ITEM_ID, RestoreMode.OVERWRITE, dry_run=False)

    assert job.status == RunStatus.SUCCESS
    assert job.target_item_id == ITEM_ID  # the whole point
    assert any(path.endswith("/overwrite") for path in portal.writes)


def test_new_item_restore_reports_the_new_id_and_what_it_breaks(backed_up):
    snapshot_id, portal = backed_up

    job = run_restore(snapshot_id, ITEM_ID, RestoreMode.NEW_ITEM, dry_run=False)

    assert job.status == RunStatus.SUCCESS
    assert job.target_item_id == NEW_ITEM_ID
    assert job.target_item_id != ITEM_ID
    assert portal.uploaded
    assert "referenced the original" in job.log


def test_definition_restore_pushes_the_saved_configuration(backed_up):
    snapshot_id, portal = backed_up
    break_live_webmap(portal)

    job = run_restore(snapshot_id, WEBMAP_ID, RestoreMode.DEFINITION, dry_run=False)

    assert job.status == RunStatus.SUCCESS
    assert any(path.endswith(f"/items/{WEBMAP_ID}/update") for path in portal.writes)


def test_an_identical_definition_is_left_alone(backed_up):
    """Don't churn an item when the backup matches what's already live."""
    snapshot_id, portal = backed_up

    job = run_restore(snapshot_id, WEBMAP_ID, RestoreMode.DEFINITION, dry_run=False)

    assert "identical" in job.log
    assert portal.writes == []


# ----------------------------------------------------------------------
# Failure handling
# ----------------------------------------------------------------------


def test_a_failed_restore_is_recorded_not_raised(backed_up, monkeypatch):
    snapshot_id, _ = backed_up

    def explode(*args, **kwargs):
        raise RuntimeError("portal said no")

    monkeypatch.setattr(restorer, "overwrite_service", explode)
    job = run_restore(snapshot_id, ITEM_ID, RestoreMode.OVERWRITE, dry_run=False)

    assert job.status == RunStatus.FAILED
    assert "portal said no" in job.error
    assert "Failed" in job.log


def test_restoring_an_item_that_is_not_in_the_backup_fails_cleanly(backed_up):
    snapshot_id, _ = backed_up
    with pytest.raises(ValueError, match="isn't in that backup"):
        restorer.preflight(snapshot_id, "z" * 32)


def test_an_unavailable_mode_is_refused_server_side(backed_up):
    """A disabled radio button is a suggestion, not a constraint.

    This endpoint writes to somebody's live GIS, so it re-checks rather than
    trusting whatever the browser posted.
    """
    from fastapi.testclient import TestClient

    from agobackup.config import get_settings
    from agobackup.main import app

    snapshot_id, portal = backed_up
    settings = get_settings()
    with session_scope() as session:
        jobs_before = session.query(RestoreJob).count()

    with TestClient(app) as client:
        client.post(
            "/login",
            data={"username": settings.admin_username, "password": settings.admin_password},
        )
        # A web map has no feature data, so it can't be overwritten in place.
        response = client.post(
            f"/snapshots/{snapshot_id}/items/{WEBMAP_ID}/restore",
            data={"mode": "overwrite", "dry_run": "on"},
            follow_redirects=True,
        )

    # Jinja escapes the apostrophe in "isn't", so match the safe part.
    assert "available for this item" in response.text
    assert portal.writes == []
    with session_scope() as session:
        # Nothing was even queued, let alone executed.
        assert session.query(RestoreJob).count() == jobs_before


# ----------------------------------------------------------------------
# Rewiring references after a new-item restore
# ----------------------------------------------------------------------


def test_finding_what_referenced_a_restored_item(backed_up):
    """Read from the backup, not from ArcGIS, because the list is free that way."""
    snapshot_id, portal = backed_up
    calls_before = len(portal.writes)

    hits = restorer.find_references(snapshot_id, ITEM_ID)

    assert [hit.item_id for hit in hits] == [WEBMAP_ID]
    # The web map mentions the layer by item id and by service URL.
    assert hits[0].occurrences >= 2
    assert len(portal.writes) == calls_before


def test_an_item_nothing_references_reports_nothing(backed_up):
    snapshot_id, _ = backed_up
    assert restorer.find_references(snapshot_id, WEBMAP_ID) == []


def test_rewire_dry_run_changes_nothing(backed_up):
    snapshot_id, portal = backed_up
    job_id = restorer.create_job(
        snapshot_id, ITEM_ID, RestoreMode.REWIRE, dry_run=True, target_item_id=NEW_ITEM_ID
    )
    restorer.run_job(job_id)

    with session_scope() as session:
        job = session.get(RestoreJob, job_id)
        assert job.status == RunStatus.SUCCESS
        assert "would update" in job.log.lower()
        assert "Nothing was changed" in job.log
    assert portal.writes == []


def test_rewire_updates_both_the_item_id_and_the_service_url(backed_up):
    """A web map that only had its itemId swapped still points at the dead
    service, because the URL is stored separately and has to move too."""
    snapshot_id, portal = backed_up

    job_id = restorer.create_job(
        snapshot_id, ITEM_ID, RestoreMode.REWIRE, dry_run=False, target_item_id=NEW_ITEM_ID
    )
    restorer.run_job(job_id)

    assert portal.live_webmap is not None, "the web map was never updated"
    layer = portal.live_webmap["operationalLayers"][0]
    assert layer["itemId"] == NEW_ITEM_ID
    assert "Hydrants_restored" in layer["url"]
    assert ITEM_ID not in json.dumps(portal.live_webmap)


def test_rewire_reports_what_it_changed(backed_up):
    snapshot_id, _ = backed_up
    job_id = restorer.create_job(
        snapshot_id, ITEM_ID, RestoreMode.REWIRE, dry_run=False, target_item_id=NEW_ITEM_ID
    )
    restorer.run_job(job_id)

    with session_scope() as session:
        job = session.get(RestoreJob, job_id)
        assert job.status == RunStatus.SUCCESS
        assert "Utilities Map" in job.log
        assert "Updated 1 item" in job.log
        assert job.target_item_id == NEW_ITEM_ID


def test_rewire_leaves_alone_what_already_points_at_the_copy(backed_up):
    """Running it twice must be safe and must not churn items pointlessly."""
    snapshot_id, portal = backed_up
    for _ in range(2):
        job_id = restorer.create_job(
            snapshot_id, ITEM_ID, RestoreMode.REWIRE, dry_run=False, target_item_id=NEW_ITEM_ID
        )
        restorer.run_job(job_id)

    with session_scope() as session:
        job = session.query(RestoreJob).order_by(RestoreJob.id.desc()).first()
    # Second pass: the live map already points at the copy, so nothing to do.
    assert "already points at the copy" in job.log
    assert "Updated 0 item" in job.log
    updates = [path for path in portal.writes if path.endswith(f"{WEBMAP_ID}/update")]
    assert len(updates) == 1  # written once, not once per run


def test_a_new_item_restore_says_what_still_points_at_the_original(backed_up):
    snapshot_id, _ = backed_up
    job = run_restore(snapshot_id, ITEM_ID, RestoreMode.NEW_ITEM, dry_run=False)
    assert "Utilities Map" in job.log
    assert "Point other items at this copy" in job.log


def test_rewire_without_a_target_fails_clearly(backed_up):
    snapshot_id, _ = backed_up
    job_id = restorer.create_job(snapshot_id, ITEM_ID, RestoreMode.REWIRE, dry_run=True)
    restorer.run_job(job_id)
    with session_scope() as session:
        job = session.get(RestoreJob, job_id)
    assert job.status == RunStatus.FAILED
    assert "No replacement item" in job.error


# ----------------------------------------------------------------------
# Download
# ----------------------------------------------------------------------


def test_the_stored_geodatabase_is_a_real_zip(backed_up, tmp_path):
    """Download hands back something ArcGIS Pro can actually open."""
    from agobackup.models import Snapshot, SnapshotItem
    from agobackup.storage import build_backend

    snapshot_id, _ = backed_up
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        backend = build_backend(snapshot.plan.storage_target)
        item = (
            session.query(SnapshotItem)
            .filter(SnapshotItem.snapshot_id == snapshot_id, SnapshotItem.item_id == ITEM_ID)
            .one()
        )
        key = item.data_key

    downloaded = tmp_path / "out.gdb.zip"
    downloaded.write_bytes(b"".join(backend.open_stream(key)))
    assert zipfile.is_zipfile(downloaded)


def test_the_stored_web_map_json_is_readable(backed_up):
    from agobackup.models import Snapshot
    from agobackup.storage import build_backend

    snapshot_id, _ = backed_up
    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        backend = build_backend(snapshot.plan.storage_target)
        prefix = snapshot.key_prefix

    raw = b"".join(backend.open_stream(f"{prefix}/items/{WEBMAP_ID}/data.json"))
    document = json.loads(raw)
    assert document["operationalLayers"][0]["itemId"] == ITEM_ID
