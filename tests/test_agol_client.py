"""The portal's habit of returning HTTP 200 with an error body is the single
most common cause of silently-empty backups. These tests pin that behaviour."""

from __future__ import annotations

import httpx
import pytest

from agobackup.agol.client import AgolClient
from agobackup.agol.errors import (
    AgolError,
    AuthenticationError,
    PermissionError_,
    QuotaExceededError,
    TokenExpiredError,
)


def make_client(handler) -> AgolClient:
    transport = httpx.MockTransport(handler)
    return AgolClient(
        "https://example.maps.arcgis.com",
        "svc_backup",
        "hunter2",
        min_interval=0,
        max_retries=0,
        client=httpx.Client(transport=transport),
    )


def token_response() -> httpx.Response:
    return httpx.Response(200, json={"token": "T0KEN", "expires": 9999999999000})


def test_error_body_under_http_200_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("generateToken"):
            return token_response()
        return httpx.Response(
            200, json={"error": {"code": 400, "message": "Item does not exist", "messages": []}}
        )

    with pytest.raises(AgolError) as excinfo:
        make_client(handler).get("/content/items/nope")
    assert excinfo.value.code == 400


def test_quota_error_is_typed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("generateToken"):
            return token_response()
        return httpx.Response(
            200,
            json={
                "error": {
                    "code": 10007,
                    "message": "API Call Quota Exceeded, maximum allowed (10000) per minute",
                }
            },
        )

    with pytest.raises(QuotaExceededError):
        make_client(handler).get("/search")


def test_permission_error_is_typed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("generateToken"):
            return token_response()
        return httpx.Response(
            200, json={"error": {"code": 403, "message": "You do not have permissions"}}
        )

    with pytest.raises(PermissionError_):
        make_client(handler).post("/content/users/svc_backup/export")


def test_expired_token_triggers_one_refresh_then_gives_up():
    calls = {"token": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("generateToken"):
            calls["token"] += 1
            return token_response()
        return httpx.Response(200, json={"error": {"code": 498, "message": "Invalid token"}})

    with pytest.raises(TokenExpiredError):
        make_client(handler).get("/portals/self")
    assert calls["token"] >= 2  # refreshed and retried before giving up


def test_bad_credentials_raise_authentication_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"error": {"code": 400, "message": "Unable to generate token.", "messages": []}},
        )

    with pytest.raises(AuthenticationError):
        make_client(handler).get("/portals/self")


def test_search_pages_until_nextstart_is_negative():
    pages = {
        1: {"results": [{"id": "a"}, {"id": "b"}], "nextStart": 3},
        3: {"results": [{"id": "c"}], "nextStart": -1},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("generateToken"):
            return token_response()
        start = int(request.url.params.get("start", 1))
        return httpx.Response(200, json=pages[start])

    results = list(make_client(handler).search("owner:svc_backup"))
    assert [r["id"] for r in results] == ["a", "b", "c"]
