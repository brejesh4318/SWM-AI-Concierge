"""complaint officer reply

Revision ID: e6a1c3d5f7b2
Revises: d5f9a2b3c6e1
Create Date: 2026-12-29 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e6a1c3d5f7b2"
down_revision: str | Sequence[str] | None = "d5f9a2b3c6e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add what the officer wrote when resolving the complaint."""
    op.add_column("complaints", sa.Column("officer_reply", sa.Text(), nullable=True))


def downgrade() -> None:
    """Remove the officer's reply."""
    op.drop_column("complaints", "officer_reply")
