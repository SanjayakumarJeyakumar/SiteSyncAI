"""Add optional GPS coordinates to project files."""

from alembic import op
import sqlalchemy as sa

revision = "d519aef3c611"
down_revision = "22cf8c501347"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("project_files", sa.Column("latitude", sa.Float(), nullable=True))
    op.add_column("project_files", sa.Column("longitude", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("project_files", "longitude")
    op.drop_column("project_files", "latitude")
