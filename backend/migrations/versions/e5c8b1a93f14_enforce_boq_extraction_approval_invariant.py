"""enforce BOQ extraction approval invariants in PostgreSQL trigger

Revision ID: e5c8b1a93f14
Revises: d2f6a9b41e07
Create Date: 2026-12-28 16:23:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "e5c8b1a93f14"
down_revision: Union[str, Sequence[str], None] = "d2f6a9b41e07"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Harden protect_boq_extraction_evidence() to enforce approval invariants at DB level."""
    op.execute(
        """
        CREATE OR REPLACE FUNCTION protect_boq_extraction_evidence()
        RETURNS trigger AS $$
        DECLARE
            v_total_items integer;
            v_unapproved_items integer;
            v_summary_status boq_review_status;
            v_authorized boolean;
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

            IF NEW.review_status = 'approved' AND OLD.review_status IS DISTINCT FROM 'approved' THEN
                -- Enforce project-role authorization even for direct DB updates.
                SELECT EXISTS (
                    SELECT 1 FROM projects p
                    WHERE p.id = NEW.project_id AND p.owner_id = NEW.approved_by
                ) OR EXISTS (
                    SELECT 1 FROM project_members pm
                    WHERE pm.project_id = NEW.project_id
                      AND pm.user_id = NEW.approved_by
                      AND pm.role IN ('admin', 'engineer')
                ) INTO v_authorized;

                IF NOT v_authorized THEN
                    RAISE EXCEPTION 'User % is not authorized to approve boq_extractions % in project %.',
                        NEW.approved_by, NEW.id, NEW.project_id;
                END IF;

                -- Lock child rows in SHARE mode so concurrent item/summary updates cannot race approval.
                PERFORM 1 FROM boq_line_items WHERE extraction_id = NEW.id ORDER BY row_index FOR SHARE;
                SELECT COUNT(*),
                       COUNT(*) FILTER (WHERE review_status != 'approved')
                INTO v_total_items, v_unapproved_items
                FROM boq_line_items
                WHERE extraction_id = NEW.id;

                IF v_unapproved_items > 0 THEN
                    RAISE EXCEPTION 'Cannot approve boq_extractions %: % of % line item(s) are not approved.',
                        NEW.id, v_unapproved_items, v_total_items;
                END IF;

                SELECT review_status
                INTO v_summary_status
                FROM boq_summaries
                WHERE extraction_id = NEW.id
                FOR SHARE;

                IF FOUND AND v_summary_status != 'approved' THEN
                    RAISE EXCEPTION 'Cannot approve boq_extractions %: summary review_status is %, expected approved.',
                        NEW.id, v_summary_status;
                END IF;
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )


def downgrade() -> None:
    """Restore Phase 4 protect_boq_extraction_evidence() definition."""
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
