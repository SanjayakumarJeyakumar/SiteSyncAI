"""add progress engine foundation tables

Revision ID: e9b4c2d71a08
Revises: d4a8e1b92f31
Create Date: 2026-12-24 15:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "e9b4c2d71a08"
down_revision: Union[str, Sequence[str], None] = "d4a8e1b92f31"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add referenced BIM unique keys, 7 progress tables, constraints, indexes, and immutability triggers."""
    # Supporting composite unique keys on existing BIM tables (purely additive).
    op.create_unique_constraint("uq_bim_models_id_project", "bim_models", ["id", "project_id"])
    op.create_unique_constraint("uq_bim_model_versions_id_model", "bim_model_versions", ["id", "bim_model_id"])
    op.create_unique_constraint("uq_bim_elements_id_version", "bim_elements", ["id", "bim_model_version_id"])

    baseline_status = sa.Enum("draft", "approved", "superseded", name="progress_baseline_status")
    progress_unit = sa.Enum("m3", "m2", "m", "count", name="progress_unit")
    quantity_source = sa.Enum(
        "qto_net_volume",
        "qto_net_area",
        "qto_net_side_area",
        "qto_length",
        "count",
        "manual_boq",
        "missing",
        name="progress_quantity_source",
    )
    operational_status = sa.Enum(
        "not_started",
        "in_progress",
        "completed",
        "blocked",
        "unverified",
        name="element_operational_status",
    )
    evidence_outcome = sa.Enum(
        "unobserved",
        "insufficient_evidence",
        "blocked",
        "verified_zero",
        "verified_partial",
        "verified_complete",
        name="progress_evidence_outcome",
    )
    review_decision = sa.Enum("accepted", "rejected", "superseded", name="progress_review_decision")
    verification_method = sa.Enum(
        "manual_field",
        "manual_photo",
        "cv_assisted",
        "hybrid",
        name="progress_verification_method",
    )

    op.create_table(
        "progress_baselines",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("bim_model_id", sa.UUID(), nullable=False),
        sa.Column("bim_model_version_id", sa.UUID(), nullable=False),
        sa.Column("baseline_scope", sa.String(length=64), server_default="default", nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("status", baseline_status, server_default="draft", nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("approved_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("revision_number >= 1", name="ck_progress_baselines_revision_positive"),
        sa.CheckConstraint("length(btrim(baseline_scope)) > 0", name="ck_progress_baselines_scope_non_empty"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["bim_model_id", "project_id"],
            ["bim_models.id", "bim_models.project_id"],
            name="fk_progress_baselines_model_project",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["bim_model_version_id", "bim_model_id"],
            ["bim_model_versions.id", "bim_model_versions.bim_model_id"],
            name="fk_progress_baselines_version_model",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["approved_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "project_id", "bim_model_version_id", name="uq_progress_baselines_id_project_version"),
        sa.UniqueConstraint(
            "project_id",
            "bim_model_id",
            "baseline_scope",
            "revision_number",
            name="uq_progress_baselines_scope_revision",
        ),
    )
    op.create_index(
        "uq_progress_baselines_active_approved",
        "progress_baselines",
        ["project_id", "bim_model_id", "baseline_scope"],
        unique=True,
        postgresql_where=sa.text("status = 'approved'"),
    )
    op.create_index(
        "ix_progress_baselines_lookup",
        "progress_baselines",
        ["project_id", "bim_model_id", "baseline_scope", "status"],
    )

    op.create_table(
        "work_packages",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("baseline_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("bim_model_version_id", sa.UUID(), nullable=False),
        sa.Column("zone_id", sa.UUID(), nullable=True),
        sa.Column("code", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("unit", progress_unit, nullable=False),
        sa.Column("weight", sa.Numeric(precision=7, scale=4), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_included_in_rollup", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("weight >= 0 AND weight <= 100", name="ck_work_packages_weight_range"),
        sa.ForeignKeyConstraint(
            ["baseline_id", "project_id", "bim_model_version_id"],
            ["progress_baselines.id", "progress_baselines.project_id", "progress_baselines.bim_model_version_id"],
            name="fk_work_packages_baseline_project_version",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["zone_id"], ["construction_zones.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "bim_model_version_id", "unit", name="uq_work_packages_id_version_unit"),
        sa.UniqueConstraint("id", "unit", name="uq_work_packages_id_unit"),
        sa.UniqueConstraint("baseline_id", "code", name="uq_work_packages_baseline_code"),
    )
    op.create_index("ix_work_packages_baseline_active", "work_packages", ["baseline_id", "is_active"])

    # Reuse the already-created enum type for work_package_elements.unit
    progress_unit_ref = postgresql.ENUM("m3", "m2", "m", "count", name="progress_unit", create_type=False)

    op.create_table(
        "work_package_elements",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("work_package_id", sa.UUID(), nullable=False),
        sa.Column("bim_model_version_id", sa.UUID(), nullable=False),
        sa.Column("bim_element_id", sa.UUID(), nullable=False),
        sa.Column("source_quantity", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("source_unit", sa.String(length=16), nullable=True),
        sa.Column("conversion_factor", sa.Numeric(precision=18, scale=9), nullable=True),
        sa.Column("baseline_quantity", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("unit", progress_unit_ref, nullable=False),
        sa.Column("quantity_source", quantity_source, nullable=False),
        sa.Column("source_property_name", sa.String(length=100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "conversion_factor IS NULL OR conversion_factor > 0",
            name="ck_work_package_elements_conversion_positive",
        ),
        sa.CheckConstraint(
            "baseline_quantity IS NULL OR baseline_quantity >= 0",
            name="ck_work_package_elements_baseline_qty_non_negative",
        ),
        sa.CheckConstraint(
            "source_quantity IS NULL OR source_quantity >= 0",
            name="ck_work_package_elements_source_qty_non_negative",
        ),
        sa.CheckConstraint(
            "quantity_source <> 'missing' OR (source_quantity IS NULL AND baseline_quantity IS NULL)",
            name="ck_work_package_elements_missing_null_qty",
        ),
        sa.CheckConstraint(
            "quantity_source = 'missing' OR baseline_quantity IS NOT NULL",
            name="ck_work_package_elements_non_missing_requires_qty",
        ),
        sa.ForeignKeyConstraint(
            ["work_package_id", "bim_model_version_id", "unit"],
            ["work_packages.id", "work_packages.bim_model_version_id", "work_packages.unit"],
            name="fk_wpe_package_version_unit",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["bim_element_id", "bim_model_version_id"],
            ["bim_elements.id", "bim_elements.bim_model_version_id"],
            name="fk_wpe_element_version",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("work_package_id", "bim_element_id", name="uq_work_package_elements_package_element"),
    )
    op.create_index("ix_wpe_package_version", "work_package_elements", ["work_package_id", "bim_model_version_id"])
    op.create_index("ix_wpe_bim_element_id", "work_package_elements", ["bim_element_id"])

    op.create_table(
        "progress_evidence",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("work_package_element_id", sa.UUID(), nullable=False),
        sa.Column("inspection_id", sa.UUID(), nullable=True),
        sa.Column("project_file_id", sa.UUID(), nullable=True),
        sa.Column("inference_job_id", sa.UUID(), nullable=True),
        sa.Column("cv_object_id", sa.String(length=64), nullable=True),
        sa.Column("cv_label", sa.String(length=100), nullable=True),
        sa.Column("cv_confidence", sa.Numeric(precision=5, scale=4), nullable=True),
        sa.Column("observed_status", evidence_outcome, nullable=False),
        sa.Column("observed_fraction", sa.Numeric(precision=6, scale=5), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("dedupe_key", sa.String(length=128), nullable=True),
        sa.Column("supersedes_evidence_id", sa.UUID(), nullable=True),
        sa.Column("recorded_by", sa.UUID(), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "observed_fraction IS NULL OR (observed_fraction >= 0 AND observed_fraction <= 1)",
            name="ck_progress_evidence_fraction_range",
        ),
        sa.CheckConstraint(
            "cv_confidence IS NULL OR (cv_confidence >= 0 AND cv_confidence <= 1)",
            name="ck_progress_evidence_cv_confidence_range",
        ),
        sa.CheckConstraint(
            "supersedes_evidence_id IS NULL OR supersedes_evidence_id <> id",
            name="ck_progress_evidence_no_self_supersede",
        ),
        sa.CheckConstraint(
            "observed_status <> 'verified_zero' OR observed_fraction = 0",
            name="ck_progress_evidence_verified_zero_fraction",
        ),
        sa.CheckConstraint(
            "observed_status <> 'verified_complete' OR observed_fraction = 1",
            name="ck_progress_evidence_verified_complete_fraction",
        ),
        sa.CheckConstraint(
            "observed_status <> 'verified_partial' OR (observed_fraction > 0 AND observed_fraction < 1)",
            name="ck_progress_evidence_verified_partial_fraction",
        ),
        sa.CheckConstraint(
            "observed_status NOT IN ('blocked', 'insufficient_evidence', 'unobserved') OR observed_fraction IS NULL",
            name="ck_progress_evidence_non_measurement_null_fraction",
        ),
        sa.ForeignKeyConstraint(["work_package_element_id"], ["work_package_elements.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["inspection_id"], ["inspections.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["project_file_id"], ["project_files.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["inference_job_id"], ["inference_jobs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["recorded_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["supersedes_evidence_id", "work_package_element_id"],
            ["progress_evidence.id", "progress_evidence.work_package_element_id"],
            name="fk_progress_evidence_supersedes_same_wpe",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "work_package_element_id", name="uq_progress_evidence_id_wpe"),
        sa.UniqueConstraint("work_package_element_id", "dedupe_key", name="uq_progress_evidence_wpe_dedupe_key"),
    )
    op.create_index("ix_progress_evidence_wpe_observed", "progress_evidence", ["work_package_element_id", "observed_at"])
    op.create_index("ix_progress_evidence_inspection_id", "progress_evidence", ["inspection_id"])
    op.create_index("ix_progress_evidence_project_file_id", "progress_evidence", ["project_file_id"])
    op.create_index("ix_progress_evidence_inference_job_id", "progress_evidence", ["inference_job_id"])

    op.create_table(
        "element_progress",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("work_package_element_id", sa.UUID(), nullable=False),
        sa.Column("operational_status", operational_status, server_default="unverified", nullable=False),
        sa.Column("last_verified_completion_fraction", sa.Numeric(precision=6, scale=5), nullable=True),
        sa.Column("last_verified_completed_quantity", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("last_accepted_evidence_id", sa.UUID(), nullable=True),
        sa.Column("last_measurement_evidence_id", sa.UUID(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "last_verified_completion_fraction IS NULL OR (last_verified_completion_fraction >= 0 AND last_verified_completion_fraction <= 1)",
            name="ck_element_progress_fraction_range",
        ),
        sa.CheckConstraint(
            "last_verified_completed_quantity IS NULL OR last_verified_completed_quantity >= 0",
            name="ck_element_progress_completed_qty_non_negative",
        ),
        sa.ForeignKeyConstraint(["work_package_element_id"], ["work_package_elements.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["last_accepted_evidence_id"], ["progress_evidence.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["last_measurement_evidence_id"], ["progress_evidence.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("work_package_element_id"),
    )

    op.create_table(
        "progress_evidence_reviews",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("evidence_id", sa.UUID(), nullable=False),
        sa.Column("review_seq", sa.Integer(), nullable=False),
        sa.Column("decision", review_decision, nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("verification_method", verification_method, nullable=False),
        sa.Column("reviewed_by", sa.UUID(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("review_seq >= 1", name="ck_progress_evidence_reviews_seq_positive"),
        sa.ForeignKeyConstraint(["evidence_id"], ["progress_evidence.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("evidence_id", "review_seq", name="uq_progress_evidence_reviews_evidence_seq"),
    )

    op.create_table(
        "progress_snapshots",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("baseline_id", sa.UUID(), nullable=False),
        sa.Column("work_package_id", sa.UUID(), nullable=True),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column("actual_pct", sa.Numeric(precision=7, scale=4), nullable=False),
        sa.Column("coverage_pct", sa.Numeric(precision=7, scale=4), nullable=False),
        sa.Column("baseline_quantity", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("verified_quantity", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("unverified_quantity", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("calculation_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("actual_pct >= 0 AND actual_pct <= 100", name="ck_progress_snapshots_actual_pct_range"),
        sa.CheckConstraint("coverage_pct >= 0 AND coverage_pct <= 100", name="ck_progress_snapshots_coverage_pct_range"),
        sa.CheckConstraint("baseline_quantity IS NULL OR baseline_quantity >= 0", name="ck_progress_snapshots_baseline_qty_non_negative"),
        sa.CheckConstraint("verified_quantity IS NULL OR verified_quantity >= 0", name="ck_progress_snapshots_verified_qty_non_negative"),
        sa.CheckConstraint("unverified_quantity IS NULL OR unverified_quantity >= 0", name="ck_progress_snapshots_unverified_qty_non_negative"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["baseline_id"], ["progress_baselines.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["work_package_id"], ["work_packages.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_progress_snapshots_baseline_date",
        "progress_snapshots",
        ["baseline_id", "snapshot_date"],
        unique=True,
        postgresql_where=sa.text("work_package_id IS NULL"),
    )
    op.create_index(
        "uq_progress_snapshots_package_date",
        "progress_snapshots",
        ["baseline_id", "work_package_id", "snapshot_date"],
        unique=True,
        postgresql_where=sa.text("work_package_id IS NOT NULL"),
    )
    op.create_index(
        "ix_progress_snapshots_project_baseline_time",
        "progress_snapshots",
        ["project_id", "baseline_id", "snapshot_date"],
    )

    # Append-only immutability trigger function (no undocumented bypasses).
    op.execute(
        """
        CREATE OR REPLACE FUNCTION reject_progress_audit_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Table % is append-only: % operations are forbidden.', TG_TABLE_NAME, TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_progress_evidence_immutable
        BEFORE UPDATE OR DELETE ON progress_evidence
        FOR EACH ROW EXECUTE FUNCTION reject_progress_audit_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_progress_evidence_reviews_immutable
        BEFORE UPDATE OR DELETE ON progress_evidence_reviews
        FOR EACH ROW EXECUTE FUNCTION reject_progress_audit_mutation();
        """
    )


def downgrade() -> None:
    """Drop immutability triggers, 7 progress tables, enums, and added BIM unique keys."""
    op.execute("DROP TRIGGER IF EXISTS trg_progress_evidence_reviews_immutable ON progress_evidence_reviews;")
    op.execute("DROP TRIGGER IF EXISTS trg_progress_evidence_immutable ON progress_evidence;")
    op.execute("DROP FUNCTION IF EXISTS reject_progress_audit_mutation();")

    op.drop_index("ix_progress_snapshots_project_baseline_time", table_name="progress_snapshots")
    op.drop_index("uq_progress_snapshots_package_date", table_name="progress_snapshots")
    op.drop_index("uq_progress_snapshots_baseline_date", table_name="progress_snapshots")
    op.drop_table("progress_snapshots")

    op.drop_table("progress_evidence_reviews")
    op.drop_table("element_progress")

    op.drop_index("ix_progress_evidence_inference_job_id", table_name="progress_evidence")
    op.drop_index("ix_progress_evidence_project_file_id", table_name="progress_evidence")
    op.drop_index("ix_progress_evidence_inspection_id", table_name="progress_evidence")
    op.drop_index("ix_progress_evidence_wpe_observed", table_name="progress_evidence")
    op.drop_table("progress_evidence")

    op.drop_index("ix_wpe_bim_element_id", table_name="work_package_elements")
    op.drop_index("ix_wpe_package_version", table_name="work_package_elements")
    op.drop_table("work_package_elements")

    op.drop_index("ix_work_packages_baseline_active", table_name="work_packages")
    op.drop_table("work_packages")

    op.drop_index("ix_progress_baselines_lookup", table_name="progress_baselines")
    op.drop_index("uq_progress_baselines_active_approved", table_name="progress_baselines")
    op.drop_table("progress_baselines")

    bind = op.get_bind()
    for enum_name in (
        "progress_verification_method",
        "progress_review_decision",
        "progress_evidence_outcome",
        "element_operational_status",
        "progress_quantity_source",
        "progress_unit",
        "progress_baseline_status",
    ):
        sa.Enum(name=enum_name).drop(bind, checkfirst=True)

    op.drop_constraint("uq_bim_elements_id_version", "bim_elements", type_="unique")
    op.drop_constraint("uq_bim_model_versions_id_model", "bim_model_versions", type_="unique")
    op.drop_constraint("uq_bim_models_id_project", "bim_models", type_="unique")
