"""add document value to project_file_type enum

Revision ID: d2f6a9b41e07
Revises: c7a1f4e82d93
Create Date: 2026-12-28 16:22:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d2f6a9b41e07"
down_revision: Union[str, Sequence[str], None] = "c7a1f4e82d93"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Safely and idempotently add 'document' to PostgreSQL project_file_type enum."""
    with op.get_context().autocommit_block():
        op.execute(sa.text("ALTER TYPE project_file_type ADD VALUE IF NOT EXISTS 'document'"))


def downgrade() -> None:
    """No-op: PostgreSQL does not support dropping values from an existing enum type."""
    pass
