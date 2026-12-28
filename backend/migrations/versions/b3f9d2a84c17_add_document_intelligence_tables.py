"""add document intelligence foundation tables

Revision ID: b3f9d2a84c17
Revises: a8d3f5c19e42
Create Date: 2026-12-28 10:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "b3f9d2a84c17"
down_revision: Union[str, Sequence[str], None] = "a8d3f5c19e42"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add uq_project_files_id_project and 4 document intelligence tables with PG simple FTS."""
    # Additive composite unique key on canonical project_files table.
    op.create_unique_constraint(
        "uq_project_files_id_project",
        "project_files",
        ["id", "project_id"],
    )

    doc_category = sa.Enum(
        "boq",
        "specification",
        "contract",
        "purchase_order",
        "delivery_note",
        "inspection_report",
        "drawing",
        "method_statement",
        "safety",
        "other",
        name="document_category",
    )
    doc_version_status = sa.Enum(
        "pending",
        "ready",
        "partial",
        "failed",
        name="document_version_status",
    )
    doc_job_status = sa.Enum(
        "queued",
        "processing",
        "succeeded",
        "failed",
        name="document_job_status",
    )
    doc_unit_type = sa.Enum(
        "pdf_page",
        "image_page",
        "spreadsheet_sheet",
        "docx_section",
        "other",
        name="document_unit_type",
    )
    doc_extraction_method = sa.Enum(
        "digital_text",
        "ocr",
        "hybrid",
        "spreadsheet",
        "docx",
        "image",
        name="document_extraction_method",
    )

    op.create_table(
        "documents",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("category", doc_category, server_default="other", nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_archived", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archived_by", sa.UUID(), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("length(btrim(title)) > 0", name="ck_documents_title_non_empty"),
        sa.CheckConstraint(
            "is_archived = false OR archived_at IS NOT NULL",
            name="ck_documents_archived_has_timestamp",
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["archived_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "project_id", name="uq_documents_id_project"),
    )
    op.create_index(
        "ix_documents_project_category_archived",
        "documents",
        ["project_id", "category", "is_archived"],
    )

    op.create_table(
        "document_versions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("project_file_id", sa.UUID(), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("unit_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("processing_status", doc_version_status, server_default="pending", nullable=False),
        sa.Column("published_generation", sa.Integer(), server_default="0", nullable=False),
        sa.Column("latest_job_id", sa.UUID(), nullable=True),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("version_number >= 1", name="ck_document_versions_version_positive"),
        sa.CheckConstraint("unit_count >= 0", name="ck_document_versions_unit_count_non_negative"),
        sa.CheckConstraint(
            "published_generation >= 0",
            name="ck_document_versions_published_generation_non_negative",
        ),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_document_versions_sha256_hex64"),
        sa.ForeignKeyConstraint(
            ["document_id", "project_id"],
            ["documents.id", "documents.project_id"],
            name="fk_document_versions_document_project",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["project_file_id", "project_id"],
            ["project_files.id", "project_files.project_id"],
            name="fk_document_versions_file_project",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "project_id", name="uq_document_versions_id_project"),
        sa.UniqueConstraint("document_id", "version_number", name="uq_document_versions_doc_version_number"),
    )
    op.create_index(
        "uq_document_versions_active_per_doc",
        "document_versions",
        ["document_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )
    op.create_index("ix_document_versions_project_sha256", "document_versions", ["project_id", "sha256"])

    op.create_table(
        "document_processing_jobs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("document_version_id", sa.UUID(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("status", doc_job_status, server_default="queued", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default="3", nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("generation >= 1", name="ck_doc_jobs_generation_positive"),
        sa.CheckConstraint("attempts >= 0", name="ck_doc_jobs_attempts_non_negative"),
        sa.CheckConstraint("max_attempts >= 1", name="ck_doc_jobs_max_attempts_positive"),
        sa.CheckConstraint("attempts <= max_attempts", name="ck_doc_jobs_attempts_within_max"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["document_version_id", "project_id"],
            ["document_versions.id", "document_versions.project_id"],
            name="fk_document_processing_jobs_version_project",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "document_version_id", name="uq_document_processing_jobs_id_version"),
        sa.UniqueConstraint(
            "document_version_id",
            "generation",
            name="uq_document_processing_jobs_version_generation",
        ),
        sa.UniqueConstraint(
            "project_id",
            "idempotency_key",
            name="uq_document_processing_jobs_project_idempotency",
        ),
    )
    op.create_index(
        "ix_doc_jobs_claim_queue",
        "document_processing_jobs",
        ["status", "created_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_doc_jobs_stale_lease",
        "document_processing_jobs",
        ["status", "lease_expires_at"],
        postgresql_where=sa.text("status = 'processing'"),
    )

    # Add circular composite FK after document_processing_jobs exists.
    op.create_foreign_key(
        "fk_document_versions_latest_job_same_version",
        "document_versions",
        "document_processing_jobs",
        ["latest_job_id", "id"],
        ["id", "document_version_id"],
        ondelete="RESTRICT",
    )

    op.create_table(
        "document_pages",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("document_version_id", sa.UUID(), nullable=False),
        sa.Column("unit_type", doc_unit_type, nullable=False),
        sa.Column("unit_index", sa.Integer(), nullable=False),
        sa.Column("unit_label", sa.String(length=255), nullable=True),
        sa.Column("raw_text", sa.Text(), nullable=True),
        sa.Column("extraction_method", doc_extraction_method, nullable=False),
        sa.Column("extraction_confidence", sa.Float(), nullable=True),
        sa.Column("tables_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "search_tsv",
            postgresql.TSVECTOR(),
            sa.Computed(
                "setweight(to_tsvector('simple', coalesce(unit_label, '')), 'A') || "
                "setweight(to_tsvector('simple', coalesce(raw_text, '')), 'B')",
                persisted=True,
            ),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("unit_index >= 1", name="ck_document_pages_unit_index_positive"),
        sa.CheckConstraint(
            "extraction_confidence IS NULL OR (extraction_confidence >= 0 AND extraction_confidence <= 1)",
            name="ck_document_pages_confidence_range",
        ),
        sa.ForeignKeyConstraint(["document_version_id"], ["document_versions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "document_version_id",
            "unit_type",
            "unit_index",
            name="uq_document_pages_version_unit",
        ),
    )
    op.create_index(
        "ix_document_pages_search_tsv",
        "document_pages",
        ["search_tsv"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    """Drop document intelligence tables, enums, and added project_files unique key."""
    op.drop_index("ix_document_pages_search_tsv", table_name="document_pages")
    op.drop_table("document_pages")

    op.drop_constraint(
        "fk_document_versions_latest_job_same_version",
        "document_versions",
        type_="foreignkey",
    )
    op.drop_index("ix_doc_jobs_stale_lease", table_name="document_processing_jobs")
    op.drop_index("ix_doc_jobs_claim_queue", table_name="document_processing_jobs")
    op.drop_table("document_processing_jobs")

    op.drop_index("ix_document_versions_project_sha256", table_name="document_versions")
    op.drop_index("uq_document_versions_active_per_doc", table_name="document_versions")
    op.drop_table("document_versions")

    op.drop_index("ix_documents_project_category_archived", table_name="documents")
    op.drop_table("documents")

    bind = op.get_bind()
    for enum_name in (
        "document_extraction_method",
        "document_unit_type",
        "document_job_status",
        "document_version_status",
        "document_category",
    ):
        sa.Enum(name=enum_name).drop(bind, checkfirst=True)

    op.drop_constraint("uq_project_files_id_project", "project_files", type_="unique")
