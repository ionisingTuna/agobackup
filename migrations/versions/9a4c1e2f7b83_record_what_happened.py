"""record what happened, durably

Adds the events table: an append-only activity log with no foreign keys, so
a record of a deleted backup survives the backup, its plan and its
organization. Existing snapshots are backfilled so the log is not empty on
upgrade, but only with what can be derived honestly from rows that still
exist. Backups deleted before this migration ran cannot be recovered into
it, and the Activity page says so rather than implying nothing happened.

Revision ID: 9a4c1e2f7b83
Revises: 2c1faaae3a15
Create Date: 2026-07-28 08:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9a4c1e2f7b83'
down_revision: Union[str, Sequence[str], None] = '2c1faaae3a15'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'events',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('ts', sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            'kind',
            sa.Enum(
                'SNAPSHOT_STARTED',
                'SNAPSHOT_FINISHED',
                'SNAPSHOT_DELETED',
                'PLAN_DELETED',
                'ORGANIZATION_DELETED',
                'RESTORE_FINISHED',
                name='eventkind',
            ),
            nullable=False,
        ),
        # No ForeignKey on plan_id or snapshot_id, deliberately: these rows
        # have to outlive the things they point at.
        sa.Column('plan_id', sa.Integer(), nullable=True),
        sa.Column('plan_name', sa.String(length=200), nullable=False, server_default=''),
        sa.Column('snapshot_id', sa.Integer(), nullable=True),
        sa.Column('snapshot_label', sa.String(length=120), nullable=False, server_default=''),
        sa.Column('snapshot_key', sa.String(length=500), nullable=False, server_default=''),
        sa.Column('actor', sa.String(length=60), nullable=False, server_default=''),
        sa.Column('summary', sa.Text(), nullable=False, server_default=''),
        sa.Column('detail', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('events', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_events_ts'), ['ts'], unique=False)
        batch_op.create_index(batch_op.f('ix_events_kind'), ['kind'], unique=False)
        batch_op.create_index(batch_op.f('ix_events_plan_id'), ['plan_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_events_snapshot_id'), ['snapshot_id'], unique=False)

    _backfill()


def _backfill() -> None:
    """Seed the log from snapshots that still exist.

    Everything written here is read off a real row. There are no invented deletions,
    no guessed reasons. A snapshot that finished gets a finished event with
    its actual counts; one still marked running gets only its start.
    """
    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            """
            SELECT s.id, s.plan_id, s.key_prefix, s.status, s.trigger,
                   s.started_at, s.finished_at, s.item_count, s.failed_count,
                   s.bytes_written, p.name AS plan_name
            FROM snapshots s
            LEFT JOIN backup_plans p ON p.id = s.plan_id
            ORDER BY s.started_at
            """
        )
    ).mappings().all()

    if not rows:
        return

    insert = sa.text(
        """
        INSERT INTO events
            (ts, kind, plan_id, plan_name, snapshot_id, snapshot_label,
             snapshot_key, actor, summary, detail)
        VALUES
            (:ts, :kind, :plan_id, :plan_name, :snapshot_id, :snapshot_label,
             :snapshot_key, :actor, :summary, NULL)
        """
    )

    for row in rows:
        label = _label(row["started_at"])
        actor = {'manual': 'you', 'schedule': 'the schedule'}.get(row["trigger"], 'agobackup')
        common = {
            "plan_id": row["plan_id"],
            "plan_name": row["plan_name"] or "",
            "snapshot_id": row["id"],
            "snapshot_label": label,
            "snapshot_key": row["key_prefix"] or "",
            "actor": actor,
        }
        connection.execute(
            insert,
            {
                **common,
                "ts": row["started_at"],
                "kind": "SNAPSHOT_STARTED",
                "summary": "Backup started, "
                + ("run by hand." if row["trigger"] == "manual" else "on schedule."),
            },
        )
        if row["finished_at"]:
            connection.execute(
                insert,
                {
                    **common,
                    "ts": row["finished_at"],
                    "kind": "SNAPSHOT_FINISHED",
                    "summary": _finished_summary(row),
                },
            )


def _label(started_at) -> str:
    try:
        return started_at.strftime("%d %b %Y %H:%M")
    except AttributeError:  # SQLite hands back a string
        return str(started_at)[:16]


def _finished_summary(row) -> str:
    written = _human_bytes(row["bytes_written"] or 0)
    status = (row["status"] or "").lower()
    items = row["item_count"] or 0
    if status == "success":
        return f"Backup finished: {items} item(s), {written} written."
    if status == "partial":
        return (
            f"Backup finished with {row['failed_count'] or 0} failure(s): "
            f"{items} item(s), {written} written."
        )
    if status == "cancelled":
        return f"Backup cancelled after {items} item(s)."
    return f"Backup failed after {items} item(s)."


def _human_bytes(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('events', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_events_snapshot_id'))
        batch_op.drop_index(batch_op.f('ix_events_plan_id'))
        batch_op.drop_index(batch_op.f('ix_events_kind'))
        batch_op.drop_index(batch_op.f('ix_events_ts'))
    op.drop_table('events')
