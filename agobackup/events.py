"""The activity log — a record that outlives what it describes.

This exists because of a real question with no good answer: a backup ran at
14:18, another ran at 14:30, and by the evening the 14:18 one was gone. It had
been pruned correctly by retention, but proving that meant reading a line
buried in the *other* run's log, and that line would itself vanish the moment
the 14:30 run aged out. A backup tool where "where did my backup go?" is
answered by guesswork is not one anybody should trust.

Everything here is deliberately append-only and deliberately denormalised.
Events are never updated and never deleted, and they copy in the names and
labels they need rather than joining to rows that may not exist any more.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import session_scope
from .models import Event, EventKind, Snapshot

log = logging.getLogger(__name__)

#: Who did it. Kept as short phrases because they are shown to people, not
#: parsed — the Activity page reads "Deleted by retention", not "actor=gfs".
ACTOR_YOU = "you"
ACTOR_SCHEDULE = "the schedule"
ACTOR_RETENTION = "retention"
ACTOR_CLEANUP = "cleanup"
ACTOR_SYSTEM = "agobackup"

#: How many events to keep. Generous: a row is a few hundred bytes, and the
#: whole point is being able to answer questions about the distant past.
#: Ten years of hourly backups is well under this.
MAX_EVENTS = 200_000


def record(
    kind: EventKind,
    *,
    summary: str,
    actor: str = ACTOR_SYSTEM,
    plan_id: int | None = None,
    plan_name: str = "",
    snapshot_id: int | None = None,
    snapshot_label: str = "",
    snapshot_key: str = "",
    detail: str | None = None,
    session: Session | None = None,
    ts: datetime | None = None,
) -> None:
    """Write one event.

    Pass ``session`` when the event describes something happening in an open
    transaction — a deletion, typically — so the record and the change it
    describes commit or roll back together. Recording must never be the thing
    that breaks a backup, so failures are logged and swallowed.
    """
    event = Event(
        kind=kind,
        summary=summary,
        actor=actor,
        plan_id=plan_id,
        plan_name=plan_name or "",
        snapshot_id=snapshot_id,
        snapshot_label=snapshot_label or "",
        snapshot_key=snapshot_key or "",
        detail=detail,
    )
    if ts is not None:
        event.ts = ts

    try:
        if session is not None:
            session.add(event)
        else:
            with session_scope() as own:
                own.add(event)
    except Exception:  # noqa: BLE001 - an audit trail must not break a backup
        log.exception("Could not record %s event", kind.value)


def label_for(snapshot: Snapshot) -> str:
    """How a snapshot is named in an event, matching how the UI shows it."""
    return snapshot.started_at.strftime("%d %b %Y %H:%M")


def snapshot_context(snapshot: Snapshot) -> dict[str, object]:
    """The identifying fields to copy onto an event about this snapshot.

    Reads ``plan_name`` through the relationship while the row is still
    loaded, which is the only moment it is reliably available — after the
    delete it is gone for good.
    """
    plan = snapshot.plan
    return {
        "plan_id": snapshot.plan_id,
        "plan_name": plan.name if plan is not None else "",
        "snapshot_id": snapshot.id,
        "snapshot_label": label_for(snapshot),
        "snapshot_key": snapshot.key_prefix or "",
    }


def recent(
    *,
    plan_id: int | None = None,
    kinds: list[EventKind] | None = None,
    limit: int = 300,
    session: Session | None = None,
) -> list[Event]:
    """Newest first. The Activity page, and nothing else, uses this."""
    query = select(Event).order_by(Event.ts.desc(), Event.id.desc()).limit(limit)
    if plan_id is not None:
        query = query.where(Event.plan_id == plan_id)
    if kinds:
        query = query.where(Event.kind.in_(kinds))

    if session is not None:
        return list(session.execute(query).scalars().all())
    with session_scope() as own:
        rows = list(own.execute(query).scalars().all())
        own.expunge_all()
        return rows


def earliest_timestamp(session: Session | None = None) -> datetime | None:
    """When this log begins.

    Shown at the bottom of the Activity page, because an empty stretch of
    history should say "nothing was recorded before this" rather than imply
    nothing happened.
    """
    query = select(Event.ts).order_by(Event.ts.asc()).limit(1)
    if session is not None:
        return session.execute(query).scalar_one_or_none()
    with session_scope() as own:
        return own.execute(query).scalar_one_or_none()
