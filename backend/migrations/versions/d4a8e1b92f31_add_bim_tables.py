"""add bim foundation tables

Revision ID: d4a8e1b92f31
Revises: c7e2a8d14f50
Create Date: 2026-12-24 12:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "d4a8e1b92f31"
down_revision: Union[str, Sequence[str], None] = "c7e2a8d14f50"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create BIM models, versions, processing jobs, storeys, and elements tables."""
    bim_job_status_enum = sa.Enum(
        "queued",
        "processing",
        "succeeded",
        "failed",
        name="bim_processing_job_status",
    )

    op.create_table(
        "bim_models",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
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
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_bim_models_project_id"), "bim_models", ["project_id"])
    op.create_index(op.f("ix_bim_models_created_by"), "bim_models", ["created_by"])

    op.create_table(
        "bim_model_versions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("bim_model_id", sa.UUID(), nullable=False),
        sa.Column("project_file_id", sa.UUID(), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("ifc_schema", sa.String(length=32), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("element_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("storey_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("geometry_status", sa.String(length=32), server_default="pending", nullable=False),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "version_number >= 1",
            name="ck_bim_model_versions_version_number_positive",
        ),
        sa.CheckConstraint(
            "element_count >= 0",
            name="ck_bim_model_versions_element_count_non_negative",
        ),
        sa.CheckConstraint(
            "storey_count >= 0",
            name="ck_bim_model_versions_storey_count_non_negative",
        ),
        sa.ForeignKeyConstraint(["bim_model_id"], ["bim_models.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["project_file_id"], ["project_files.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "bim_model_id",
            "version_number",
            name="uq_bim_model_versions_model_version_number",
        ),
    )
    op.create_index(
        op.f("ix_bim_model_versions_bim_model_id"),
        "bim_model_versions",
        ["bim_model_id"],
    )
    op.create_index(
        op.f("ix_bim_model_versions_project_file_id"),
        "bim_model_versions",
        ["project_file_id"],
    )
    op.create_index(
        op.f("ix_bim_model_versions_sha256"),
        "bim_model_versions",
        ["sha256"],
    )
    op.create_index(
        "uq_bim_model_versions_active_per_model",
        "bim_model_versions",
        ["bim_model_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )

    op.create_table(
        "bim_processing_jobs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("bim_model_version_id", sa.UUID(), nullable=False),
        sa.Column(
            "status",
            bim_job_status_enum,
            server_default="queued",
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default="3", nullable=False),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name="ck_bim_processing_jobs_attempts_non_negative",
        ),
        sa.CheckConstraint(
            "max_attempts >= 1",
            name="ck_bim_processing_jobs_max_attempts_positive",
        ),
        sa.CheckConstraint(
            "attempts <= max_attempts",
            name="ck_bim_processing_jobs_attempts_within_max",
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["bim_model_version_id"],
            ["bim_model_versions.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_bim_processing_jobs_project_id"),
        "bim_processing_jobs",
        ["project_id"],
    )
    op.create_index(
        op.f("ix_bim_processing_jobs_bim_model_version_id"),
        "bim_processing_jobs",
        ["bim_model_version_id"],
    )
    op.create_index(
        op.f("ix_bim_processing_jobs_status"),
        "bim_processing_jobs",
        ["status"],
    )
    op.create_index(
        "ix_bim_processing_jobs_claim_queue",
        "bim_processing_jobs",
        ["status", "created_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_bim_processing_jobs_stale_lease",
        "bim_processing_jobs",
        ["status", "lease_expires_at"],
        postgresql_where=sa.text("status = 'processing'"),
    )

    op.create_table(
        "bim_storeys",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("bim_model_version_id", sa.UUID(), nullable=False),
        sa.Column("global_id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=True),
        sa.Column("elevation", sa.Float(), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.CheckConstraint(
            "length(btrim(global_id)) > 0",
            name="ck_bim_storeys_global_id_non_empty",
        ),
        sa.ForeignKeyConstraint(
            ["bim_model_version_id"],
            ["bim_model_versions.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "bim_model_version_id",
            "global_id",
            name="uq_bim_storeys_version_global_id",
        ),
    )
    op.create_index(
        op.f("ix_bim_storeys_bim_model_version_id"),
        "bim_storeys",
        ["bim_model_version_id"],
    )
    op.create_index(
        op.f("ix_bim_storeys_global_id"),
        "bim_storeys",
        ["global_id"],
    )

    op.create_table(
        "bim_elements",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("bim_model_version_id", sa.UUID(), nullable=False),
        sa.Column("storey_id", sa.UUID(), nullable=True),
        sa.Column("global_id", sa.String(length=64), nullable=False),
        sa.Column("ifc_class", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=True),
        sa.Column("tag", sa.String(length=128), nullable=True),
        sa.Column("has_geometry", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("bbox_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("properties_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("quantities_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(btrim(global_id)) > 0",
            name="ck_bim_elements_global_id_non_empty",
        ),
        sa.ForeignKeyConstraint(
            ["bim_model_version_id"],
            ["bim_model_versions.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["storey_id"],
            ["bim_storeys.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "bim_model_version_id",
            "global_id",
            name="uq_bim_elements_version_global_id",
        ),
    )
    op.create_index(
        op.f("ix_bim_elements_bim_model_version_id"),
        "bim_elements",
        ["bim_model_version_id"],
    )
    op.create_index(
        op.f("ix_bim_elements_storey_id"),
        "bim_elements",
        ["storey_id"],
    )
    op.create_index(
        op.f("ix_bim_elements_global_id"),
        "bim_elements",
        ["global_id"],
    )
    op.create_index(
        op.f("ix_bim_elements_ifc_class"),
        "bim_elements",
        ["ifc_class"],
    )
    op.create_index(
        "ix_bim_elements_version_ifc_class",
        "bim_elements",
        ["bim_model_version_id", "ifc_class"],
    )


def downgrade() -> None:
    """Drop BIM foundation tables and enum."""
    op.drop_index("ix_bim_elements_version_ifc_class", table_name="bim_elements")
    op.drop_index(op.f("ix_bim_elements_ifc_class"), table_name="bim_elements")
    op.drop_index(op.f("ix_bim_elements_global_id"), table_name="bim_elements")
    op.drop_index(op.f("ix_bim_elements_storey_id"), table_name="bim_elements")
    op.drop_index(op.f("ix_bim_elements_bim_model_version_id"), table_name="bim_elements")
    op.drop_table("bim_elements")

    op.drop_index(op.f("ix_bim_storeys_global_id"), table_name="bim_storeys")
    op.drop_index(op.f("ix_bim_storeys_bim_model_version_id"), table_name="bim_storeys")
    op.drop_table("bim_storeys")

    op.drop_index("ix_bim_processing_jobs_stale_lease", table_name="bim_processing_jobs")
    op.drop_index("ix_bim_processing_jobs_claim_queue", table_name="bim_processing_jobs")
    op.drop_index(op.f("ix_bim_processing_jobs_status"), table_name="bim_processing_jobs")
    op.drop_index(op.f("ix_bim_processing_jobs_bim_model_version_id"), table_name="bim_processing_jobs")
    op.drop_index(op.f("ix_bim_processing_jobs_project_id"), table_name="bim_processing_jobs")
    op.drop_table("bim_processing_jobs")

    op.drop_index("uq_bim_model_versions_active_per_model", table_name="bim_model_versions")
    op.drop_index(op.f("ix_bim_model_versions_sha256"), table_name="bim_model_versions")
    op.drop_index(op.f("ix_bim_model_versions_project_file_id"), table_name="bim_model_versions")
    op.drop_index(op.f("ix_bim_model_versions_bim_model_id"), table_name="bim_model_versions")
    op.drop_table("bim_model_versions")

    op.drop_index(op.f("ix_bim_models_created_by"), table_name="bim_models")
    op.drop_index(op.f("ix_bim_models_project_id"), table_name="bim_models")
    op.drop_table("bim_models")

    sa.Enum(name="bim_processing_job_status").drop(op.get_bind(), checkfirst=True)
