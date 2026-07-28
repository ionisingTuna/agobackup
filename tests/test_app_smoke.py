"""End-to-end smoke test: the app boots, auth works, pages render."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client():
    from agobackup.main import app

    with TestClient(app) as test_client:
        yield test_client


def sign_in(client: TestClient) -> None:
    from agobackup.config import get_settings

    settings = get_settings()
    response = client.post(
        "/login",
        data={"username": settings.admin_username, "password": settings.admin_password},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_health_endpoint(client: TestClient):
    assert client.get("/health").json() == {"status": "ok"}


def test_anonymous_requests_redirect_to_login(client: TestClient):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_bad_credentials_are_rejected(client: TestClient):
    response = client.post(
        "/login", data={"username": "admin", "password": "wrong"}, follow_redirects=True
    )
    assert "Incorrect username or password" in response.text


def test_pages_render_after_sign_in(client: TestClient):
    sign_in(client)
    for path in (
        "/",
        "/plans",
        "/snapshots",
        "/restores",
        "/organizations",
        "/storage",
        "/plans/new",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "agobackup" in response.text


def test_somewhere_to_put_backups_exists_without_configuring_anything():
    """Nobody should have to set up storage before their first backup.

    Deliberately not asserting on the name "Local backups": first-run setup
    only fires when the table is empty, so in a shared test database whether
    that particular row exists depends on which test file ran first. What
    matters is the guarantee — a usable target exists, and running setup
    again does not quietly add a second one.
    """
    from sqlalchemy import select

    from agobackup.db import session_scope
    from agobackup.main import bootstrap
    from agobackup.models import StorageTarget

    bootstrap()
    with session_scope() as session:
        before = len(list(session.execute(select(StorageTarget)).scalars().all()))
    assert before >= 1

    bootstrap()
    with session_scope() as session:
        after = len(list(session.execute(select(StorageTarget)).scalars().all()))
    assert after == before


def test_the_storage_page_lists_what_is_configured(client: TestClient):
    from sqlalchemy import select

    from agobackup.db import session_scope
    from agobackup.models import StorageTarget

    sign_in(client)
    with session_scope() as session:
        names = [target.name for target in session.execute(select(StorageTarget)).scalars()]

    body = client.get("/storage").text
    assert names
    for name in names:
        assert name in body


def test_schedule_preview_speaks_english(client: TestClient):
    sign_in(client)
    weekly = client.post(
        "/plans/preview-schedule",
        data={
            "frequency": "weekly",
            "time_of_day": "03:30",
            "weekday": "fri",
            "timezone_name": "America/Los_Angeles",
        },
    )
    assert "Every Friday at 03:30." in weekly.text
    assert "Next run" in weekly.text

    manual = client.post("/plans/preview-schedule", data={"frequency": "manual"})
    assert "Run now" in manual.text


def test_plan_form_shows_no_cron_by_default(client: TestClient):
    """Cron is an implementation detail; it must not greet a new user."""
    sign_in(client)
    body = client.get("/plans/new").text
    visible = body.split('id="field-custom-cron"')[0]
    assert "Cron expression" not in visible
    assert "0 2 * * *" not in visible
    assert "How often" in visible
    assert "Every day" in visible


def test_selection_choices_needs_an_organization(client: TestClient):
    sign_in(client)
    body = client.get("/plans/choices", params={"selection_mode": "folder"}).text
    assert "Choose an organization first" in body


def test_selection_choices_for_all_asks_for_nothing(client: TestClient):
    sign_in(client)
    body = client.get("/plans/choices", params={"selection_mode": "all"}).text
    assert "Nothing else to choose" in body
    assert "<select" not in body


def test_unknown_page_renders_404(client: TestClient):
    sign_in(client)
    response = client.get("/nope", headers={"accept": "text/html"})
    assert response.status_code == 404
    assert "Not found" in response.text  # rendered page, not a bare JSON error
