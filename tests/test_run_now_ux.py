"""Pressing Run now should show you the run.

Landing on a list of backups and having to find the one you just started is
the sort of thing that reads as "nothing happened".
"""

from __future__ import annotations

import pytest
from conftest import FakePortal  # noqa: F401
from fastapi.testclient import TestClient

from agobackup.backup.runner import PlanAlreadyRunning, claim, start_plan
from agobackup.db import session_scope
from agobackup.models import RunStatus, Snapshot


@pytest.fixture
def client():
    from agobackup.config import get_settings
    from agobackup.main import app

    settings = get_settings()
    with TestClient(app) as test_client:
        test_client.post(
            "/login",
            data={"username": settings.admin_username, "password": settings.admin_password},
        )
        yield test_client


def test_run_now_lands_on_the_running_backup(client: TestClient, portal, plan: int):
    response = client.post(f"/plans/{plan}/run", follow_redirects=False)

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/snapshots/"), f"went to {location} instead of the run"

    snapshot_id = int(location.rsplit("/", 1)[1])
    with session_scope() as session:
        assert session.get(Snapshot, snapshot_id) is not None


def test_starting_returns_the_id_before_the_work_is_done(portal, plan: int):
    """The row has to exist synchronously or there's nothing to link to."""
    snapshot_id = start_plan(plan, trigger="manual")

    with session_scope() as session:
        snapshot = session.get(Snapshot, snapshot_id)
        assert snapshot is not None
        assert snapshot.plan_id == plan


def test_run_now_while_one_is_going_sends_you_to_that_one(client: TestClient, portal, plan: int):
    existing, _ = claim(plan, "manual")

    response = client.post(f"/plans/{plan}/run", follow_redirects=False)

    assert response.headers["location"] == f"/snapshots/{existing}"
    with session_scope() as session:
        count = session.query(Snapshot).filter(Snapshot.plan_id == plan).count()
    assert count == 1  # no second run was started


def test_claim_refuses_a_second_run(portal, plan: int):
    claim(plan, "manual")
    with pytest.raises(PlanAlreadyRunning):
        claim(plan, "schedule")


def test_the_live_region_reports_items_as_they_land(client: TestClient, portal, plan: int):
    """The counters and item list must move during a run, not sit at zero."""
    from agobackup.backup.runner import run_plan

    snapshot_id = run_plan(plan, trigger="test")

    body = client.get(f"/snapshots/{snapshot_id}/live").text
    assert "Hydrants" in body  # the item table is in the polled region
    assert "Items captured" in body  # so are the totals


def test_the_page_stops_polling_once_the_run_ends(client: TestClient, portal, plan: int):
    """A finished run shouldn't keep the browser asking forever."""
    from agobackup.backup.runner import run_plan

    snapshot_id = run_plan(plan, trigger="test")

    response = client.get(f"/snapshots/{snapshot_id}/live")

    # HX-Refresh makes htmx reload the page once; the reloaded page has no
    # poller on it because the run is no longer running.
    assert response.headers.get("HX-Refresh") == "true"

    page = client.get(f"/snapshots/{snapshot_id}").text
    assert "/live" not in page


def test_a_running_page_does_poll(client: TestClient, plan: int):
    snapshot_id, _ = claim(plan, "manual")

    page = client.get(f"/snapshots/{snapshot_id}").text

    assert f"/snapshots/{snapshot_id}/live" in page
    with session_scope() as session:
        assert session.get(Snapshot, snapshot_id).status == RunStatus.RUNNING
