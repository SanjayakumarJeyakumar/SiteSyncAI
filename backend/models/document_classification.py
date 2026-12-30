"""SQLAlchemy models for Phase 7D page-level classification and document section grouping.

Design principles:
- Strict project, document, version, and page isolation via composite foreign keys.
- Original classifier predictions (category, raw_score, evidence, version) are protected
  by PostgreSQL triggers against UPDATE and DELETE.
- Human overrides are stored separately alongside an append-only review event log.
- Exactly one active classification per page via partial unique index.
- DocumentSection supports multiple non-contiguous sections of the same category as well
  as explicit UNKNOWN and NEEDS_REVIEW ranges.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum as SQLAlchemyEnum,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.base import Base
from backend.services.document_processing.page_classifier import PageDocumentCategory


class PageClassificationReviewStatus(str, Enum):
    AUTO = "auto"
    NEEDS_REVIEW = "needs_review"
    CONFIRMED = "confirmed"
    OVERRIDDEN = "overridden"


def _pg_enum(enum_cls: type[Enum], name: str) -> SQLAlchemyEnum:
    return SQLAlchemyEnum(
        enum_cls,
        name=name,
        values_callable=lambda enum: [member.value for member in enum],
    )


class PageClassification(Base):
    """Per-page construction document classification with immutable original prediction."""

    __tablename__ = "page_classifications"
    __table_args__ = (
        UniqueConstraint(
            "document_page_id",
            "classifier_generation",
            name="uq_page_classifications_page_generation",
        ),
        Index(
            "uq_page_classifications_active_page",
            "document_page_id",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
        CheckConstraint("page_number >= 1", name="ck_page_classifications_page_number_positive"),
        CheckConstraint("classifier_generation >= 1", name="ck_page_classifications_generation_positive"),
        CheckConstraint("raw_score >= 0", name="ck_page_classifications_raw_score_non_negative"),
        CheckConstraint(
            "runner_up_score IS NULL OR runner_up_score >= 0",
            name="ck_page_classifications_runner_up_score_non_negative",
        ),
        CheckConstraint(
            "review_status != 'overridden' OR (human_override_category IS NOT NULL AND reviewer_id IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_page_classifications_override_meta",
        ),
        CheckConstraint(
            "review_status != 'confirmed' OR (reviewer_id IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_page_classifications_confirmed_meta",
        ),
        ForeignKeyConstraint(
            ["document_version_id", "document_id", "project_id"],
            [
                "document_versions.id",
                "document_versions.document_id",
                "document_versions.project_id",
            ],
            name="fk_page_classifications_version_doc_project",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["document_page_id", "document_version_id"],
            ["document_pages.id", "document_pages.document_version_id"],
            name="fk_page_classifications_page_version",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_page_classifications_project_category",
            "project_id",
            "predicted_category",
        ),
        Index(
            "ix_page_classifications_version_gen_page",
            "document_version_id",
            "classifier_generation",
            "page_number",
        ),
        Index(
            "ix_page_classifications_project_review",
            "project_id",
            "review_status",
        ),
    )

    # --- Immutable original prediction ---
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_page_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    classifier_generation: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default="1",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    predicted_category: Mapped[PageDocumentCategory] = mapped_column(
        _pg_enum(PageDocumentCategory, "page_classification_category"),
        nullable=False,
    )
    raw_score: Mapped[float] = mapped_column(Float, nullable=False)
    score_is_calibrated: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    runner_up_category: Mapped[PageDocumentCategory | None] = mapped_column(
        _pg_enum(PageDocumentCategory, "page_classification_category"),
        nullable=True,
    )
    runner_up_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    evidence_json: Mapped[list] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    classifier_version: Mapped[str] = mapped_column(String(64), nullable=False)
    classification_method: Mapped[str] = mapped_column(String(64), nullable=False)
    decision_reason: Mapped[str] = mapped_column(String(100), nullable=False)

    # --- Mutable human review / override state (original prediction stays immutable) ---
    review_status: Mapped[PageClassificationReviewStatus] = mapped_column(
        _pg_enum(PageClassificationReviewStatus, "page_classification_review_status"),
        nullable=False,
        default=PageClassificationReviewStatus.AUTO,
        server_default=PageClassificationReviewStatus.AUTO.value,
    )
    human_override_category: Mapped[PageDocumentCategory | None] = mapped_column(
        _pg_enum(PageDocumentCategory, "page_classification_category"),
        nullable=True,
    )
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    override_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    @property
    def effective_category(self) -> PageDocumentCategory:
        """Return human override when present, otherwise original predicted category."""
        return (
            self.human_override_category
            if self.human_override_category is not None
            else self.predicted_category
        )


class PageClassificationReviewEvent(Base):
    """Strictly append-only audit trail for page classification confirmations and overrides."""

    __tablename__ = "page_classification_review_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('confirmed', 'overridden')",
            name="ck_page_cls_review_events_type",
        ),
        Index(
            "ix_page_cls_review_events_classification",
            "page_classification_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    page_classification_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("page_classifications.id", ondelete="RESTRICT"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    previous_category: Mapped[PageDocumentCategory] = mapped_column(
        _pg_enum(PageDocumentCategory, "page_classification_category"),
        nullable=False,
    )
    new_category: Mapped[PageDocumentCategory] = mapped_column(
        _pg_enum(PageDocumentCategory, "page_classification_category"),
        nullable=False,
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class DocumentSection(Base):
    """Contiguous same-category page range derived from active page classifications."""

    __tablename__ = "document_sections"
    __table_args__ = (
        UniqueConstraint(
            "document_version_id",
            "classifier_generation",
            "section_index",
            name="uq_document_sections_version_gen_index",
        ),
        CheckConstraint("classifier_generation >= 1", name="ck_document_sections_gen_positive"),
        CheckConstraint("section_index >= 1", name="ck_document_sections_index_positive"),
        CheckConstraint("start_page >= 1", name="ck_document_sections_start_positive"),
        CheckConstraint("end_page >= start_page", name="ck_document_sections_page_order"),
        CheckConstraint(
            "page_count = end_page - start_page + 1",
            name="ck_document_sections_page_count_match",
        ),
        CheckConstraint("source IN ('auto', 'human')", name="ck_document_sections_source"),
        ForeignKeyConstraint(
            ["document_version_id", "document_id", "project_id"],
            [
                "document_versions.id",
                "document_versions.document_id",
                "document_versions.project_id",
            ],
            name="fk_document_sections_version_doc_project",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_document_sections_project_category",
            "project_id",
            "category",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    classifier_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    section_index: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[PageDocumentCategory] = mapped_column(
        _pg_enum(PageDocumentCategory, "page_classification_category"),
        nullable=False,
    )
    start_page: Mapped[int] = mapped_column(Integer, nullable=False)
    end_page: Mapped[int] = mapped_column(Integer, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="auto", server_default="auto")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
