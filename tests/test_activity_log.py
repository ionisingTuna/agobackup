"""The record has to outlive the thing it describes.

This exists because of a real question with a bad answer. A backup was run by
hand at 14:18 and the schedule ran at 14:30; by evening the 14:18 one was
gone. Retention had removed it correctly, since both landed in the same
daily bucket, but the only proof was one line inside the *other* run's log, and
that line would vanish the moment that run aged out too. "Where did my backup
go?" must never again be answered by reading a database by hand.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from conftest import FakePortal  # noqa: F401
from fastapi.testclient import TestClient

from agobackup import events
from agobackup.backup.retention import RetentionPolicy
from agobackup.backup.runner import (
    apply_retention,
    delete_snapshot,
    delete_unsuccessful_snapshots,
    run_plan,
)
from agobackup.db import session_scope
from agobackup.models import BackupPlan, EventKind, RunStatus, Snapshot, StorageTarget
from agobackup.storage import build_backend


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


def events_for(snapshot_id: int, kind: EventKind | None = None):
    with session_scope() as session:
        rows = events.recent(limit=1000, session=session)
        session.expunge_all()
    return [
        event
        for event in rows
        if event.snapshot_id == snapshot_id and (kind is None or event.kind == kind)
    ]


def backend_for(plan_id: int):
    with session_scope() as session:
        return build_backend(session.query(StorageTarget).first())


def set_policy(plan_id: int, policy: RetentionPolicy) -> None:
    with session_scope() as session:
        plan = session.get(BackupPlan, plan_id)
        plan.keep_last = policy.keep_last
        plan.keep_daily = policy.keep_daily
        plan.keep_weekly = policy.keep_weekly
        plan.keep_monthly = policy.keep_monthly
        plan.keep_yearly = policy.keep_yearly


# ----------------------------------------------------------------------
# Recording
# ----------------------------------------------------------------------


def test_a_run_records_its_start_and_finish(portal, plan: int):
    snapshot_id = run_plan(plan, trigger="manual")

    kinds = [event.kind for event in events_for(snapshot_id)]
    assert EventKind.SNAPSHOT_STARTED in kinds
    assert EventKind.SNAPSHOT_FINISHED in kinds


def test_a_manual_run_is_attributed_to_you(portal, plan: int):
    snapshot_id = run_plan(plan, trigger="manual")
    started = events_for(snapshot_id, EventKind.SNAPSHOT_STARTED)[0]

    assert started.actor == events.ACTOR_YOU
    assert "by hand" in started.summary


def test_a_scheduled_run_is_attributed_to_the_schedule(portal, plan: int):
    snapshot_id = run_plan(plan, trigger="schedule")
    started = events_for(snapshot_id, EventKind.SNAPSHOT_STARTED)[0]

    assert started.actor == events.ACTOR_SCHEDULE


def test_the_finish_event_carries_the_counts(portal, plan: int):
    snapshot_id = run_plan(plan, trigger="manual")
    finished = events_for(snapshot_id, EventKind.SNAPSHOT_FINISHED)[0]

    assert "item(s)" in finished.summary
    assert finished.snapshot_key, "without the key a deleted backup can't be hunted for"


# ----------------------------------------------------------------------
# Surviving the deletion
# ----------------------------------------------------------------------


def test_deleting_a_backup_leaves_a_record_behind(portal, plan: int):
    snapshot_id = run_plan(plan, trigger="manual")

    delete_snapshot(snapshot_id)

    with session_scope() as session:
        assert session.get(Snapshot, snapshot_id) is None
    deleted = events_for(snapshot_id, EventKind.SNAPSHOT_DELETED)
    assert len(deleted) == 1
    assert deleted[0].actor == events.ACTOR_YOU


def test_the_record_still_names_the_backup_after_it_is_gone(portal, plan: int):
    """Denormalised on purpose: nothing to join to once the row is deleted."""
    snapshot_id = run_plan(plan, trigger="manual")
    with session_scope() as session:
        expected_key = session.get(Snapshot, snapshot_id).key_prefix

    delete_snapshot(snapshot_id)

    record = events_for(snapshot_id, EventKind.SNAPSHOT_DELETED)[0]
    assert record.snapshot_key == expected_key
    assert record.plan_name == "Nightly"
    assert record.snapshot_label


def test_retention_says_which_backup_it_removed_and_why(portal, plan: int):
    """The exact case that started all this."""
    set_policy(plan, RetentionPolicy(keep_last=0, keep_daily=7))
    by_hand = run_plan(plan, trigger="manual")
    with session_scope() as session:
        # Nudge it earlier so the two runs are clearly ordered but still land
        # on the same calendar day, exactly as 14:18 and 14:30 did.
        session.get(Snapshot, by_hand).started_at = datetime.now(UTC) - timedelta(minutes=12)

    removed = apply_retention(plan, RetentionPolicy(keep_last=0, keep_daily=7), backend_for(plan))
    assert [entry.snapshot_id for entry in removed] == []  # only one backup exists yet

    nightly = run_plan(plan, trigger="schedule")
    assert nightly != by_hand

    record = events_for(by_hand, EventKind.SNAPSHOT_DELETED)
    assert record, "the backup vanished with no record of why"
    assert record[0].actor == events.ACTOR_RETENTION
    assert "same day" in record[0].summary


def test_failure_cleanup_says_it_was_cleanup(portal, plan: int):
    snapshot_id = run_plan(plan, trigger="manual")
    with session_scope() as session:
        session.get(Snapshot, snapshot_id).status = RunStatus.FAILED

    delete_unsuccessful_snapshots(plan)

    record = events_for(snapshot_id, EventKind.SNAPSHOT_DELETED)[0]
    assert record.actor == events.ACTOR_YOU
    assert "delete failed backups" in record.summary


def test_deleting_the_plan_records_what_went_with_it(client: TestClient, portal, plan: int):
    run_plan(plan, trigger="manual")

    client.post(f"/plans/{plan}/delete", follow_redirects=False)

    with session_scope() as session:
        rows = events.recent(limit=1000, session=session)
        session.expunge_all()
    plan_events = [e for e in rows if e.kind == EventKind.PLAN_DELETED and e.plan_id == plan]
    assert len(plan_events) == 1
    assert "backup(s)" in plan_events[0].summary


# ----------------------------------------------------------------------
# The page
# ----------------------------------------------------------------------


def test_the_activity_page_shows_a_deleted_backup(client: TestClient, portal, plan: int):
    snapshot_id = run_plan(plan, trigger="manual")
    with session_scope() as session:
        label = session.get(Snapshot, snapshot_id).started_at.strftime("%d %b %Y %H:%M")
    delete_snapshot(snapshot_id)

    body = client.get("/activity").text

    assert label in body
    assert "deleted" in body


def test_the_activity_page_can_be_filtered_by_plan(client: TestClient, portal, plan: int):
    run_plan(plan, trigger="manual")

    response = client.get(f"/activity?plan_id={plan}")

    assert response.status_code == 200
    assert "Nightly" in response.text


def test_the_activity_page_is_honest_about_when_it_starts(client: TestClient, portal, plan: int):
    run_plan(plan, trigger="manual")

    body = client.get("/activity").text

    assert "This log begins" in body


def test_the_backups_page_points_at_it(client: TestClient, plan: int):
    assert "/activity" in client.get("/snapshots").text


# ----------------------------------------------------------------------
# Retention preview
# ----------------------------------------------------------------------


def test_the_retention_preview_warns_about_same_day_runs(client: TestClient):
    response = client.post(
        "/plans/preview-retention",
        data={"retention_preset": "custom", "keep_last": 0, "keep_daily": 7},
    )

    assert response.status_code == 200
    assert "same day" in response.text


def test_the_retention_preview_is_quiet_when_the_policy_is_safe(client: TestClient):
    response = client.post("/plans/preview-retention", data={"retention_preset": "year"})

    assert "same day" not in response.text
    assert "3 most recent" in response.text
