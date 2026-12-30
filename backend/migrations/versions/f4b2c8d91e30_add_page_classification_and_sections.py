"""add page classification and document sections tables (Phase 7D)

Revision ID: f4b2c8d91e30
Revises: e5c8b1a93f14
Create Date: 2026-12-29 10:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f4b2c8d91e30"
down_revision: Union[str, Sequence[str], None] = "e5c8b1a93f14"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_CATEGORIES = (
    "BOQ",
    "INVOICE",
    "PAYMENT_CERTIFICATE",
    "QUOTATION",
    "ARCHITECTURAL",
    "STRUCTURAL",
    "MEP",
    "SPECIFICATION",
    "UNKNOWN",
    "NEEDS_REVIEW",
)
_REVIEW_STATUSES = ("auto", "needs_review", "confirmed", "overridden")


def upgrade() -> None:
    bind = op.get_bind()

    # 1) Supporting composite unique constraint on document_pages for strict page/version FK.
    op.create_unique_constraint(
        "uq_document_pages_id_version",
        "document_pages",
        ["id", "document_version_id"],
    )

    # 2) PostgreSQL enums.
    cls_cat_enum = postgresql.ENUM(*_CATEGORIES, name="page_classification_category", create_type=False)
    cls_rev_enum = postgresql.ENUM(*_REVIEW_STATUSES, name="page_classification_review_status", create_type=False)
    cls_cat_enum.create(bind, checkfirst=True)
    cls_rev_enum.create(bind, checkfirst=True)

    # 3) page_classifications table.
    op.create_table(
        "page_classifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_page_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=False),
        sa.Column("classifier_generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("predicted_category", cls_cat_enum, nullable=False),
        sa.Column("raw_score", sa.Float(), nullable=False),
        sa.Column("score_is_calibrated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("runner_up_category", cls_cat_enum, nullable=True),
        sa.Column("runner_up_score", sa.Float(), nullable=True),
        sa.Column(
            "evidence_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("classifier_version", sa.String(length=64), nullable=False),
        sa.Column("classification_method", sa.String(length=64), nullable=False),
        sa.Column("decision_reason", sa.String(length=100), nullable=False),
        sa.Column("review_status", cls_rev_enum, nullable=False, server_default="auto"),
        sa.Column("human_override_category", cls_cat_enum, nullable=True),
        sa.Column(
            "reviewer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("override_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "document_page_id",
            "classifier_generation",
            name="uq_page_classifications_page_generation",
        ),
        sa.CheckConstraint("page_number >= 1", name="ck_page_classifications_page_number_positive"),
        sa.CheckConstraint("classifier_generation >= 1", name="ck_page_classifications_generation_positive"),
        sa.CheckConstraint("raw_score >= 0", name="ck_page_classifications_raw_score_non_negative"),
        sa.CheckConstraint(
            "runner_up_score IS NULL OR runner_up_score >= 0",
            name="ck_page_classifications_runner_up_score_non_negative",
        ),
        sa.CheckConstraint(
            "review_status != 'overridden' OR (human_override_category IS NOT NULL AND reviewer_id IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_page_classifications_override_meta",
        ),
        sa.CheckConstraint(
            "review_status != 'confirmed' OR (reviewer_id IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_page_classifications_confirmed_meta",
        ),
        sa.ForeignKeyConstraint(
            ["document_version_id", "document_id", "project_id"],
            [
                "document_versions.id",
                "document_versions.document_id",
                "document_versions.project_id",
            ],
            name="fk_page_classifications_version_doc_project",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["document_page_id", "document_version_id"],
            ["document_pages.id", "document_pages.document_version_id"],
            name="fk_page_classifications_page_version",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "uq_page_classifications_active_page",
        "page_classifications",
        ["document_page_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )
    op.create_index(
        "ix_page_classifications_project_category",
        "page_classifications",
        ["project_id", "predicted_category"],
    )
    op.create_index(
        "ix_page_classifications_version_gen_page",
        "page_classifications",
        ["document_version_id", "classifier_generation", "page_number"],
    )
    op.create_index(
        "ix_page_classifications_project_review",
        "page_classifications",
        ["project_id", "review_status"],
    )

    # 4) page_classification_review_events (strictly append-only).
    op.create_table(
        "page_classification_review_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "page_classification_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("page_classifications.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("previous_category", cls_cat_enum, nullable=False),
        sa.Column("new_category", cls_cat_enum, nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "reviewer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "event_type IN ('confirmed', 'overridden')",
            name="ck_page_cls_review_events_type",
        ),
    )
    op.create_index(
        "ix_page_cls_review_events_classification",
        "page_classification_review_events",
        ["page_classification_id", "created_at"],
    )

    # 5) document_sections table.
    op.create_table(
        "document_sections",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("classifier_generation", sa.Integer(), nullable=False),
        sa.Column("section_index", sa.Integer(), nullable=False),
        sa.Column("category", cls_cat_enum, nullable=False),
        sa.Column("start_page", sa.Integer(), nullable=False),
        sa.Column("end_page", sa.Integer(), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="auto"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "document_version_id",
            "classifier_generation",
            "section_index",
            name="uq_document_sections_version_gen_index",
        ),
        sa.CheckConstraint("classifier_generation >= 1", name="ck_document_sections_gen_positive"),
        sa.CheckConstraint("section_index >= 1", name="ck_document_sections_index_positive"),
        sa.CheckConstraint("start_page >= 1", name="ck_document_sections_start_positive"),
        sa.CheckConstraint("end_page >= start_page", name="ck_document_sections_page_order"),
        sa.CheckConstraint(
            "page_count = end_page - start_page + 1",
            name="ck_document_sections_page_count_match",
        ),
        sa.CheckConstraint("source IN ('auto', 'human')", name="ck_document_sections_source"),
        sa.ForeignKeyConstraint(
            ["document_version_id", "document_id", "project_id"],
            [
                "document_versions.id",
                "document_versions.document_id",
                "document_versions.project_id",
            ],
            name="fk_document_sections_version_doc_project",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_document_sections_project_category",
        "document_sections",
        ["project_id", "category"],
    )

    # 6) Immutability triggers preserving original predictions and review history.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION protect_page_classification_prediction()
        RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Table page_classifications is protected: DELETE is forbidden.';
            END IF;

            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.project_id IS DISTINCT FROM OLD.project_id
               OR NEW.document_id IS DISTINCT FROM OLD.document_id
               OR NEW.document_version_id IS DISTINCT FROM OLD.document_version_id
               OR NEW.document_page_id IS DISTINCT FROM OLD.document_page_id
               OR NEW.page_number IS DISTINCT FROM OLD.page_number
               OR NEW.classifier_generation IS DISTINCT FROM OLD.classifier_generation
               OR NEW.predicted_category IS DISTINCT FROM OLD.predicted_category
               OR NEW.raw_score IS DISTINCT FROM OLD.raw_score
               OR NEW.score_is_calibrated IS DISTINCT FROM OLD.score_is_calibrated
               OR NEW.runner_up_category IS DISTINCT FROM OLD.runner_up_category
               OR NEW.runner_up_score IS DISTINCT FROM OLD.runner_up_score
               OR NEW.evidence_json IS DISTINCT FROM OLD.evidence_json
               OR NEW.classifier_version IS DISTINCT FROM OLD.classifier_version
               OR NEW.classification_method IS DISTINCT FROM OLD.classification_method
               OR NEW.decision_reason IS DISTINCT FROM OLD.decision_reason
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'Original prediction fields on page_classifications are immutable.';
            END IF;

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        CREATE TRIGGER trg_protect_page_classification_prediction
        BEFORE UPDATE OR DELETE ON page_classifications
        FOR EACH ROW
        EXECUTE FUNCTION protect_page_classification_prediction();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION protect_page_classification_review_events()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Table page_classification_review_events is append-only: % is forbidden.', TG_OP;
        END;
        $$ LANGUAGE plpgsql;

        CREATE TRIGGER trg_page_classification_review_events_immutable
        BEFORE UPDATE OR DELETE ON page_classification_review_events
        FOR EACH ROW
        EXECUTE FUNCTION protect_page_classification_review_events();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_page_classification_review_events_immutable ON page_classification_review_events;")
    op.execute("DROP FUNCTION IF EXISTS protect_page_classification_review_events();")
    op.execute("DROP TRIGGER IF EXISTS trg_protect_page_classification_prediction ON page_classifications;")
    op.execute("DROP FUNCTION IF EXISTS protect_page_classification_prediction();")
    op.drop_index("ix_document_sections_project_category", table_name="document_sections")
    op.drop_table("document_sections")
    op.drop_index("ix_page_cls_review_events_classification", table_name="page_classification_review_events")
    op.drop_table("page_classification_review_events")
    op.drop_index("ix_page_classifications_project_review", table_name="page_classifications")
    op.drop_index("ix_page_classifications_version_gen_page", table_name="page_classifications")
    op.drop_index("ix_page_classifications_project_category", table_name="page_classifications")
    op.drop_index("uq_page_classifications_active_page", table_name="page_classifications")
    op.drop_table("page_classifications")
    op.execute("DROP TYPE IF EXISTS page_classification_review_status;")
    op.execute("DROP TYPE IF EXISTS page_classification_category;")
    op.drop_constraint("uq_document_pages_id_version", "document_pages", type_="unique")
