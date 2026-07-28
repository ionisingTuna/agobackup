"""Scheduling.

The schedule lives in our own database and is pushed into APScheduler at
startup and whenever a plan changes. Nothing depends on the host's crontab,
so the whole configuration is visible and editable in the web UI — and moves
with the container.
"""

from __future__ import annotations

import logging
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from .db import session_scope
from .models import BackupPlan
from .schedule import resolve_timezone

log = logging.getLogger(__name__)

scheduler = BackgroundScheduler(
    job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 3600}
)


def job_id(plan_id: int) -> str:
    return f"plan-{plan_id}"


def _run(plan_id: int) -> None:
    # Imported lazily so the scheduler module stays cheap to import in tests.
    from .backup.runner import PlanAlreadyRunning, run_plan

    try:
        run_plan(plan_id, trigger="schedule")
    except PlanAlreadyRunning as exc:
        # Expected while a first full-organization backup is still going.
        # The skip is recorded on the running snapshot's log, where somebody
        # looking for the missing run will actually find it.
        log.info(
            "Skipped the scheduled run of plan %s: snapshot %s is still going.",
            plan_id,
            exc.snapshot_id,
        )
    except Exception:  # noqa: BLE001 - already recorded on the snapshot
        log.exception("Scheduled run of plan %s failed", plan_id)


def sync_plan(plan: BackupPlan) -> None:
    """Create, update or remove the APScheduler job for one plan."""
    identifier = job_id(plan.id)
    existing = scheduler.get_job(identifier)

    if not plan.enabled or not plan.schedule_cron:
        if existing:
            scheduler.remove_job(identifier)
            log.info("Unscheduled plan %s", plan.id)
        return

    try:
        trigger = CronTrigger.from_crontab(
            plan.schedule_cron, timezone=resolve_timezone(plan.timezone_name)
        )
    except ValueError as exc:
        log.error("Plan %s has an invalid cron expression %r: %s", plan.id, plan.schedule_cron, exc)
        return

    if existing:
        scheduler.reschedule_job(identifier, trigger=trigger)
    else:
        scheduler.add_job(
            _run,
            trigger=trigger,
            id=identifier,
            args=[plan.id],
            name=plan.name,
            replace_existing=True,
        )
    log.info("Scheduled plan %s (%s %s)", plan.id, plan.schedule_cron, plan.timezone_name)


def remove_plan(plan_id: int) -> None:
    if scheduler.get_job(job_id(plan_id)):
        scheduler.remove_job(job_id(plan_id))


def sync_all() -> None:
    with session_scope() as session:
        for plan in session.execute(select(BackupPlan)).scalars():
            sync_plan(plan)


def next_run_time(plan_id: int) -> datetime | None:
    job = scheduler.get_job(job_id(plan_id))
    return job.next_run_time if job else None


def start() -> None:
    if not scheduler.running:
        scheduler.start()
        log.info("Scheduler started")
    sync_all()


def shutdown() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
