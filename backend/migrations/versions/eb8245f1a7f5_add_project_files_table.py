
"""add project files table

Revision ID: eb8245f1a7f5
Revises: cf4203e4f761
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# Revision identifiers
revision: str = "eb8245f1a7f5"
down_revision: Union[str, Sequence[str], None] = "cf4203e4f761"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Explicit PostgreSQL enum definition
project_file_type_enum = postgresql.ENUM(
    "site_image",
    "plan",
    "cad",
    "bim",
    "ai_result",
    "report",
    name="project_file_type",
)


def upgrade() -> None:
    """Create project_files table."""

    # Create the enum before creating the table.
    project_file_type_enum.create(
        op.get_bind(),
        checkfirst=True,
    )

    op.create_table(
        "project_files",

        sa.Column(
            "id",
            sa.UUID(),
            nullable=False,
        ),

        sa.Column(
            "project_id",
            sa.UUID(),
            nullable=False,
        ),

        sa.Column(
            "uploaded_by",
            sa.UUID(),
            nullable=True,
        ),

        sa.Column(
            "original_filename",
            sa.String(length=255),
            nullable=False,
        ),

        sa.Column(
            "stored_filename",
            sa.String(length=255),
            nullable=False,
        ),

        sa.Column(
            "file_type",
            postgresql.ENUM(
                "site_image",
                "plan",
                "cad",
                "bim",
                "ai_result",
                "report",
                name="project_file_type",
                create_type=False,
            ),
            nullable=False,
        ),

        sa.Column(
            "file_format",
            sa.String(length=20),
            nullable=False,
        ),

        sa.Column(
            "mime_type",
            sa.String(length=100),
            nullable=False,
        ),

        sa.Column(
            "storage_path",
            sa.Text(),
            nullable=False,
        ),

        sa.Column(
            "file_size",
            sa.BigInteger(),
            nullable=False,
        ),

        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),

        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            ondelete="CASCADE",
        ),

        sa.ForeignKeyConstraint(
            ["uploaded_by"],
            ["users.id"],
            ondelete="SET NULL",
        ),

        sa.PrimaryKeyConstraint("id"),
    )

    op.create_index(
        "ix_project_files_project_id",
        "project_files",
        ["project_id"],
        unique=False,
    )

    op.create_index(
        "ix_project_files_uploaded_by",
        "project_files",
        ["uploaded_by"],
        unique=False,
    )


def downgrade() -> None:
    """Remove project_files table."""

    op.drop_index(
        "ix_project_files_uploaded_by",
        table_name="project_files",
    )

    op.drop_index(
        "ix_project_files_project_id",
        table_name="project_files",
    )

    op.drop_table("project_files")

    # Drop the enum only after its dependent table is removed.
    project_file_type_enum.drop(
        op.get_bind(),
        checkfirst=True,
    )
