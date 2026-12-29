"""complaint voice messages

Revision ID: f7b2d4e6a8c3
Revises: e6a1c3d5f7b2
Create Date: 2026-12-29 13:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f7b2d4e6a8c3"
down_revision: str | Sequence[str] | None = "e6a1c3d5f7b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the storage paths of the citizen's voice messages."""
    op.add_column("complaints", sa.Column("voice_urls", sa.JSON(), nullable=True))


def downgrade() -> None:
    """Remove the voice message paths."""
    op.drop_column("complaints", "voice_urls")
