
"""add email verification to users

Revision ID: af2846d2500f
Revises: 51cb2f2061e0
Create Date: 2026-12-21 17:18:38.870958

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "af2846d2500f"
down_revision: Union[str, Sequence[str], None] = "51cb2f2061e0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""

    # Add email_verified with a temporary database default.
    # Existing users will receive False.
    op.add_column(
        "users",
        sa.Column(
            "email_verified",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )

    # Remove the temporary database default.
    # The application will manage this field for new users.
    op.alter_column(
        "users",
        "email_verified",
        server_default=None,
    )


def downgrade() -> None:
    """Downgrade schema."""

    op.drop_column("users", "email_verified")
