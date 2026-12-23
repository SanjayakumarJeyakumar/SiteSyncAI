"""add inference_jobs table

Revision ID: c7e2a8d14f50
Revises: a4d91e2f7c03
Create Date: 2026-12-23 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c7e2a8d14f50"
down_revision: Union[str, Sequence[str], None] = "a4d91e2f7c03"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the inference_jobs table, constraints, and queue indexes."""
    job_status_enum = sa.Enum(
        "queued",
        "processing",
        "succeeded",
        "failed",
        name="inference_job_status",
    )

    op.create_table(
        "inference_jobs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("image_id", sa.UUID(), nullable=False),
        sa.Column(
            "status",
            job_status_enum,
            server_default="queued",
            nullable=False,
        ),
        sa.Column(
            "prompt_profile",
            sa.String(length=64),
            server_default="general",
            nullable=False,
        ),
        sa.Column(
            "processing_version",
            sa.String(length=64),
            server_default="pipeline_v1",
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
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
            name="ck_inference_jobs_attempts_non_negative",
        ),
        sa.CheckConstraint(
            "max_attempts >= 1",
            name="ck_inference_jobs_max_attempts_positive",
        ),
        sa.CheckConstraint(
            "attempts <= max_attempts",
            name="ck_inference_jobs_attempts_within_max",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["image_id"],
            ["project_files.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "project_id",
            "idempotency_key",
            name="uq_inference_jobs_project_id_idempotency_key",
        ),
    )

    op.create_index(
        op.f("ix_inference_jobs_project_id"),
        "inference_jobs",
        ["project_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_inference_jobs_image_id"),
        "inference_jobs",
        ["image_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_inference_jobs_status"),
        "inference_jobs",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_inference_jobs_claim_queue",
        "inference_jobs",
        ["status", "created_at"],
        unique=False,
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_inference_jobs_stale_lease",
        "inference_jobs",
        ["status", "lease_expires_at"],
        unique=False,
        postgresql_where=sa.text("status = 'processing'"),
    )


def downgrade() -> None:
    """Drop only the inference_jobs table, indexes, and enum type."""
    op.drop_index("ix_inference_jobs_stale_lease", table_name="inference_jobs")
    op.drop_index("ix_inference_jobs_claim_queue", table_name="inference_jobs")
    op.drop_index(op.f("ix_inference_jobs_status"), table_name="inference_jobs")
    op.drop_index(op.f("ix_inference_jobs_image_id"), table_name="inference_jobs")
    op.drop_index(op.f("ix_inference_jobs_project_id"), table_name="inference_jobs")
    op.drop_table("inference_jobs")
    sa.Enum(name="inference_job_status").drop(op.get_bind(), checkfirst=True)
