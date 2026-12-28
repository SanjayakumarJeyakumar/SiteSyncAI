"""add BOQ persistence tables and immutability triggers

Revision ID: c7a1f4e82d93
Revises: b3f9d2a84c17
Create Date: 2026-12-28 16:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "c7a1f4e82d93"
down_revision: Union[str, Sequence[str], None] = "b3f9d2a84c17"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add supporting composite unique keys, 4 BOQ tables, constraints, indexes, and DB immutability triggers."""
    # Purely additive supporting composite unique keys on existing document tables.
    op.create_unique_constraint(
        "uq_document_versions_id_doc_project",
        "document_versions",
        ["id", "document_id", "project_id"],
    )
    op.create_unique_constraint(
        "uq_document_processing_jobs_id_version_generation",
        "document_processing_jobs",
        ["id", "document_version_id", "generation"],
    )

    boq_review_status = sa.Enum(
        "extracted",
        "under_review",
        "approved",
        "rejected",
        name="boq_review_status",
    )
    boq_review_status_ref = postgresql.ENUM(
        "extracted",
        "under_review",
        "approved",
        "rejected",
        name="boq_review_status",
        create_type=False,
    )
    boq_review_event_type = sa.Enum(
        "start_review",
        "field_corrected",
        "item_approved",
        "item_rejected",
        "extraction_approved",
        "extraction_rejected",
        name="boq_review_event_type",
    )
    boq_reconciliation_status = sa.Enum(
        "matched",
        "mismatched",
        "incomplete",
        "not_applicable",
        name="boq_reconciliation_status",
    )

    op.create_table(
        "boq_extractions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("document_version_id", sa.UUID(), nullable=False),
        sa.Column("processing_job_id", sa.UUID(), nullable=False),
        sa.Column("extraction_generation", sa.Integer(), nullable=False),
        sa.Column("extraction_engine", sa.String(length=64), nullable=False),
        sa.Column("extraction_status", sa.String(length=64), nullable=False),
        sa.Column("outcome_code", sa.String(length=64), nullable=False),
        sa.Column("validation_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("review_status", boq_review_status, server_default="extracted", nullable=False),
        sa.Column("reviewed_by", sa.UUID(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.UUID(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.CheckConstraint("extraction_generation >= 1", name="ck_boq_extractions_generation_positive"),
        sa.CheckConstraint(
            "review_status != 'approved' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="ck_boq_extractions_approved_meta",
        ),
        sa.CheckConstraint(
            "review_status != 'rejected' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_boq_extractions_rejected_meta",
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["approved_by"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["document_version_id", "document_id", "project_id"],
            ["document_versions.id", "document_versions.document_id", "document_versions.project_id"],
            name="fk_boq_extractions_version_doc_project",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["processing_job_id", "document_version_id", "extraction_generation"],
            [
                "document_processing_jobs.id",
                "document_processing_jobs.document_version_id",
                "document_processing_jobs.generation",
            ],
            name="fk_boq_extractions_job_version_gen",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "project_id", name="uq_boq_extractions_id_project"),
        sa.UniqueConstraint("processing_job_id", name="uq_boq_extractions_job"),
        sa.UniqueConstraint(
            "document_version_id",
            "extraction_generation",
            name="uq_boq_extractions_version_generation",
        ),
    )
    op.create_index(
        "ix_boq_extractions_project_review",
        "boq_extractions",
        ["project_id", "review_status", "created_at"],
    )
    op.create_index(
        "ix_boq_extractions_version_gen",
        "boq_extractions",
        ["document_version_id", "extraction_generation"],
    )
    op.create_index(
        "ix_boq_extractions_project_outcome",
        "boq_extractions",
        ["project_id", "outcome_code"],
    )
    op.create_index(
        "ix_boq_extractions_project_approved",
        "boq_extractions",
        ["project_id", "document_version_id"],
        postgresql_where=sa.text("review_status = 'approved'"),
    )

    op.create_table(
        "boq_line_items",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("extraction_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("row_index", sa.Integer(), nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=True),
        sa.Column("item_code", sa.String(length=64), nullable=True),
        sa.Column("original_description", sa.Text(), nullable=True),
        sa.Column("original_grade", sa.String(length=255), nullable=True),
        sa.Column("original_unit", sa.String(length=64), nullable=True),
        sa.Column("original_quantity", sa.Text(), nullable=True),
        sa.Column("original_rate", sa.Text(), nullable=True),
        sa.Column("original_amount", sa.Text(), nullable=True),
        sa.Column("normalized_quantity", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("normalized_rate", sa.Numeric(precision=18, scale=4), nullable=True),
        sa.Column("normalized_amount", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("calculated_amount", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("amount_valid", sa.Boolean(), nullable=True),
        sa.Column("needs_review", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("extraction_confidence", sa.Float(), nullable=True),
        sa.Column("provenance_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("validation_flags_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("corrected_description", sa.Text(), nullable=True),
        sa.Column("corrected_grade", sa.String(length=255), nullable=True),
        sa.Column("corrected_unit", sa.String(length=64), nullable=True),
        sa.Column("corrected_quantity", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("corrected_rate", sa.Numeric(precision=18, scale=4), nullable=True),
        sa.Column("corrected_amount", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("review_status", boq_review_status_ref, server_default="extracted", nullable=False),
        sa.Column("approved_quantity", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("approved_rate", sa.Numeric(precision=18, scale=4), nullable=True),
        sa.Column("approved_amount", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("reviewed_by", sa.UUID(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.UUID(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("row_index >= 0", name="ck_boq_line_items_row_index_non_negative"),
        sa.CheckConstraint("page_number IS NULL OR page_number >= 1", name="ck_boq_line_items_page_positive"),
        sa.CheckConstraint(
            "normalized_quantity IS NULL OR normalized_quantity >= 0",
            name="ck_boq_line_items_norm_qty_non_negative",
        ),
        sa.CheckConstraint(
            "normalized_rate IS NULL OR normalized_rate >= 0",
            name="ck_boq_line_items_norm_rate_non_negative",
        ),
        sa.CheckConstraint(
            "normalized_amount IS NULL OR normalized_amount >= 0",
            name="ck_boq_line_items_norm_amt_non_negative",
        ),
        sa.CheckConstraint(
            "corrected_quantity IS NULL OR corrected_quantity >= 0",
            name="ck_boq_line_items_corr_qty_non_negative",
        ),
        sa.CheckConstraint(
            "corrected_rate IS NULL OR corrected_rate >= 0",
            name="ck_boq_line_items_corr_rate_non_negative",
        ),
        sa.CheckConstraint(
            "corrected_amount IS NULL OR corrected_amount >= 0",
            name="ck_boq_line_items_corr_amt_non_negative",
        ),
        sa.CheckConstraint(
            "approved_quantity IS NULL OR approved_quantity >= 0",
            name="ck_boq_line_items_appr_qty_non_negative",
        ),
        sa.CheckConstraint(
            "approved_rate IS NULL OR approved_rate >= 0",
            name="ck_boq_line_items_appr_rate_non_negative",
        ),
        sa.CheckConstraint(
            "approved_amount IS NULL OR approved_amount >= 0",
            name="ck_boq_line_items_appr_amt_non_negative",
        ),
        sa.CheckConstraint(
            "extraction_confidence IS NULL OR (extraction_confidence >= 0 AND extraction_confidence <= 1)",
            name="ck_boq_line_items_confidence_range",
        ),
        sa.CheckConstraint(
            "review_status = 'approved' OR ("
            "approved_quantity IS NULL AND approved_rate IS NULL AND approved_amount IS NULL "
            "AND approved_by IS NULL AND approved_at IS NULL)",
            name="ck_boq_line_items_approved_only_when_approved",
        ),
        sa.CheckConstraint(
            "review_status != 'approved' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="ck_boq_line_items_approved_meta",
        ),
        sa.CheckConstraint(
            "review_status != 'rejected' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_boq_line_items_rejected_meta",
        ),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["approved_by"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["extraction_id", "project_id"],
            ["boq_extractions.id", "boq_extractions.project_id"],
            name="fk_boq_line_items_extraction_project",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "id",
            "extraction_id",
            "project_id",
            name="uq_boq_line_items_id_extraction_project",
        ),
        sa.UniqueConstraint("extraction_id", "row_index", name="uq_boq_line_items_extraction_row"),
    )
    op.create_index(
        "ix_boq_line_items_extraction_status",
        "boq_line_items",
        ["extraction_id", "review_status"],
    )
    op.create_index(
        "ix_boq_line_items_project_item_code",
        "boq_line_items",
        ["project_id", "item_code"],
    )
    op.create_index(
        "ix_boq_line_items_extraction_page",
        "boq_line_items",
        ["extraction_id", "page_number"],
    )
    op.create_index(
        "ix_boq_line_items_approved_downstream",
        "boq_line_items",
        ["project_id", "extraction_id"],
        postgresql_where=sa.text("review_status = 'approved'"),
    )

    op.create_table(
        "boq_summaries",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("extraction_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("original_items_sum_text", sa.Text(), nullable=True),
        sa.Column("original_subtotal_text", sa.Text(), nullable=True),
        sa.Column("original_gst_rate_text", sa.Text(), nullable=True),
        sa.Column("original_gst_amount_text", sa.Text(), nullable=True),
        sa.Column("original_grand_total_text", sa.Text(), nullable=True),
        sa.Column("normalized_items_sum", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("normalized_subtotal", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("normalized_gst_rate_pct", sa.Numeric(precision=6, scale=3), nullable=True),
        sa.Column("normalized_gst_amount", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("normalized_grand_total", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("subtotal_valid", sa.Boolean(), nullable=True),
        sa.Column("gst_valid", sa.Boolean(), nullable=True),
        sa.Column("grand_total_valid", sa.Boolean(), nullable=True),
        sa.Column(
            "reconciliation_status",
            boq_reconciliation_status,
            server_default="incomplete",
            nullable=False,
        ),
        sa.Column("provenance_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("reconciliation_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("corrected_subtotal", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("corrected_gst_rate_pct", sa.Numeric(precision=6, scale=3), nullable=True),
        sa.Column("corrected_gst_amount", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("corrected_grand_total", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("review_status", boq_review_status_ref, server_default="extracted", nullable=False),
        sa.Column("approved_subtotal", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("approved_gst_rate_pct", sa.Numeric(precision=6, scale=3), nullable=True),
        sa.Column("approved_gst_amount", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("approved_grand_total", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("reviewed_by", sa.UUID(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.UUID(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "normalized_items_sum IS NULL OR normalized_items_sum >= 0",
            name="ck_boq_summaries_norm_items_sum_non_negative",
        ),
        sa.CheckConstraint(
            "normalized_subtotal IS NULL OR normalized_subtotal >= 0",
            name="ck_boq_summaries_norm_subtotal_non_negative",
        ),
        sa.CheckConstraint(
            "normalized_gst_rate_pct IS NULL OR (normalized_gst_rate_pct >= 0 AND normalized_gst_rate_pct <= 100)",
            name="ck_boq_summaries_norm_gst_rate_range",
        ),
        sa.CheckConstraint(
            "normalized_gst_amount IS NULL OR normalized_gst_amount >= 0",
            name="ck_boq_summaries_norm_gst_amt_non_negative",
        ),
        sa.CheckConstraint(
            "normalized_grand_total IS NULL OR normalized_grand_total >= 0",
            name="ck_boq_summaries_norm_grand_total_non_negative",
        ),
        sa.CheckConstraint(
            "corrected_subtotal IS NULL OR corrected_subtotal >= 0",
            name="ck_boq_summaries_corr_subtotal_non_negative",
        ),
        sa.CheckConstraint(
            "corrected_gst_rate_pct IS NULL OR (corrected_gst_rate_pct >= 0 AND corrected_gst_rate_pct <= 100)",
            name="ck_boq_summaries_corr_gst_rate_range",
        ),
        sa.CheckConstraint(
            "corrected_gst_amount IS NULL OR corrected_gst_amount >= 0",
            name="ck_boq_summaries_corr_gst_amt_non_negative",
        ),
        sa.CheckConstraint(
            "corrected_grand_total IS NULL OR corrected_grand_total >= 0",
            name="ck_boq_summaries_corr_grand_total_non_negative",
        ),
        sa.CheckConstraint(
            "approved_subtotal IS NULL OR approved_subtotal >= 0",
            name="ck_boq_summaries_appr_subtotal_non_negative",
        ),
        sa.CheckConstraint(
            "approved_gst_rate_pct IS NULL OR (approved_gst_rate_pct >= 0 AND approved_gst_rate_pct <= 100)",
            name="ck_boq_summaries_appr_gst_rate_range",
        ),
        sa.CheckConstraint(
            "approved_gst_amount IS NULL OR approved_gst_amount >= 0",
            name="ck_boq_summaries_appr_gst_amt_non_negative",
        ),
        sa.CheckConstraint(
            "approved_grand_total IS NULL OR approved_grand_total >= 0",
            name="ck_boq_summaries_appr_grand_total_non_negative",
        ),
        sa.CheckConstraint(
            "review_status = 'approved' OR ("
            "approved_subtotal IS NULL AND approved_gst_rate_pct IS NULL "
            "AND approved_gst_amount IS NULL AND approved_grand_total IS NULL "
            "AND approved_by IS NULL AND approved_at IS NULL)",
            name="ck_boq_summaries_approved_only_when_approved",
        ),
        sa.CheckConstraint(
            "review_status != 'approved' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="ck_boq_summaries_approved_meta",
        ),
        sa.CheckConstraint(
            "review_status != 'rejected' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_boq_summaries_rejected_meta",
        ),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["approved_by"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["extraction_id", "project_id"],
            ["boq_extractions.id", "boq_extractions.project_id"],
            name="fk_boq_summaries_extraction_project",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("extraction_id", name="uq_boq_summaries_extraction"),
    )
    op.create_index(
        "ix_boq_summaries_project_reconciliation",
        "boq_summaries",
        ["project_id", "reconciliation_status"],
    )

    op.create_table(
        "boq_review_events",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("extraction_id", sa.UUID(), nullable=False),
        sa.Column("line_item_id", sa.UUID(), nullable=True),
        sa.Column("reviewer_id", sa.UUID(), nullable=False),
        sa.Column("event_type", boq_review_event_type, nullable=False),
        sa.Column("field_name", sa.String(length=100), nullable=True),
        sa.Column("original_value", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("corrected_value", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "event_type != 'field_corrected' OR ("
            "field_name IS NOT NULL AND length(btrim(field_name)) > 0 "
            "AND corrected_value IS NOT NULL)",
            name="ck_boq_review_events_correction_fields",
        ),
        sa.CheckConstraint(
            "event_type NOT IN ('item_approved', 'item_rejected') OR line_item_id IS NOT NULL",
            name="ck_boq_review_events_item_events_require_item",
        ),
        sa.CheckConstraint(
            "event_type NOT IN ('extraction_approved', 'extraction_rejected') OR line_item_id IS NULL",
            name="ck_boq_review_events_extraction_events_no_item",
        ),
        sa.ForeignKeyConstraint(["reviewer_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["extraction_id", "project_id"],
            ["boq_extractions.id", "boq_extractions.project_id"],
            name="fk_boq_review_events_extraction_project",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["line_item_id", "extraction_id", "project_id"],
            ["boq_line_items.id", "boq_line_items.extraction_id", "boq_line_items.project_id"],
            name="fk_boq_review_events_line_item_extraction_project",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_boq_review_events_extraction_time",
        "boq_review_events",
        ["extraction_id", "created_at"],
    )
    op.create_index(
        "ix_boq_review_events_line_item_time",
        "boq_review_events",
        ["line_item_id", "created_at"],
    )
    op.create_index(
        "ix_boq_review_events_project_reviewer",
        "boq_review_events",
        ["project_id", "reviewer_id", "created_at"],
    )

    # --- Database-level immutability & review-lifecycle enforcement triggers ---
    op.execute(
        """
        CREATE OR REPLACE FUNCTION reject_boq_review_event_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Table % is append-only: % operations are forbidden.', TG_TABLE_NAME, TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_boq_review_events_immutable
        BEFORE UPDATE OR DELETE ON boq_review_events
        FOR EACH ROW EXECUTE FUNCTION reject_boq_review_event_mutation();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION protect_boq_extraction_evidence()
        RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Table boq_extractions is immutable: DELETE is forbidden.';
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.project_id IS DISTINCT FROM OLD.project_id
               OR NEW.document_id IS DISTINCT FROM OLD.document_id
               OR NEW.document_version_id IS DISTINCT FROM OLD.document_version_id
               OR NEW.processing_job_id IS DISTINCT FROM OLD.processing_job_id
               OR NEW.extraction_generation IS DISTINCT FROM OLD.extraction_generation
               OR NEW.extraction_engine IS DISTINCT FROM OLD.extraction_engine
               OR NEW.extraction_status IS DISTINCT FROM OLD.extraction_status
               OR NEW.outcome_code IS DISTINCT FROM OLD.outcome_code
               OR NEW.validation_json IS DISTINCT FROM OLD.validation_json
               OR NEW.metadata_json IS DISTINCT FROM OLD.metadata_json
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'Original extraction evidence on boq_extractions is immutable.';
            END IF;
            IF NEW.review_status IS DISTINCT FROM OLD.review_status THEN
                IF NOT (
                    (OLD.review_status = 'extracted' AND NEW.review_status = 'under_review')
                    OR (OLD.review_status = 'under_review' AND NEW.review_status IN ('approved', 'rejected'))
                ) THEN
                    RAISE EXCEPTION 'Invalid boq_extractions review_status transition: % -> %',
                        OLD.review_status, NEW.review_status;
                END IF;
            END IF;
            IF OLD.review_status IN ('approved', 'rejected') AND (
                NEW.reviewed_by IS DISTINCT FROM OLD.reviewed_by
                OR NEW.reviewed_at IS DISTINCT FROM OLD.reviewed_at
                OR NEW.approved_by IS DISTINCT FROM OLD.approved_by
                OR NEW.approved_at IS DISTINCT FROM OLD.approved_at
                OR NEW.review_comment IS DISTINCT FROM OLD.review_comment
            ) THEN
                RAISE EXCEPTION 'Cannot modify finalized boq_extractions in status %.', OLD.review_status;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_boq_extractions_protect_evidence
        BEFORE UPDATE OR DELETE ON boq_extractions
        FOR EACH ROW EXECUTE FUNCTION protect_boq_extraction_evidence();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION protect_boq_line_item_evidence()
        RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Table boq_line_items is immutable: DELETE is forbidden.';
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.extraction_id IS DISTINCT FROM OLD.extraction_id
               OR NEW.project_id IS DISTINCT FROM OLD.project_id
               OR NEW.row_index IS DISTINCT FROM OLD.row_index
               OR NEW.page_number IS DISTINCT FROM OLD.page_number
               OR NEW.item_code IS DISTINCT FROM OLD.item_code
               OR NEW.original_description IS DISTINCT FROM OLD.original_description
               OR NEW.original_grade IS DISTINCT FROM OLD.original_grade
               OR NEW.original_unit IS DISTINCT FROM OLD.original_unit
               OR NEW.original_quantity IS DISTINCT FROM OLD.original_quantity
               OR NEW.original_rate IS DISTINCT FROM OLD.original_rate
               OR NEW.original_amount IS DISTINCT FROM OLD.original_amount
               OR NEW.normalized_quantity IS DISTINCT FROM OLD.normalized_quantity
               OR NEW.normalized_rate IS DISTINCT FROM OLD.normalized_rate
               OR NEW.normalized_amount IS DISTINCT FROM OLD.normalized_amount
               OR NEW.calculated_amount IS DISTINCT FROM OLD.calculated_amount
               OR NEW.amount_valid IS DISTINCT FROM OLD.amount_valid
               OR NEW.needs_review IS DISTINCT FROM OLD.needs_review
               OR NEW.extraction_confidence IS DISTINCT FROM OLD.extraction_confidence
               OR NEW.provenance_json IS DISTINCT FROM OLD.provenance_json
               OR NEW.validation_flags_json IS DISTINCT FROM OLD.validation_flags_json
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'Original extracted evidence on boq_line_items is immutable.';
            END IF;
            IF NEW.review_status IS DISTINCT FROM OLD.review_status THEN
                IF NOT (
                    (OLD.review_status = 'extracted' AND NEW.review_status = 'under_review')
                    OR (OLD.review_status = 'under_review' AND NEW.review_status IN ('approved', 'rejected'))
                ) THEN
                    RAISE EXCEPTION 'Invalid boq_line_items review_status transition: % -> %',
                        OLD.review_status, NEW.review_status;
                END IF;
            END IF;
            IF OLD.review_status IN ('approved', 'rejected') AND (
                NEW.corrected_description IS DISTINCT FROM OLD.corrected_description
                OR NEW.corrected_grade IS DISTINCT FROM OLD.corrected_grade
                OR NEW.corrected_unit IS DISTINCT FROM OLD.corrected_unit
                OR NEW.corrected_quantity IS DISTINCT FROM OLD.corrected_quantity
                OR NEW.corrected_rate IS DISTINCT FROM OLD.corrected_rate
                OR NEW.corrected_amount IS DISTINCT FROM OLD.corrected_amount
                OR NEW.approved_quantity IS DISTINCT FROM OLD.approved_quantity
                OR NEW.approved_rate IS DISTINCT FROM OLD.approved_rate
                OR NEW.approved_amount IS DISTINCT FROM OLD.approved_amount
            ) THEN
                RAISE EXCEPTION 'Cannot modify finalized boq_line_items in status %.', OLD.review_status;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_boq_line_items_protect_evidence
        BEFORE UPDATE OR DELETE ON boq_line_items
        FOR EACH ROW EXECUTE FUNCTION protect_boq_line_item_evidence();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION protect_boq_summary_evidence()
        RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Table boq_summaries is immutable: DELETE is forbidden.';
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.extraction_id IS DISTINCT FROM OLD.extraction_id
               OR NEW.project_id IS DISTINCT FROM OLD.project_id
               OR NEW.original_items_sum_text IS DISTINCT FROM OLD.original_items_sum_text
               OR NEW.original_subtotal_text IS DISTINCT FROM OLD.original_subtotal_text
               OR NEW.original_gst_rate_text IS DISTINCT FROM OLD.original_gst_rate_text
               OR NEW.original_gst_amount_text IS DISTINCT FROM OLD.original_gst_amount_text
               OR NEW.original_grand_total_text IS DISTINCT FROM OLD.original_grand_total_text
               OR NEW.normalized_items_sum IS DISTINCT FROM OLD.normalized_items_sum
               OR NEW.normalized_subtotal IS DISTINCT FROM OLD.normalized_subtotal
               OR NEW.normalized_gst_rate_pct IS DISTINCT FROM OLD.normalized_gst_rate_pct
               OR NEW.normalized_gst_amount IS DISTINCT FROM OLD.normalized_gst_amount
               OR NEW.normalized_grand_total IS DISTINCT FROM OLD.normalized_grand_total
               OR NEW.subtotal_valid IS DISTINCT FROM OLD.subtotal_valid
               OR NEW.gst_valid IS DISTINCT FROM OLD.gst_valid
               OR NEW.grand_total_valid IS DISTINCT FROM OLD.grand_total_valid
               OR NEW.reconciliation_status IS DISTINCT FROM OLD.reconciliation_status
               OR NEW.provenance_json IS DISTINCT FROM OLD.provenance_json
               OR NEW.reconciliation_json IS DISTINCT FROM OLD.reconciliation_json
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'Original extracted evidence on boq_summaries is immutable.';
            END IF;
            IF NEW.review_status IS DISTINCT FROM OLD.review_status THEN
                IF NOT (
                    (OLD.review_status = 'extracted' AND NEW.review_status = 'under_review')
                    OR (OLD.review_status = 'under_review' AND NEW.review_status IN ('approved', 'rejected'))
                ) THEN
                    RAISE EXCEPTION 'Invalid boq_summaries review_status transition: % -> %',
                        OLD.review_status, NEW.review_status;
                END IF;
            END IF;
            IF OLD.review_status IN ('approved', 'rejected') AND (
                NEW.corrected_subtotal IS DISTINCT FROM OLD.corrected_subtotal
                OR NEW.corrected_gst_rate_pct IS DISTINCT FROM OLD.corrected_gst_rate_pct
                OR NEW.corrected_gst_amount IS DISTINCT FROM OLD.corrected_gst_amount
                OR NEW.corrected_grand_total IS DISTINCT FROM OLD.corrected_grand_total
                OR NEW.approved_subtotal IS DISTINCT FROM OLD.approved_subtotal
                OR NEW.approved_gst_rate_pct IS DISTINCT FROM OLD.approved_gst_rate_pct
                OR NEW.approved_gst_amount IS DISTINCT FROM OLD.approved_gst_amount
                OR NEW.approved_grand_total IS DISTINCT FROM OLD.approved_grand_total
            ) THEN
                RAISE EXCEPTION 'Cannot modify finalized boq_summaries in status %.', OLD.review_status;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_boq_summaries_protect_evidence
        BEFORE UPDATE OR DELETE ON boq_summaries
        FOR EACH ROW EXECUTE FUNCTION protect_boq_summary_evidence();
        """
    )


def downgrade() -> None:
    """Drop BOQ triggers, functions, tables, enums, and added supporting unique constraints."""
    op.execute("DROP TRIGGER IF EXISTS trg_boq_summaries_protect_evidence ON boq_summaries;")
    op.execute("DROP FUNCTION IF EXISTS protect_boq_summary_evidence();")
    op.execute("DROP TRIGGER IF EXISTS trg_boq_line_items_protect_evidence ON boq_line_items;")
    op.execute("DROP FUNCTION IF EXISTS protect_boq_line_item_evidence();")
    op.execute("DROP TRIGGER IF EXISTS trg_boq_extractions_protect_evidence ON boq_extractions;")
    op.execute("DROP FUNCTION IF EXISTS protect_boq_extraction_evidence();")
    op.execute("DROP TRIGGER IF EXISTS trg_boq_review_events_immutable ON boq_review_events;")
    op.execute("DROP FUNCTION IF EXISTS reject_boq_review_event_mutation();")

    op.drop_index("ix_boq_review_events_project_reviewer", table_name="boq_review_events")
    op.drop_index("ix_boq_review_events_line_item_time", table_name="boq_review_events")
    op.drop_index("ix_boq_review_events_extraction_time", table_name="boq_review_events")
    op.drop_table("boq_review_events")

    op.drop_index("ix_boq_summaries_project_reconciliation", table_name="boq_summaries")
    op.drop_table("boq_summaries")

    op.drop_index("ix_boq_line_items_approved_downstream", table_name="boq_line_items")
    op.drop_index("ix_boq_line_items_extraction_page", table_name="boq_line_items")
    op.drop_index("ix_boq_line_items_project_item_code", table_name="boq_line_items")
    op.drop_index("ix_boq_line_items_extraction_status", table_name="boq_line_items")
    op.drop_table("boq_line_items")

    op.drop_index("ix_boq_extractions_project_approved", table_name="boq_extractions")
    op.drop_index("ix_boq_extractions_project_outcome", table_name="boq_extractions")
    op.drop_index("ix_boq_extractions_version_gen", table_name="boq_extractions")
    op.drop_index("ix_boq_extractions_project_review", table_name="boq_extractions")
    op.drop_table("boq_extractions")

    bind = op.get_bind()
    for enum_name in (
        "boq_reconciliation_status",
        "boq_review_event_type",
        "boq_review_status",
    ):
        sa.Enum(name=enum_name).drop(bind, checkfirst=True)

    op.drop_constraint(
        "uq_document_processing_jobs_id_version_generation",
        "document_processing_jobs",
        type_="unique",
    )
    op.drop_constraint(
        "uq_document_versions_id_doc_project",
        "document_versions",
        type_="unique",
    )
