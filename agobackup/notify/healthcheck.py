"""Dead-man's-switch pings.

Compatible with healthchecks.io, Uptime Kuma push monitors and anything else
that treats "a GET arrived" as proof of life. This is how you find out that
backups stopped running — a status page nobody visits never tells you.
"""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)


def ping_healthcheck(base_url: str, *, success: bool = True, message: str = "") -> bool:
    """Ping a healthcheck endpoint. Never raises — monitoring must not break backups."""
    url = base_url.rstrip("/")
    if not success:
        url = f"{url}/fail"

    try:
        response = httpx.post(url, content=message.encode("utf-8")[:10000], timeout=10)
        response.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("Healthcheck ping to %s failed: %s", base_url, exc)
        return False
