"""The plan form must offer real choices, never a box to mistype a name into."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from agobackup.agol import orgdata
from agobackup.crypto import encrypt
from agobackup.db import init_db, session_scope
from agobackup.models import Organization


class FakePortal:
    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params

        if path.endswith("/generateToken"):
            return httpx.Response(200, json={"token": "T0KEN", "expires": 9999999999000})
        if path.endswith("/portals/self"):
            return httpx.Response(
                200, json={"id": "org123", "name": "Test Org", "user": {"role": "org_admin"}}
            )
        if path.endswith("/portals/self/users"):
            return httpx.Response(
                200,
                json={
                    "users": [
                        {"username": "gisadmin", "fullName": "Dana Ops", "role": "org_admin"},
                        {"username": "field.tech", "fullName": "Field Tech"},
                    ],
                    "nextStart": -1,
                },
            )
        if path.endswith("/community/groups"):
            return httpx.Response(
                200,
                json={
                    "results": [{"id": "g1", "title": "Public Works", "owner": "gisadmin"}],
                    "nextStart": -1,
                },
            )
        if path.endswith("/content/users/svc_backup"):
            return httpx.Response(
                200, json={"folders": [{"id": "f1", "title": "Utilities"}], "items": []}
            )
        if path.endswith("/sharing/rest/search"):
            if int(params.get("start", 1)) > 1:
                return httpx.Response(200, json={"results": [], "nextStart": -1})
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "a" * 32,
                            "title": "Hydrants",
                            "type": "Feature Service",
                            "owner": "gisadmin",
                            "tags": ["water", "assets"],
                        },
                        {
                            "id": "b" * 32,
                            "title": "Storm Drains",
                            "type": "Feature Service",
                            "owner": "field.tech",
                            "tags": ["water"],
                        },
                    ],
                    "nextStart": -1,
                },
            )
        return httpx.Response(200, json={"error": {"code": 400, "message": f"unhandled {path}"}})


@pytest.fixture(scope="module")
def client():
    from agobackup.main import app

    with TestClient(app) as test_client:
        from agobackup.config import get_settings

        settings = get_settings()
        test_client.post(
            "/login",
            data={"username": settings.admin_username, "password": settings.admin_password},
        )
        yield test_client


@pytest.fixture
def org_id(monkeypatch) -> int:
    from agobackup.agol.client import AgolClient
    from agobackup.config import get_settings
    from agobackup.web import routes_ui

    orgdata.invalidate()
    init_db()
    with session_scope() as session:
        organization = Organization(
            name="Choices Org",
            portal_url="https://test.maps.arcgis.com",
            username="svc_backup",
            password_encrypted=encrypt("hunter2", get_settings().secret_key),
            org_id="org123",
        )
        session.add(organization)
        session.flush()
        identifier = organization.id

    def factory(*args, **kwargs):
        kwargs.pop("client", None)
        kwargs["min_interval"] = 0
        return AgolClient(
            *args, client=httpx.Client(transport=httpx.MockTransport(FakePortal())), **kwargs
        )

    monkeypatch.setattr(routes_ui, "AgolClient", factory)
    return identifier


def fetch(client: TestClient, org_id: int, mode: str, value: str = "") -> str:
    return client.get(
        "/plans/choices",
        params={"organization_id": org_id, "selection_mode": mode, "selection_value": value},
    ).text


def test_folders_are_a_dropdown(client: TestClient, org_id: int):
    body = fetch(client, org_id, "folder")
    assert "<select" in body
    assert "Utilities" in body
    assert "Root folder" in body


def test_people_are_a_dropdown_with_real_names(client: TestClient, org_id: int):
    body = fetch(client, org_id, "owner")
    assert "Dana Ops (gisadmin)" in body
    assert "Field Tech (field.tech)" in body


def test_groups_are_a_dropdown(client: TestClient, org_id: int):
    body = fetch(client, org_id, "group")
    assert 'value="g1"' in body
    assert "Public Works" in body


def test_tags_come_from_real_items_and_are_ranked(client: TestClient, org_id: int):
    body = fetch(client, org_id, "tag")
    assert "water" in body
    assert "assets" in body
    # "water" is on both items, so it should be offered first.
    assert body.index("water") < body.index("assets")


def test_items_are_a_multi_select_with_a_filter(client: TestClient, org_id: int):
    body = fetch(client, org_id, "items")
    assert "multiple" in body
    assert "Type to filter" in body
    assert "Hydrants" in body
    assert "Storm Drains" in body


def test_existing_selection_is_preselected(client: TestClient, org_id: int):
    body = fetch(client, org_id, "items", value=f"{'a' * 32}")
    marker = body.index("a" * 32)
    assert "selected" in body[marker : marker + 120]


def test_portal_failure_degrades_to_a_text_box(client: TestClient, org_id: int, monkeypatch):
    """A broken connection must not make the plan uneditable."""
    from agobackup.web import routes_ui

    orgdata.invalidate()

    def exploding(*args, **kwargs):
        raise RuntimeError("portal unreachable")

    monkeypatch.setattr(routes_ui, "AgolClient", exploding)
    body = fetch(client, org_id, "folder")
    assert "type=\"text\"" in body
    assert "type the value in by hand" in body
