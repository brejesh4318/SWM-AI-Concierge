"""complaint rejection reason

Revision ID: d5f9a2b3c6e1
Revises: c4e8f1a7b2d9
Create Date: 2026-11-27 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd5f9a2b3c6e1'
down_revision: Union[str, Sequence[str], None] = 'c4e8f1a7b2d9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the officer's rejection reason."""
    op.add_column('complaints', sa.Column('rejection_reason', sa.String(length=1000), nullable=True))


def downgrade() -> None:
    """Remove the rejection reason."""
    op.drop_column('complaints', 'rejection_reason')
