"""track run progress

Revision ID: 43760b5c821a
Revises: 83f54aa64fcd
Create Date: 2026-07-28 00:25:36.959124

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '43760b5c821a'
down_revision: Union[str, Sequence[str], None] = '83f54aa64fcd'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # server_default is required: existing installs already have snapshot
    # rows, and the column is NOT NULL.
    with op.batch_alter_table("snapshots", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("total_items", sa.Integer(), nullable=False, server_default="0")
        )

    # Finished runs know their own total: it's what they captured.
    op.execute(
        sa.text(
            "UPDATE snapshots SET total_items = item_count "
            "WHERE total_items = 0 AND item_count > 0"
        )
    )


def downgrade() -> None:
    with op.batch_alter_table("snapshots", schema=None) as batch_op:
        batch_op.drop_column("total_items")
