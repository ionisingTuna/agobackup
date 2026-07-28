"""HTML routes. Server-rendered Jinja, progressively enhanced with htmx."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import events, history, schedule
from ..agol import orgdata
from ..agol.client import AgolClient
from ..backup import restorer
from ..backup.retention import (
    RETENTION_PRESETS,
    RetentionPolicy,
    explain,
    policy_for_preset,
    preset_for,
)
from ..backup.runner import (
    PlanAlreadyRunning,
    count_unsuccessful_snapshots,
    delete_snapshot,
    delete_unsuccessful_snapshots,
    preview_retention,
    request_cancel,
    start_plan,
)
from ..backup.verify import verify_snapshot
from ..config import get_settings
from ..crypto import decrypt, encrypt, verify_password
from ..db import get_session
from ..models import (
    BackupPlan,
    EventKind,
    LogLine,
    Organization,
    PortalKind,
    RestoreJob,
    RestoreMode,
    RunStatus,
    SelectionMode,
    Snapshot,
    SnapshotItem,
    StorageKind,
    StorageTarget,
    User,
)
from ..naming import sync_organization_slug, sync_plan_slug
from ..scheduler import next_run_time, remove_plan, sync_plan
from ..storage import build_backend
from .deps import current_user, flash, pop_flashes, render

log = logging.getLogger(__name__)
router = APIRouter()


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# ----------------------------------------------------------------------
# Auth
# ----------------------------------------------------------------------


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return render(request, "login.html", {"flashes": pop_flashes(request)})


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    session: Session = Depends(get_session),
):
    user = session.execute(select(User).where(User.username == username)).scalar_one_or_none()
    if user is None or not verify_password(password, user.password_hash):
        flash(request, "Incorrect username or password.", "error")
        return _redirect("/login")

    user.last_login_at = datetime.now(UTC)
    session.commit()
    request.session["user_id"] = user.id
    return _redirect("/")


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return _redirect("/login")


# ----------------------------------------------------------------------
# Dashboard
# ----------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    plans = session.execute(select(BackupPlan)).scalars().all()
    recent = (
        session.execute(select(Snapshot).order_by(Snapshot.started_at.desc()).limit(10))
        .scalars()
        .all()
    )
    running = [s for s in recent if s.status == RunStatus.RUNNING]

    total_bytes = session.execute(select(func.sum(Snapshot.bytes_written))).scalar() or 0
    snapshot_count = session.execute(select(func.count(Snapshot.id))).scalar() or 0

    warnings = []
    settings = get_settings()
    if settings.secret_is_default:
        warnings.append(
            "AGOBACKUP_SECRET_KEY is set to a placeholder value, so stored "
            "credentials are not meaningfully protected. Either set a random one, "
            "or delete the line from your .env and restart, and agobackup will "
            "generate one for you. Existing saved passwords will need re-entering "
            "once the key changes."
        )
    if not session.execute(select(Organization).limit(1)).scalar_one_or_none():
        warnings.append(
            "No ArcGIS Online organization is connected yet, so nothing can be backed up "
            "until one is."
        )

    return render(
        request,
        "dashboard.html",
        {
            "user": user,
            "plans": plans,
            "recent": recent,
            "running": running,
            "total_bytes": total_bytes,
            "snapshot_count": snapshot_count,
            "next_runs": {plan.id: next_run_time(plan.id) for plan in plans},
            "warnings": warnings,
            "flashes": pop_flashes(request),
        },
    )


# ----------------------------------------------------------------------
# Organizations
# ----------------------------------------------------------------------


@router.get("/organizations", response_class=HTMLResponse)
def organizations(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    orgs = session.execute(select(Organization)).scalars().all()
    return render(
        request,
        "organizations.html",
        {"user": user, "organizations": orgs, "flashes": pop_flashes(request)},
    )


@router.post("/organizations")
def create_organization(
    request: Request,
    name: str = Form(...),
    portal_url: str = Form("https://www.arcgis.com"),
    username: str = Form(...),
    password: str = Form(...),
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    settings = get_settings()
    organization = Organization(
        name=name,
        portal_url=portal_url.rstrip("/"),
        username=username,
        password_encrypted=encrypt(password, settings.secret_key),
    )
    session.add(organization)
    session.flush()
    sync_organization_slug(session, organization)
    session.commit()
    flash(request, f"Added {name}. Test the connection to confirm the credentials work.")
    return _redirect("/organizations")


@router.post("/organizations/{organization_id}/test", response_class=HTMLResponse)
def test_organization(
    organization_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """Connection test, rendered inline by htmx."""
    organization = session.get(Organization, organization_id)
    if organization is None:
        raise HTTPException(404)

    settings = get_settings()
    try:
        with AgolClient(
            organization.portal_url,
            organization.username,
            decrypt(organization.password_encrypted, settings.secret_key),
        ) as client:
            info = client.verify()
            organization.org_id = info.get("id")
            organization.org_name = info.get("name")
            organization.is_admin_account = client.is_org_admin
            # `isPortal` is how an ArcGIS Enterprise portal identifies itself.
            organization.portal_kind = (
                PortalKind.ENTERPRISE if info.get("isPortal") else PortalKind.ARCGIS_ONLINE
            )
            organization.last_verified_at = datetime.now(UTC)
            organization.last_error = None
            session.commit()
    except Exception as exc:  # noqa: BLE001
        organization.last_error = str(exc)
        session.commit()
        return render(
            request, "partials/connection_result.html", {"ok": False, "message": str(exc)}
        )

    message = f"Connected to {organization.org_name}."
    if not organization.is_admin_account:
        message += (
            " This account does not hold the default administrator role, so the "
            "portal export operation will only work on items it owns."
        )
    if organization.portal_kind == PortalKind.ENTERPRISE:
        message += (
            " This is an ArcGIS Enterprise portal, so backups will run gently: "
            f"one item at a time, {organization.effective_interval_ms} ms between "
            "requests, and services running on your own ArcGIS Server are left "
            "untouched unless you opt in."
        )
    return render(
        request,
        "partials/connection_result.html",
        {"ok": True, "message": message, "admin": organization.is_admin_account},
    )


@router.post("/organizations/{organization_id}/pacing")
def set_pacing(
    organization_id: int,
    request: Request,
    request_interval_ms: int = Form(0),
    max_concurrent_items: int = Form(0),
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """How gently to treat this portal. Deliberately per-organization: it's a
    property of what the far end can survive, not of any one backup plan."""
    organization = session.get(Organization, organization_id)
    if organization is None:
        raise HTTPException(404)
    organization.request_interval_ms = max(0, min(60_000, request_interval_ms))
    organization.max_concurrent_items = max(0, min(8, max_concurrent_items))
    session.commit()
    flash(
        request,
        f"Updated pacing for {organization.name}: "
        f"{organization.effective_concurrency} item(s) at a time, "
        f"{organization.effective_interval_ms} ms between requests.",
    )
    return _redirect("/organizations")


@router.post("/organizations/{organization_id}/delete")
def delete_organization(
    organization_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    organization = session.get(Organization, organization_id)
    if organization:
        for plan in organization.plans:
            remove_plan(plan.id)
            events.record(
                EventKind.ORGANIZATION_DELETED,
                summary=(
                    f"Organization '{organization.name}' was removed, taking this "
                    f"plan and the records of its {len(plan.snapshots)} backup(s) "
                    "with it. The saved files were left in storage."
                ),
                actor=events.ACTOR_YOU,
                plan_id=plan.id,
                plan_name=plan.name,
                session=session,
            )
        session.delete(organization)
        session.commit()
        flash(request, "Organization removed.")
    return _redirect("/organizations")


# ----------------------------------------------------------------------
# Storage
# ----------------------------------------------------------------------


@router.get("/storage", response_class=HTMLResponse)
def storage_targets(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    targets = session.execute(select(StorageTarget)).scalars().all()
    return render(
        request,
        "storage.html",
        {"user": user, "targets": targets, "flashes": pop_flashes(request)},
    )


@router.post("/storage")
def create_storage(
    request: Request,
    name: str = Form(...),
    kind: str = Form("local"),
    path: str = Form(""),
    bucket: str = Form(""),
    prefix: str = Form(""),
    endpoint_url: str = Form(""),
    region_name: str = Form(""),
    access_key_id: str = Form(""),
    secret_access_key: str = Form(""),
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    settings = get_settings()
    target = StorageTarget(name=name, kind=StorageKind(kind))
    if target.kind == StorageKind.LOCAL:
        target.config = {"path": path or str(settings.backup_dir)}
    else:
        target.config = {
            "bucket": bucket,
            "prefix": prefix,
            "endpoint_url": endpoint_url or None,
            "region_name": region_name or None,
        }
        target.secrets_encrypted = encrypt(
            json.dumps(
                {"access_key_id": access_key_id, "secret_access_key": secret_access_key}
            ),
            settings.secret_key,
        )
    session.add(target)
    session.commit()
    flash(request, f"Added storage target '{name}'.")
    return _redirect("/storage")


@router.post("/storage/{target_id}/test", response_class=HTMLResponse)
def test_storage(
    target_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    target = session.get(StorageTarget, target_id)
    if target is None:
        raise HTTPException(404)
    try:
        build_backend(target).check_writable()
    except Exception as exc:  # noqa: BLE001
        target.last_error = str(exc)
        session.commit()
        return render(
            request, "partials/connection_result.html", {"ok": False, "message": str(exc)}
        )
    target.last_error = None
    session.commit()
    return render(
        request, "partials/connection_result.html", {"ok": True, "message": "Storage is writable."}
    )


@router.post("/storage/{target_id}/delete")
def delete_storage(
    target_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    target = session.get(StorageTarget, target_id)
    if target:
        in_use = session.execute(
            select(func.count(BackupPlan.id)).where(BackupPlan.storage_target_id == target_id)
        ).scalar()
        if in_use:
            flash(request, "That storage target is still used by a backup plan.", "error")
        else:
            session.delete(target)
            session.commit()
            flash(request, "Storage target removed.")
    return _redirect("/storage")


# ----------------------------------------------------------------------
# Plans
# ----------------------------------------------------------------------


@router.get("/plans", response_class=HTMLResponse)
def plans(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    all_plans = session.execute(select(BackupPlan)).scalars().all()
    return render(
        request,
        "plans.html",
        {
            "user": user,
            "plans": all_plans,
            "selection_labels": SELECTION_LABELS,
            "next_runs": {plan.id: next_run_time(plan.id) for plan in all_plans},
            "flashes": pop_flashes(request),
        },
    )


#: Plain-language labels for the "what to back up" dropdown. The enum values
#: are internal; nobody should have to read them.
SELECTION_LABELS = {
    SelectionMode.ALL: "Everything in the organization",
    SelectionMode.FOLDER: "One folder",
    SelectionMode.OWNER: "Everything owned by one person",
    SelectionMode.GROUP: "Everything shared with one group",
    SelectionMode.TAG: "Items with a particular tag",
    SelectionMode.ITEMS: "Specific items I choose",
}

SELECTION_PROMPTS = {
    SelectionMode.FOLDER: "Which folder?",
    SelectionMode.OWNER: "Which person?",
    SelectionMode.GROUP: "Which group?",
    SelectionMode.TAG: "Which tag?",
    SelectionMode.ITEMS: "Which items?",
}


def _plan_form_context(
    request: Request, session: Session, user: User, plan: BackupPlan | None
) -> dict:
    if plan is not None:
        policy = RetentionPolicy(
            keep_last=plan.keep_last,
            keep_daily=plan.keep_daily,
            keep_weekly=plan.keep_weekly,
            keep_monthly=plan.keep_monthly,
            keep_yearly=plan.keep_yearly,
        )
        keep, prune, prune_reasons = preview_retention(plan.id, policy)
        current_schedule = schedule.from_cron(plan.schedule_cron)
        timezone_name = plan.timezone_name
    else:
        policy = RetentionPolicy()
        keep, prune, prune_reasons = [], [], {}
        current_schedule = schedule.Schedule()
        timezone_name = get_settings().default_timezone

    common_zones, other_zones = schedule.timezone_choices(timezone_name)

    return {
        "user": user,
        "plan": plan,
        "organizations": session.execute(select(Organization)).scalars().all(),
        "targets": session.execute(select(StorageTarget)).scalars().all(),
        "selection_modes": list(SelectionMode),
        "selection_labels": SELECTION_LABELS,
        "schedule": current_schedule,
        "frequencies": schedule.FREQUENCIES,
        "weekdays": schedule.WEEKDAYS,
        "timezone_name": timezone_name,
        "common_timezones": common_zones,
        "other_timezones": other_zones,
        "schedule_description": current_schedule.describe(),
        "next_run_text": schedule.next_run_preview(current_schedule.to_cron(), timezone_name),
        "retention_presets": RETENTION_PRESETS,
        "retention_preset": preset_for(policy),
        "policy": policy,
        "policy_description": policy.describe(),
        "explanation": explain(policy),
        "retention_keep": keep,
        "retention_prune": prune,
        "retention_reasons": prune_reasons,
        "flashes": pop_flashes(request),
    }


@router.get("/plans/new", response_class=HTMLResponse)
def new_plan(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    return render(request, "plan_form.html", _plan_form_context(request, session, user, None))


# Declared before /plans/{plan_id}, otherwise "choices" is parsed as a plan id.
@router.get("/plans/choices", response_class=HTMLResponse)
def selection_choices(
    request: Request,
    organization_id: int | None = None,
    selection_mode: str = "all",
    selection_value: str = "",
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """The right input control for the chosen selection mode.

    Loaded by htmx whenever the selection or organization changes, so the
    field is always a list of things that actually exist rather than a box
    to mistype a folder name into.
    """
    try:
        mode = SelectionMode(selection_mode)
    except ValueError:
        mode = SelectionMode.ALL

    context: dict = {
        "mode": mode,
        "prompt": SELECTION_PROMPTS.get(mode, ""),
        "selected": [v.strip() for v in (selection_value or "").split(",") if v.strip()],
        "choices": [],
        "error": None,
    }

    if mode == SelectionMode.ALL:
        return render(request, "partials/selection_value.html", context)

    organization = session.get(Organization, organization_id) if organization_id else None
    if organization is None:
        context["error"] = "Choose an organization first."
        return render(request, "partials/selection_value.html", context)

    settings = get_settings()
    try:
        with AgolClient(
            organization.portal_url,
            organization.username,
            decrypt(organization.password_encrypted, settings.secret_key),
        ) as client:
            client.verify()
            context["choices"] = orgdata.choices_for(
                client, mode.value, organization.id, organization.org_id
            )
    except Exception as exc:  # noqa: BLE001 - the form must still render
        log.info("Could not load %s choices for org %s: %s", mode.value, organization_id, exc)
        context["error"] = (
            f"Couldn't read that list from ArcGIS Online ({exc}). "
            "You can still type the value in by hand."
        )

    return render(request, "partials/selection_value.html", context)


@router.get("/plans/{plan_id}", response_class=HTMLResponse)
def edit_plan(
    plan_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    plan = session.get(BackupPlan, plan_id)
    if plan is None:
        raise HTTPException(404)
    context = _plan_form_context(request, session, user, plan)
    context["next_run"] = next_run_time(plan_id)
    return render(request, "plan_form.html", context)


def _parse_time_of_day(value: str) -> tuple[int, int]:
    """An <input type="time"> gives "HH:MM"."""
    try:
        hour, minute = value.split(":")[:2]
        return int(hour), int(minute)
    except (ValueError, AttributeError):
        return 2, 0


@router.post("/plans")
def save_plan(
    request: Request,
    plan_id: int | None = Form(None),
    name: str = Form(...),
    organization_id: int = Form(...),
    storage_target_id: int = Form(...),
    selection_mode: str = Form("all"),
    selection_value: list[str] = Form(default=[]),
    include_data: bool = Form(False),
    data_format: str = Form("File Geodatabase"),
    allow_query_fallback: bool = Form(False),
    skip_unchanged: bool = Form(False),
    include_registered_services: bool = Form(False),
    frequency: str = Form("daily"),
    time_of_day: str = Form("02:00"),
    weekday: str = Form("mon"),
    day_of_month: int = Form(1),
    custom_cron: str = Form(""),
    timezone_name: str = Form("UTC"),
    enabled: bool = Form(False),
    retention_preset: str = Form("year"),
    keep_last: int = Form(3),
    keep_daily: int = Form(7),
    keep_weekly: int = Form(4),
    keep_monthly: int = Form(12),
    keep_yearly: int = Form(0),
    healthcheck_url: str = Form(""),
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    plan = session.get(BackupPlan, plan_id) if plan_id else BackupPlan()
    if plan is None:
        raise HTTPException(404)

    hour, minute = _parse_time_of_day(time_of_day)
    chosen = schedule.Schedule(
        frequency=frequency,
        hour=hour,
        minute=minute,
        weekday=weekday,
        day_of_month=day_of_month,
        expression=custom_cron,
    )

    policy = policy_for_preset(retention_preset) or RetentionPolicy(
        keep_last=keep_last,
        keep_daily=keep_daily,
        keep_weekly=keep_weekly,
        keep_monthly=keep_monthly,
        keep_yearly=keep_yearly,
    )

    plan.name = name
    plan.organization_id = organization_id
    plan.storage_target_id = storage_target_id
    plan.selection_mode = SelectionMode(selection_mode)
    # Multi-selects post one value per selection; everything else posts one.
    plan.selection_value = ",".join(v.strip() for v in selection_value if v.strip()) or None
    plan.include_data = include_data
    plan.data_format = data_format
    plan.allow_query_fallback = allow_query_fallback
    plan.skip_unchanged = skip_unchanged
    plan.include_registered_services = include_registered_services
    plan.schedule_cron = chosen.to_cron()
    plan.timezone_name = timezone_name
    plan.enabled = enabled
    plan.keep_last = policy.keep_last
    plan.keep_daily = policy.keep_daily
    plan.keep_weekly = policy.keep_weekly
    plan.keep_monthly = policy.keep_monthly
    plan.keep_yearly = policy.keep_yearly
    plan.healthcheck_url = healthcheck_url or None

    if plan.id is None:
        session.add(plan)
    session.flush()
    sync_plan_slug(session, plan)
    session.commit()
    sync_plan(plan)
    flash(request, f"Saved plan '{plan.name}'.")
    return _redirect(f"/plans/{plan.id}")


@router.post("/plans/{plan_id}/delete")
def delete_plan(
    plan_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    plan = session.get(BackupPlan, plan_id)
    if plan:
        remove_plan(plan_id)
        # Recorded before the delete, while the counts and names still exist.
        events.record(
            EventKind.PLAN_DELETED,
            summary=(
                f"Plan deleted, along with the records of its {len(plan.snapshots)} "
                "backup(s). The saved files were left in storage."
            ),
            actor=events.ACTOR_YOU,
            plan_id=plan.id,
            plan_name=plan.name,
            session=session,
        )
        session.delete(plan)
        session.commit()
        flash(request, "Plan deleted. Existing snapshots in storage were left in place.")
    return _redirect("/plans")


@router.post("/plans/{plan_id}/run")
def run_now(
    plan_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    plan = session.get(BackupPlan, plan_id)
    if plan is None:
        raise HTTPException(404)

    # Straight to the running backup, not to a list of them: the thing
    # somebody wants after pressing Run now is to watch it work.
    try:
        snapshot_id = start_plan(plan_id, trigger="manual")
    except PlanAlreadyRunning as exc:
        flash(
            request,
            f"'{plan.name}' is already running. Watch its progress rather than "
            "starting a second copy of the same work.",
            "warning",
        )
        return _redirect(f"/snapshots/{exc.snapshot_id}")

    return _redirect(f"/snapshots/{snapshot_id}")


@router.post("/plans/preview-schedule", response_class=HTMLResponse)
def preview_schedule(
    request: Request,
    frequency: str = Form("daily"),
    time_of_day: str = Form("02:00"),
    weekday: str = Form("mon"),
    day_of_month: int = Form(1),
    custom_cron: str = Form(""),
    timezone_name: str = Form("UTC"),
    user: User = Depends(current_user),
):
    """Live "here's what that means" line under the schedule picker."""
    hour, minute = _parse_time_of_day(time_of_day)
    chosen = schedule.Schedule(
        frequency=frequency,
        hour=hour,
        minute=minute,
        weekday=weekday,
        day_of_month=day_of_month,
        expression=custom_cron,
    )
    return render(
        request,
        "partials/schedule_preview.html",
        {
            "description": chosen.describe(),
            "next_run_text": schedule.next_run_preview(chosen.to_cron(), timezone_name),
            "timezone_name": timezone_name,
        },
    )


@router.post("/plans/preview-retention", response_class=HTMLResponse)
def preview_retention_text(
    request: Request,
    retention_preset: str = Form("year"),
    keep_last: int = Form(0),
    keep_daily: int = Form(0),
    keep_weekly: int = Form(0),
    keep_monthly: int = Form(0),
    keep_yearly: int = Form(0),
    user: User = Depends(current_user),
):
    """Live "here's what that actually means" under the retention picker.

    The same shape as the schedule preview, and for the same reason: the
    consequences of a setting belong next to the setting, not in a surprise
    six weeks later.
    """
    policy = policy_for_preset(retention_preset) or RetentionPolicy(
        keep_last=max(0, keep_last),
        keep_daily=max(0, keep_daily),
        keep_weekly=max(0, keep_weekly),
        keep_monthly=max(0, keep_monthly),
        keep_yearly=max(0, keep_yearly),
    )
    return render(
        request,
        "partials/retention_preview.html",
        {"explanation": explain(policy)},
    )


# ----------------------------------------------------------------------
# Activity
# ----------------------------------------------------------------------


@router.get("/activity", response_class=HTMLResponse)
def activity(
    request: Request,
    plan_id: int | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """Everything that happened, including to backups that no longer exist.

    This page exists because "my backup has disappeared" needs an answer that
    is not archaeology. Its rows are never deleted, so it can still account
    for a snapshot whose own record went with it.
    """
    rows = events.recent(plan_id=plan_id, limit=500, session=session)
    return render(
        request,
        "activity.html",
        {
            "user": user,
            "events": rows,
            "plans": session.execute(select(BackupPlan)).scalars().all(),
            "selected_plan": plan_id,
            "log_begins": events.earliest_timestamp(session),
            "flashes": pop_flashes(request),
        },
    )


# ----------------------------------------------------------------------
# Snapshots
# ----------------------------------------------------------------------


@router.get("/snapshots", response_class=HTMLResponse)
def snapshots(
    request: Request,
    plan_id: int | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    query = select(Snapshot).order_by(Snapshot.started_at.desc()).limit(200)
    if plan_id:
        query = query.where(Snapshot.plan_id == plan_id)
    rows = session.execute(query).scalars().all()
    return render(
        request,
        "snapshots.html",
        {
            "user": user,
            "snapshots": rows,
            "plans": session.execute(select(BackupPlan)).scalars().all(),
            "selected_plan": plan_id,
            "unsuccessful_count": count_unsuccessful_snapshots(plan_id),
            "flashes": pop_flashes(request),
        },
    )


@router.get("/snapshots/{snapshot_id}", response_class=HTMLResponse)
def snapshot_detail(
    snapshot_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    snapshot = session.get(Snapshot, snapshot_id)
    if snapshot is None:
        raise HTTPException(404)
    # Newest first while running (so the latest work is at the top of the
    # list), alphabetical once it's a finished record to browse.
    order = (
        SnapshotItem.id.desc() if snapshot.status == RunStatus.RUNNING else SnapshotItem.title
    )
    items = (
        session.execute(
            select(SnapshotItem).where(SnapshotItem.snapshot_id == snapshot_id).order_by(order)
        )
        .scalars()
        .all()
    )
    return render(
        request,
        "snapshot_detail.html",
        {"user": user, "snapshot": snapshot, "items": items, "flashes": pop_flashes(request)},
    )


@router.get("/snapshots/{snapshot_id}/live", response_class=HTMLResponse)
def snapshot_live(
    snapshot_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """Everything on the snapshot page that moves while a run is in flight.

    One poll refreshes the progress bar, the totals *and* the item list
    together. Polling only the progress card left the counters and the item
    table frozen at zero for the whole run, which looked broken.
    """
    snapshot = session.get(Snapshot, snapshot_id)
    if snapshot is None:
        raise HTTPException(404)

    items = (
        session.execute(
            select(SnapshotItem)
            .where(SnapshotItem.snapshot_id == snapshot_id)
            .order_by(SnapshotItem.id.desc())
        )
        .scalars()
        .all()
    )
    response = render(
        request, "partials/snapshot_live.html", {"snapshot": snapshot, "items": items}
    )
    if snapshot.status != RunStatus.RUNNING:
        # Finished: reload once so the header, buttons and page title stop
        # describing a run that is no longer happening, and polling stops.
        response.headers["HX-Refresh"] = "true"
    return response


@router.get("/snapshots/{snapshot_id}/progress", response_class=HTMLResponse)
def snapshot_progress(
    snapshot_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """Polled while a run is in flight so the dashboard shows real movement."""
    snapshot = session.get(Snapshot, snapshot_id)
    if snapshot is None:
        raise HTTPException(404)
    return render(request, "partials/progress.html", {"snapshot": snapshot})


@router.get("/snapshots/{snapshot_id}/log", response_class=HTMLResponse)
def snapshot_log(
    snapshot_id: int,
    request: Request,
    after: int = 0,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """Polled by htmx while a run is in progress."""
    snapshot = session.get(Snapshot, snapshot_id)
    if snapshot is None:
        raise HTTPException(404)
    lines = (
        session.execute(
            select(LogLine)
            .where(LogLine.snapshot_id == snapshot_id, LogLine.id > after)
            .order_by(LogLine.id)
        )
        .scalars()
        .all()
    )
    return render(
        request,
        "partials/log_lines.html",
        {"snapshot": snapshot, "lines": lines, "last_id": lines[-1].id if lines else after},
    )


@router.post("/snapshots/{snapshot_id}/cancel")
def cancel_snapshot(
    snapshot_id: int,
    request: Request,
    user: User = Depends(current_user),
):
    if request_cancel(snapshot_id):
        flash(request, "Cancellation requested; the run stops after the current item.")
    else:
        flash(request, "That run is not active.", "error")
    return _redirect(f"/snapshots/{snapshot_id}")


@router.post("/snapshots/cleanup")
def cleanup_snapshots(
    request: Request,
    plan_id: int | None = Form(None),
    user: User = Depends(current_user),
):
    """Delete every failed or cancelled run in one go, the usual tidy-up
    after a few false starts. Successful backups are never touched."""
    deleted, problems = delete_unsuccessful_snapshots(plan_id)
    if not deleted and not problems:
        flash(request, "There were no failed or cancelled backups to delete.")
    elif problems:
        flash(
            request,
            f"Deleted {deleted} backup(s); {problems} could not be removed. "
            "Check the storage is reachable.",
            "error",
        )
    else:
        flash(request, f"Deleted {deleted} failed or cancelled backup(s).")
    target = f"/snapshots?plan_id={plan_id}" if plan_id else "/snapshots"
    return _redirect(target)


@router.post("/snapshots/{snapshot_id}/delete")
def delete_snapshot_route(
    snapshot_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    snapshot = session.get(Snapshot, snapshot_id)
    plan_id = snapshot.plan_id if snapshot else None
    ok, message = delete_snapshot(snapshot_id)
    flash(request, message, "success" if ok else "error")
    if not ok and snapshot is not None:
        return _redirect(f"/snapshots/{snapshot_id}")
    return _redirect(f"/snapshots?plan_id={plan_id}" if plan_id else "/snapshots")


@router.post("/snapshots/{snapshot_id}/verify")
def verify(
    snapshot_id: int,
    request: Request,
    user: User = Depends(current_user),
):
    try:
        report = verify_snapshot(snapshot_id)
    except Exception as exc:  # noqa: BLE001
        flash(request, f"Verification failed to run: {exc}", "error")
        return _redirect(f"/snapshots/{snapshot_id}")
    flash(
        request,
        report.summary(),
        "success" if report.passed else "error",
    )
    return _redirect(f"/snapshots/{snapshot_id}")


# ----------------------------------------------------------------------
# Restore
# ----------------------------------------------------------------------


@router.get("/snapshots/{snapshot_id}/items/{item_id}/download")
def download_item_file(
    snapshot_id: int,
    item_id: str,
    request: Request,
    which: str = "data",
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """Hand back a file straight out of the backup.

    The simplest restore there is, and often the only one somebody wants:
    give me the geodatabase and I'll take it from here.
    """
    snapshot = session.get(Snapshot, snapshot_id)
    if snapshot is None:
        raise HTTPException(404)
    item = session.execute(
        select(SnapshotItem).where(
            SnapshotItem.snapshot_id == snapshot_id, SnapshotItem.item_id == item_id
        )
    ).scalar_one_or_none()
    if item is None:
        raise HTTPException(404)

    if which == "data":
        key = item.data_key
        if not key:
            flash(request, "That item has no data file in this backup.", "error")
            return _redirect(f"/snapshots/{snapshot_id}")
        filename = f"{_safe_filename(item.title)}-{Path(key).name}"
        media_type = "application/octet-stream"
    else:
        key = f"{snapshot.key_prefix}/items/{item_id}/{which}"
        if which not in ("item.json", "data.json", "sharing.json", "related.json"):
            raise HTTPException(404)
        filename = f"{_safe_filename(item.title)}-{which}"
        media_type = "application/json"

    backend = build_backend(snapshot.plan.storage_target)
    if not backend.exists(key):
        flash(request, "That file isn't in this backup.", "error")
        return _redirect(f"/snapshots/{snapshot_id}")

    return StreamingResponse(
        backend.open_stream(key),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _safe_filename(title: str) -> str:
    from ..naming import slugify

    return slugify(title, fallback="item")


@router.get("/snapshots/{snapshot_id}/items/{item_id}/restore", response_class=HTMLResponse)
def restore_form(
    snapshot_id: int,
    item_id: str,
    request: Request,
    user: User = Depends(current_user),
):
    try:
        pre = restorer.preflight(snapshot_id, item_id)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect(f"/snapshots/{snapshot_id}")
    return render(
        request,
        "restore_form.html",
        {"user": user, "pre": pre, "flashes": pop_flashes(request)},
    )


@router.post("/snapshots/{snapshot_id}/items/{item_id}/restore")
def start_restore(
    snapshot_id: int,
    item_id: str,
    request: Request,
    mode: str = Form(...),
    dry_run: bool = Form(False),
    user: User = Depends(current_user),
):
    try:
        chosen = RestoreMode(mode)
    except ValueError:
        flash(request, "That restore option isn't valid.", "error")
        return _redirect(f"/snapshots/{snapshot_id}/items/{item_id}/restore")

    # Never trust the form. The unavailable options are disabled in the
    # browser, but a disabled control is a suggestion, not a constraint,
    # and this endpoint writes to somebody's live GIS.
    try:
        pre = restorer.preflight(snapshot_id, item_id)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect(f"/snapshots/{snapshot_id}")

    option = restorer.available_mode(pre, chosen)
    if option is None or not option.available:
        flash(
            request,
            f"That restore option isn't available for this item: "
            f"{option.unavailable_reason if option else 'unknown option'}",
            "error",
        )
        return _redirect(f"/snapshots/{snapshot_id}/items/{item_id}/restore")

    job_id = restorer.start(snapshot_id, item_id, chosen, dry_run=dry_run)
    return _redirect(f"/restores/{job_id}")


@router.get("/restores", response_class=HTMLResponse)
def restores(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    jobs = (
        session.execute(select(RestoreJob).order_by(RestoreJob.started_at.desc()).limit(100))
        .scalars()
        .all()
    )
    return render(
        request, "restores.html", {"user": user, "jobs": jobs, "flashes": pop_flashes(request)}
    )


@router.get("/restores/{job_id}", response_class=HTMLResponse)
def restore_detail(
    job_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    job = session.get(RestoreJob, job_id)
    if job is None:
        raise HTTPException(404)

    # After publishing a copy under a new ID, the obvious next question is
    # "what still points at the old one?", so answer it without being asked.
    references = []
    if (
        job.mode == RestoreMode.NEW_ITEM
        and not job.dry_run
        and job.status == RunStatus.SUCCESS
        and job.target_item_id
    ):
        references = restorer.find_references(job.snapshot_id, job.item_id)

    return render(
        request,
        "restore_detail.html",
        {
            "user": user,
            "job": job,
            "references": references,
            "flashes": pop_flashes(request),
        },
    )


@router.post("/restores/{job_id}/rewire")
def rewire_references(
    job_id: int,
    request: Request,
    dry_run: bool = Form(False),
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    """Point everything that referenced the original at the restored copy."""
    job = session.get(RestoreJob, job_id)
    if job is None:
        raise HTTPException(404)
    if not job.target_item_id:
        flash(request, "That restore didn't produce a copy to point anything at.", "error")
        return _redirect(f"/restores/{job_id}")

    new_job = restorer.start(
        job.snapshot_id,
        job.item_id,
        RestoreMode.REWIRE,
        dry_run=dry_run,
        target_item_id=job.target_item_id,
    )
    return _redirect(f"/restores/{new_job}")


@router.get("/restores/{job_id}/log", response_class=HTMLResponse)
def restore_log(
    job_id: int,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    job = session.get(RestoreJob, job_id)
    if job is None:
        raise HTTPException(404)
    return render(request, "partials/restore_log.html", {"job": job})


# ----------------------------------------------------------------------
# Item history
# ----------------------------------------------------------------------


@router.get("/items/{item_id}/history", response_class=HTMLResponse)
def item_history_page(
    item_id: str,
    request: Request,
    user: User = Depends(current_user),
):
    """Every capture of one item, and where it changed.

    ArcGIS Online keeps no version history of a web map. Since every backup
    already captures the whole configuration, this is where that quietly
    becomes a version history.
    """
    entries = history.item_history(item_id)
    if not entries:
        flash(request, "Nothing in any backup matches that item.", "error")
        return _redirect("/snapshots")
    return render(
        request,
        "item_history.html",
        {
            "user": user,
            "item_id": item_id,
            "title": history.item_titles(item_id),
            "entries": entries,
            "changed_count": sum(1 for entry in entries if entry.definition_changed),
            "flashes": pop_flashes(request),
        },
    )


@router.get("/items/{item_id}/compare", response_class=HTMLResponse)
def compare_versions(
    item_id: str,
    request: Request,
    older: int,
    newer: int,
    user: User = Depends(current_user),
):
    entries = {entry.snapshot_id: entry for entry in history.item_history(item_id)}
    if older not in entries or newer not in entries:
        flash(request, "Those two backups can't be compared.", "error")
        return _redirect(f"/items/{item_id}/history")

    # Compare in chronological order however the user picked them.
    if entries[older].captured_at > entries[newer].captured_at:
        older, newer = newer, older

    return render(
        request,
        "item_compare.html",
        {
            "user": user,
            "item_id": item_id,
            "title": history.item_titles(item_id),
            "older": entries[older],
            "newer": entries[newer],
            "diff": history.compare(older, newer, item_id),
            "flashes": pop_flashes(request),
        },
    )


@router.get("/health")
def health() -> Response:
    return Response(content='{"status":"ok"}', media_type="application/json")
