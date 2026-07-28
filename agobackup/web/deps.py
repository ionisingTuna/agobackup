"""Shared dependencies, template environment and view helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import User

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))


def human_bytes(count: int | None) -> str:
    if not count:
        return "0 B"
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def human_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, remainder = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {remainder}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def relative_time(moment: datetime | None) -> str:
    if moment is None:
        return "never"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    delta = (datetime.now(UTC) - moment).total_seconds()
    if delta < 0:
        delta = abs(delta)
        suffix = "from now"
    else:
        suffix = "ago"
    for limit, unit, divisor in (
        (60, "second", 1),
        (3600, "minute", 60),
        (86400, "hour", 3600),
        (2592000, "day", 86400),
    ):
        if delta < limit:
            value = int(delta / divisor)
            return f"{value} {unit}{'s' if value != 1 else ''} {suffix}"
    return moment.strftime("%d %b %Y")


def schedule_text(cron: str | None) -> str:
    """Turn a stored cron expression back into the sentence a person picked."""
    from ..schedule import from_cron

    return from_cron(cron).describe()


def retention_text(plan) -> str:  # type: ignore[no-untyped-def]
    from ..backup.retention import RETENTION_PRESETS, RetentionPolicy, preset_for

    policy = RetentionPolicy(
        keep_last=plan.keep_last,
        keep_daily=plan.keep_daily,
        keep_weekly=plan.keep_weekly,
        keep_monthly=plan.keep_monthly,
        keep_yearly=plan.keep_yearly,
    )
    name = preset_for(policy)
    if name in RETENTION_PRESETS:
        return RETENTION_PRESETS[name][0]
    return policy.describe()


#: How each capture method reads to somebody who didn't write the code.
METHOD_LABELS = {
    "export": "exported",
    "query": "copied page by page",
    "metadata-only": "definition only",
    "external-not-read": "on another server — data not read",
}


def method_label(method: str | None) -> str:
    if not method:
        return "—"
    return METHOD_LABELS.get(method, method)


templates.env.filters["method_label"] = method_label
templates.env.filters["human_bytes"] = human_bytes
templates.env.filters["human_duration"] = human_duration
templates.env.filters["relative_time"] = relative_time
templates.env.filters["schedule_text"] = schedule_text
templates.env.filters["retention_text"] = retention_text


def current_user(request: Request, session: Session = Depends(get_session)) -> User:
    """Session-cookie auth. Redirect handling lives in the UI router."""
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not signed in")
    user = session.get(User, user_id)
    if user is None:
        request.session.clear()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not signed in")
    return user


def render(
    request: Request,
    template: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
):
    return templates.TemplateResponse(
        request=request, name=template, context=context or {}, status_code=status_code
    )


def flash(request: Request, message: str, level: str = "success") -> None:
    messages = request.session.setdefault("_flash", [])
    messages.append({"message": message, "level": level})


def pop_flashes(request: Request) -> list[dict[str, str]]:
    return request.session.pop("_flash", [])
