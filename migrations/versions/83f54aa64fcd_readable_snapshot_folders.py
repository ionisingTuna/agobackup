"""readable snapshot folders

Gives organizations and plans a folder name derived from what they're
called, so backups land in ``riverside/nightly-everything/...`` instead of
``plan-1/...``. Existing snapshots keep the location recorded on their own
row, so nothing already written moves or is lost.

Revision ID: 83f54aa64fcd
Revises: 7b8fd0a07226
Create Date: 2026-07-28 00:16:30.174685

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

from agobackup.naming import unique_slug

revision: str = "83f54aa64fcd"
down_revision: Union[str, Sequence[str], None] = "7b8fd0a07226"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # server_default is required: these tables already have rows in any
    # install being upgraded, and the column is NOT NULL.
    with op.batch_alter_table("backup_plans", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("slug", sa.String(length=80), nullable=False, server_default="")
        )
        batch_op.create_index(batch_op.f("ix_backup_plans_slug"), ["slug"], unique=False)

    with op.batch_alter_table("organizations", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("slug", sa.String(length=80), nullable=False, server_default="")
        )
        batch_op.create_index(batch_op.f("ix_organizations_slug"), ["slug"], unique=False)

    _backfill()


def _backfill() -> None:
    """Name existing rows after themselves."""
    connection = op.get_bind()

    taken: list[str] = []
    for org_id, name in connection.execute(
        sa.text("SELECT id, name FROM organizations ORDER BY id")
    ):
        slug = unique_slug(name or "", taken, fallback="organization")
        taken.append(slug)
        connection.execute(
            sa.text("UPDATE organizations SET slug = :slug WHERE id = :id"),
            {"slug": slug, "id": org_id},
        )

    by_org: dict[int, list[str]] = {}
    for plan_id, name, org_id in connection.execute(
        sa.text("SELECT id, name, organization_id FROM backup_plans ORDER BY id")
    ):
        siblings = by_org.setdefault(org_id, [])
        slug = unique_slug(name or "", siblings, fallback="backup")
        siblings.append(slug)
        connection.execute(
            sa.text("UPDATE backup_plans SET slug = :slug WHERE id = :id"),
            {"slug": slug, "id": plan_id},
        )


def downgrade() -> None:
    with op.batch_alter_table("organizations", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_organizations_slug"))
        batch_op.drop_column("slug")

    with op.batch_alter_table("backup_plans", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_backup_plans_slug"))
        batch_op.drop_column("slug")
