"""add construction zones and link inspections

Revision ID: a4d91e2f7c03
Revises: 8f3c2a91b4e7
Create Date: 2026-12-23 10:40:00.000000

"""
from typing import Sequence, Union
import uuid

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a4d91e2f7c03"
down_revision: Union[str, Sequence[str], None] = "8f3c2a91b4e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "construction_zones",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "project_id",
            "name",
            name="uq_construction_zones_project_id_name",
        ),
    )
    op.create_index(
        op.f("ix_construction_zones_project_id"),
        "construction_zones",
        ["project_id"],
        unique=False,
    )

    op.add_column(
        "inspections",
        sa.Column("zone_id", sa.UUID(), nullable=True),
    )
    op.create_index(
        op.f("ix_inspections_zone_id"),
        "inspections",
        ["zone_id"],
        unique=False,
    )
    op.create_foreign_key(
        "fk_inspections_zone_id_construction_zones",
        "inspections",
        "construction_zones",
        ["zone_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # Backfill existing free-text zone_name values into construction_zones
    # when executing online against PostgreSQL.
    if not op.get_context().as_sql:
        connection = op.get_bind()
        existing_zones = (
            connection.execute(
                sa.text(
                    """
                    SELECT DISTINCT project_id, btrim(zone_name) AS trimmed_name
                    FROM inspections
                    WHERE zone_name IS NOT NULL AND btrim(zone_name) <> ''
                    """
                )
            )
            .mappings()
            .all()
        )

        for row in existing_zones:
            connection.execute(
                sa.text(
                    """
                    INSERT INTO construction_zones (id, project_id, name)
                    VALUES (:id, :project_id, :name)
                    ON CONFLICT (project_id, name) DO NOTHING
                    """
                ),
                {
                    "id": uuid.uuid4(),
                    "project_id": row["project_id"],
                    "name": row["trimmed_name"],
                },
            )

        connection.execute(
            sa.text(
                """
                UPDATE inspections AS i
                SET zone_id = cz.id
                FROM construction_zones AS cz
                WHERE i.project_id = cz.project_id
                  AND btrim(i.zone_name) = cz.name
                  AND i.zone_name IS NOT NULL
                  AND btrim(i.zone_name) <> ''
                """
            )
        )

    op.drop_column("inspections", "zone_name")


def downgrade() -> None:
    """Downgrade schema."""
    op.add_column(
        "inspections",
        sa.Column("zone_name", sa.String(length=255), nullable=True),
    )

    if not op.get_context().as_sql:
        connection = op.get_bind()
        connection.execute(
            sa.text(
                """
                UPDATE inspections AS i
                SET zone_name = cz.name
                FROM construction_zones AS cz
                WHERE i.zone_id = cz.id
                """
            )
        )

    op.drop_constraint(
        "fk_inspections_zone_id_construction_zones",
        "inspections",
        type_="foreignkey",
    )
    op.drop_index(op.f("ix_inspections_zone_id"), table_name="inspections")
    op.drop_column("inspections", "zone_id")

    op.drop_index(
        op.f("ix_construction_zones_project_id"),
        table_name="construction_zones",
    )
    op.drop_table("construction_zones")
