"""A small, dependency-light ArcGIS portal REST client.

Deliberately *not* built on the ``arcgis`` Python package: that pulls in the
better part of a gigabyte of scientific stack we do not need to call
``/sharing/rest`` endpoints, and it would dominate the container image.

Two ArcGIS behaviours drive the design of this module:

1. **The portal returns HTTP 200 with an error body.** A failed request looks
   like ``{"error": {"code": 400, "messages": [...]}}`` under a 200 status.
   Every response therefore goes through :meth:`_check_payload`.
2. **The org-wide API quota is undocumented and shared.** Community reports
   put it around 6,000-10,000 calls/minute across *all* traffic to the org,
   including anonymous hits on public layers. We rate-limit ourselves and
   back off hard on codes 10007 / 6984 rather than hammering.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx

from .errors import (
    AgolError,
    AuthenticationError,
    PermissionError_,
    QuotaExceededError,
    TokenExpiredError,
)

log = logging.getLogger(__name__)

TOKEN_ERROR_CODES = {498, 499}
QUOTA_ERROR_CODES = {10007, 6984}
PERMISSION_ERROR_CODES = {403}

#: Token lifetime request, in minutes. ArcGIS Online allows up to 20160
#: (two weeks); we ask for 8 hours, comfortably longer than any backup run
#: while limiting the blast radius of a leaked token.
TOKEN_EXPIRATION_MINUTES = 480

#: Renew this many seconds before the token's stated expiry.
TOKEN_RENEW_MARGIN_SECONDS = 300

DEFAULT_TIMEOUT = httpx.Timeout(connect=30.0, read=600.0, write=600.0, pool=30.0)


class AgolClient:
    """Authenticated session against one ArcGIS portal.

    Thread-safe for concurrent reads; token refresh is serialised.
    """

    def __init__(
        self,
        portal_url: str = "https://www.arcgis.com",
        username: str = "",
        password: str = "",
        *,
        max_retries: int = 4,
        quota_backoff_seconds: int = 60,
        min_interval: float = 0.05,
        client: httpx.Client | None = None,
    ) -> None:
        self.portal_url = portal_url.rstrip("/")
        self.username = username
        self._password = password
        self.max_retries = max_retries
        self.quota_backoff_seconds = quota_backoff_seconds
        self.min_interval = min_interval

        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = threading.Lock()
        self._pace_lock = threading.Lock()
        self._last_request_at = 0.0

        self._client = client or httpx.Client(
            timeout=DEFAULT_TIMEOUT,
            follow_redirects=True,
            headers={"User-Agent": "agobackup/0.1 (+https://github.com/palavido-dev/agobackup)"},
        )
        self._self_info: dict[str, Any] | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> AgolClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def rest_url(self) -> str:
        return f"{self.portal_url}/sharing/rest"

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    @property
    def token(self) -> str:
        if self._token and time.time() < self._token_expires_at - TOKEN_RENEW_MARGIN_SECONDS:
            return self._token
        return self._refresh_token()

    def _refresh_token(self) -> str:
        with self._token_lock:
            # Another thread may have refreshed while we waited.
            if self._token and time.time() < self._token_expires_at - TOKEN_RENEW_MARGIN_SECONDS:
                return self._token

            response = self._client.post(
                f"{self.rest_url}/generateToken",
                data={
                    "username": self.username,
                    "password": self._password,
                    "referer": self.portal_url,
                    "expiration": TOKEN_EXPIRATION_MINUTES,
                    "f": "json",
                },
            )
            payload = self._decode(response)
            if "token" not in payload:
                error = payload.get("error", {})
                messages = error.get("messages") or [error.get("message", "unknown error")]
                raise AuthenticationError(
                    "Could not sign in to the portal. Check the username, password and "
                    "portal URL. Note that accounts using SAML/enterprise logins or "
                    "enforced MFA cannot be used for unattended backups.",
                    code=error.get("code"),
                    details=messages,
                )
            self._token = str(payload["token"])
            # `expires` is epoch millis.
            self._token_expires_at = float(payload.get("expires", 0)) / 1000.0
            return self._token

    def verify(self) -> dict[str, Any]:
        """Sign in and return ``/portals/self`` information."""
        info = self.get("/portals/self")
        self._self_info = info
        return info

    @property
    def is_org_admin(self) -> bool:
        """True when the signed-in account holds the default admin role.

        The portal ``export`` operation is restricted to an item's owner or a
        default-administrator-role member. Custom roles with admin-looking
        privileges are rejected, which is a common and confusing failure.
        """
        info = self._self_info or self.verify()
        user = info.get("user") or {}
        return user.get("role") == "org_admin" and user.get("roleId") in (None, "org_admin")

    # ------------------------------------------------------------------
    # Request plumbing
    # ------------------------------------------------------------------

    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        with self._pace_lock:
            delta = time.monotonic() - self._last_request_at
            if delta < self.min_interval:
                time.sleep(self.min_interval - delta)
            self._last_request_at = time.monotonic()

    @staticmethod
    def _decode(response: httpx.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise AgolError(
                f"Portal returned a non-JSON response ({response.status_code}) "
                f"for {response.request.url}"
            ) from exc
        if not isinstance(payload, dict):
            return {"value": payload}
        return payload

    @staticmethod
    def _check_payload(payload: dict[str, Any]) -> dict[str, Any]:
        """Raise the right exception for an Esri-style error body."""
        error = payload.get("error")
        if not error:
            return payload

        code = error.get("code")
        messages = error.get("messages") or []
        message = error.get("message") or "ArcGIS portal error"

        if code in TOKEN_ERROR_CODES:
            raise TokenExpiredError(message, code=code, details=messages)
        if code in QUOTA_ERROR_CODES or "quota" in message.lower():
            raise QuotaExceededError(message, code=code, details=messages)
        if code in PERMISSION_ERROR_CODES:
            raise PermissionError_(message, code=code, details=messages)
        raise AgolError(message, code=code, details=messages)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        absolute: bool = False,
        authenticated: bool = True,
    ) -> dict[str, Any]:
        """Issue a request, handling tokens, quota backoff and transient errors."""
        url = path if absolute else f"{self.rest_url}{path}"
        attempt = 0

        while True:
            attempt += 1
            payload_params = dict(params or {})
            payload_data = dict(data or {})
            target = payload_data if method.upper() == "POST" else payload_params
            target.setdefault("f", "json")
            if authenticated:
                target["token"] = self.token

            self._pace()
            try:
                response = self._client.request(
                    method,
                    url,
                    params=payload_params if method.upper() != "POST" else None,
                    data=payload_data if method.upper() == "POST" else None,
                )
                response.raise_for_status()
                payload = self._decode(response)
                return self._check_payload(payload)

            except TokenExpiredError:
                if attempt > 2:
                    raise
                log.info("Token rejected; refreshing and retrying %s", path)
                self._token = None
                continue

            except QuotaExceededError:
                if attempt > self.max_retries:
                    raise
                wait = self.quota_backoff_seconds * attempt
                log.warning(
                    "ArcGIS Online API quota exceeded; backing off %ss "
                    "(attempt %s/%s). This quota is org-wide and shared with all "
                    "other traffic to the organization.",
                    wait,
                    attempt,
                    self.max_retries,
                )
                time.sleep(wait)
                continue

            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if attempt > self.max_retries:
                    raise AgolError(f"Request to {url} failed: {exc}") from exc
                wait = min(2**attempt, 30)
                log.warning("Transient error on %s (%s); retrying in %ss", url, exc, wait)
                time.sleep(wait)
                continue

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        return self.request("GET", path, params=params)

    def post(self, path: str, **data: Any) -> dict[str, Any]:
        return self.request("POST", path, data=data)

    # ------------------------------------------------------------------
    # Streaming download
    # ------------------------------------------------------------------

    def download(self, url: str, destination: Path, *, params: dict[str, Any] | None = None) -> int:
        """Stream a URL to disk, returning the byte count.

        Exported file geodatabases run to gigabytes; nothing here is ever
        held in memory.
        """
        query = dict(params or {})
        query["token"] = self.token
        destination.parent.mkdir(parents=True, exist_ok=True)
        total = 0

        self._pace()
        with self._client.stream("GET", url, params=query) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if "application/json" in content_type:
                # The portal signalled an error instead of returning the file.
                body = b"".join(response.iter_bytes())
                import contextlib
                import json as _json

                with contextlib.suppress(ValueError):
                    self._check_payload(_json.loads(body))
                raise AgolError(f"Expected a file download from {url}, got JSON: {body[:400]!r}")

            with destination.open("wb") as handle:
                for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                    handle.write(chunk)
                    total += len(chunk)
        return total

    # ------------------------------------------------------------------
    # Content search
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        *,
        page_size: int = 100,
        max_items: int | None = None,
        sort_field: str = "created",
    ) -> Iterator[dict[str, Any]]:
        """Page through ``/search`` results.

        ArcGIS caps ``num`` at 100 and paging at 10,000 results for the
        classic search endpoint; callers needing more should narrow by owner
        or folder.
        """
        start = 1
        yielded = 0
        while start > 0:
            payload = self.get(
                "/search",
                q=query,
                num=min(page_size, 100),
                start=start,
                sortField=sort_field,
                sortOrder="asc",
            )
            for result in payload.get("results", []):
                yield result
                yielded += 1
                if max_items is not None and yielded >= max_items:
                    return
            start = int(payload.get("nextStart", -1))

    def user_content(self, username: str, folder_id: str | None = None) -> dict[str, Any]:
        """Root or folder contents for a user, including the folder list."""
        path = f"/content/users/{username}"
        if folder_id:
            path = f"{path}/{folder_id}"
        return self.get(path, num=100)

    def user_folders(self, username: str) -> list[dict[str, Any]]:
        return self.user_content(username).get("folders", [])
