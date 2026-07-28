"""pace enterprise portals gently

Records whether a portal is ArcGIS Online or ArcGIS Enterprise, and how hard
agobackup is allowed to push it. Existing organizations default to ArcGIS
Online; the next connection test corrects that if they're Enterprise.

Revision ID: 672f23cc0ea6
Revises: 43760b5c821a
Create Date: 2026-07-28 00:41:49.044538

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "672f23cc0ea6"
down_revision: Union[str, Sequence[str], None] = "43760b5c821a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("organizations", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "portal_kind",
                sa.Enum("ARCGIS_ONLINE", "ENTERPRISE", name="portalkind"),
                nullable=False,
                server_default="ARCGIS_ONLINE",
            )
        )
        batch_op.add_column(
            sa.Column("request_interval_ms", sa.Integer(), nullable=False, server_default="0")
        )
        batch_op.add_column(
            sa.Column("max_concurrent_items", sa.Integer(), nullable=False, server_default="0")
        )

    # Off by default, including for plans that already exist: reading data
    # from services on somebody's own ArcGIS Server has to be a decision
    # somebody makes, never something an upgrade turns on for them.
    with op.batch_alter_table("backup_plans", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "include_registered_services",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("backup_plans", schema=None) as batch_op:
        batch_op.drop_column("include_registered_services")

    with op.batch_alter_table("organizations", schema=None) as batch_op:
        batch_op.drop_column("max_concurrent_items")
        batch_op.drop_column("request_interval_ms")
        batch_op.drop_column("portal_kind")
