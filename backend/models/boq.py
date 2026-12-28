"""SQLAlchemy models for Phase 4 BOQ persistence with immutable evidence and review audit trail.

Design principles:
- Relational storage for extractions, line items, summaries, and review events.
- Original extracted values and provenance are protected by PostgreSQL triggers
  against UPDATE and DELETE (never overwritten by human corrections).
- Corrected values and approved values are stored separately from originals.
- Review events (``boq_review_events``) are strictly append-only via DB trigger.
- Only ``review_status = 'approved'`` records are eligible for downstream progress use.
- Composite foreign keys enforce strict project, document, version, job, and generation isolation.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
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
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.base import Base


class BOQReviewStatus(str, Enum):
    EXTRACTED = "extracted"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"


class BOQReviewEventType(str, Enum):
    START_REVIEW = "start_review"
    FIELD_CORRECTED = "field_corrected"
    ITEM_APPROVED = "item_approved"
    ITEM_REJECTED = "item_rejected"
    EXTRACTION_APPROVED = "extraction_approved"
    EXTRACTION_REJECTED = "extraction_rejected"


class BOQReconciliationStatus(str, Enum):
    MATCHED = "matched"
    MISMATCHED = "mismatched"
    INCOMPLETE = "incomplete"
    NOT_APPLICABLE = "not_applicable"


ALLOWED_BOQ_REVIEW_TRANSITIONS: dict[BOQReviewStatus, frozenset[BOQReviewStatus]] = {
    BOQReviewStatus.EXTRACTED: frozenset({BOQReviewStatus.UNDER_REVIEW}),
    BOQReviewStatus.UNDER_REVIEW: frozenset(
        {BOQReviewStatus.APPROVED, BOQReviewStatus.REJECTED}
    ),
    BOQReviewStatus.APPROVED: frozenset(),
    BOQReviewStatus.REJECTED: frozenset(),
}


def validate_boq_review_transition(
    current_status: BOQReviewStatus | str,
    next_status: BOQReviewStatus | str,
) -> BOQReviewStatus:
    """Validate a BOQ review lifecycle transition."""
    current = BOQReviewStatus(current_status)
    target = BOQReviewStatus(next_status)
    if target not in ALLOWED_BOQ_REVIEW_TRANSITIONS[current]:
        raise ValueError(
            f"Invalid BOQ review transition: {current.value!r} -> {target.value!r}"
        )
    return target


def _pg_enum(enum_cls: type[Enum], name: str) -> SQLAlchemyEnum:
    return SQLAlchemyEnum(
        enum_cls,
        name=name,
        values_callable=lambda enum: [member.value for member in enum],
    )


class BOQExtraction(Base):
    """Immutable snapshot metadata for one document processing job's BOQ extraction."""

    __tablename__ = "boq_extractions"
    __table_args__ = (
        UniqueConstraint("id", "project_id", name="uq_boq_extractions_id_project"),
        UniqueConstraint("processing_job_id", name="uq_boq_extractions_job"),
        UniqueConstraint(
            "document_version_id",
            "extraction_generation",
            name="uq_boq_extractions_version_generation",
        ),
        CheckConstraint(
            "extraction_generation >= 1",
            name="ck_boq_extractions_generation_positive",
        ),
        CheckConstraint(
            "review_status != 'approved' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="ck_boq_extractions_approved_meta",
        ),
        CheckConstraint(
            "review_status != 'rejected' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_boq_extractions_rejected_meta",
        ),
        ForeignKeyConstraint(
            ["document_version_id", "document_id", "project_id"],
            [
                "document_versions.id",
                "document_versions.document_id",
                "document_versions.project_id",
            ],
            name="fk_boq_extractions_version_doc_project",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["processing_job_id", "document_version_id", "extraction_generation"],
            [
                "document_processing_jobs.id",
                "document_processing_jobs.document_version_id",
                "document_processing_jobs.generation",
            ],
            name="fk_boq_extractions_job_version_gen",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_boq_extractions_project_review",
            "project_id",
            "review_status",
            "created_at",
        ),
        Index(
            "ix_boq_extractions_version_gen",
            "document_version_id",
            "extraction_generation",
        ),
        Index(
            "ix_boq_extractions_project_outcome",
            "project_id",
            "outcome_code",
        ),
        Index(
            "ix_boq_extractions_project_approved",
            "project_id",
            "document_version_id",
            postgresql_where=text("review_status = 'approved'"),
        ),
    )

    # --- Immutable extraction evidence ---
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    processing_job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    extraction_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    extraction_engine: Mapped[str] = mapped_column(String(64), nullable=False)
    extraction_status: Mapped[str] = mapped_column(String(64), nullable=False)
    outcome_code: Mapped[str] = mapped_column(String(64), nullable=False)
    validation_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    # --- Controlled review lifecycle columns ---
    review_status: Mapped[BOQReviewStatus] = mapped_column(
        _pg_enum(BOQReviewStatus, "boq_review_status"),
        nullable=False,
        default=BOQReviewStatus.EXTRACTED,
        server_default=BOQReviewStatus.EXTRACTED.value,
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    line_items: Mapped[list["BOQLineItem"]] = relationship(
        back_populates="extraction",
        order_by="BOQLineItem.row_index",
    )
    summary: Mapped["BOQSummary | None"] = relationship(
        back_populates="extraction",
        uselist=False,
    )
    review_events: Mapped[list["BOQReviewEvent"]] = relationship(
        back_populates="extraction",
        order_by="BOQReviewEvent.created_at",
    )

    @property
    def is_eligible_for_downstream(self) -> bool:
        return self.review_status is BOQReviewStatus.APPROVED


class BOQLineItem(Base):
    """Single extracted BOQ line item with immutable originals and separate review values."""

    __tablename__ = "boq_line_items"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "extraction_id",
            "project_id",
            name="uq_boq_line_items_id_extraction_project",
        ),
        UniqueConstraint(
            "extraction_id",
            "row_index",
            name="uq_boq_line_items_extraction_row",
        ),
        CheckConstraint("row_index >= 0", name="ck_boq_line_items_row_index_non_negative"),
        CheckConstraint(
            "page_number IS NULL OR page_number >= 1",
            name="ck_boq_line_items_page_positive",
        ),
        CheckConstraint(
            "normalized_quantity IS NULL OR normalized_quantity >= 0",
            name="ck_boq_line_items_norm_qty_non_negative",
        ),
        CheckConstraint(
            "normalized_rate IS NULL OR normalized_rate >= 0",
            name="ck_boq_line_items_norm_rate_non_negative",
        ),
        CheckConstraint(
            "normalized_amount IS NULL OR normalized_amount >= 0",
            name="ck_boq_line_items_norm_amt_non_negative",
        ),
        CheckConstraint(
            "corrected_quantity IS NULL OR corrected_quantity >= 0",
            name="ck_boq_line_items_corr_qty_non_negative",
        ),
        CheckConstraint(
            "corrected_rate IS NULL OR corrected_rate >= 0",
            name="ck_boq_line_items_corr_rate_non_negative",
        ),
        CheckConstraint(
            "corrected_amount IS NULL OR corrected_amount >= 0",
            name="ck_boq_line_items_corr_amt_non_negative",
        ),
        CheckConstraint(
            "approved_quantity IS NULL OR approved_quantity >= 0",
            name="ck_boq_line_items_appr_qty_non_negative",
        ),
        CheckConstraint(
            "approved_rate IS NULL OR approved_rate >= 0",
            name="ck_boq_line_items_appr_rate_non_negative",
        ),
        CheckConstraint(
            "approved_amount IS NULL OR approved_amount >= 0",
            name="ck_boq_line_items_appr_amt_non_negative",
        ),
        CheckConstraint(
            "extraction_confidence IS NULL OR (extraction_confidence >= 0 AND extraction_confidence <= 1)",
            name="ck_boq_line_items_confidence_range",
        ),
        CheckConstraint(
            "review_status = 'approved' OR ("
            "approved_quantity IS NULL AND approved_rate IS NULL AND approved_amount IS NULL "
            "AND approved_by IS NULL AND approved_at IS NULL)",
            name="ck_boq_line_items_approved_only_when_approved",
        ),
        CheckConstraint(
            "review_status != 'approved' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="ck_boq_line_items_approved_meta",
        ),
        CheckConstraint(
            "review_status != 'rejected' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_boq_line_items_rejected_meta",
        ),
        ForeignKeyConstraint(
            ["extraction_id", "project_id"],
            ["boq_extractions.id", "boq_extractions.project_id"],
            name="fk_boq_line_items_extraction_project",
            ondelete="RESTRICT",
        ),
        Index("ix_boq_line_items_extraction_status", "extraction_id", "review_status"),
        Index("ix_boq_line_items_project_item_code", "project_id", "item_code"),
        Index("ix_boq_line_items_extraction_page", "extraction_id", "page_number"),
        Index(
            "ix_boq_line_items_approved_downstream",
            "project_id",
            "extraction_id",
            postgresql_where=text("review_status = 'approved'"),
        ),
    )

    # --- Immutable original extraction evidence ---
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    extraction_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)
    page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    item_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    original_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_grade: Mapped[str | None] = mapped_column(String(255), nullable=True)
    original_unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    original_quantity: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_rate: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_amount: Mapped[str | None] = mapped_column(Text, nullable=True)
    normalized_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    normalized_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    normalized_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    calculated_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    amount_valid: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    needs_review: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    extraction_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    provenance_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    validation_flags_json: Mapped[list | dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    # --- Separate corrected values ---
    corrected_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    corrected_grade: Mapped[str | None] = mapped_column(String(255), nullable=True)
    corrected_unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    corrected_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    corrected_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    corrected_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)

    # --- Separate approved values & review state ---
    review_status: Mapped[BOQReviewStatus] = mapped_column(
        _pg_enum(BOQReviewStatus, "boq_review_status"),
        nullable=False,
        default=BOQReviewStatus.EXTRACTED,
        server_default=BOQReviewStatus.EXTRACTED.value,
    )
    approved_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    approved_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    approved_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    extraction: Mapped["BOQExtraction"] = relationship(back_populates="line_items")

    @property
    def is_eligible_for_downstream(self) -> bool:
        return self.review_status is BOQReviewStatus.APPROVED


class BOQSummary(Base):
    """Commercial BOQ summary linked 1:1 to a BOQExtraction with immutable originals."""

    __tablename__ = "boq_summaries"
    __table_args__ = (
        UniqueConstraint("extraction_id", name="uq_boq_summaries_extraction"),
        CheckConstraint(
            "normalized_items_sum IS NULL OR normalized_items_sum >= 0",
            name="ck_boq_summaries_norm_items_sum_non_negative",
        ),
        CheckConstraint(
            "normalized_subtotal IS NULL OR normalized_subtotal >= 0",
            name="ck_boq_summaries_norm_subtotal_non_negative",
        ),
        CheckConstraint(
            "normalized_gst_rate_pct IS NULL OR (normalized_gst_rate_pct >= 0 AND normalized_gst_rate_pct <= 100)",
            name="ck_boq_summaries_norm_gst_rate_range",
        ),
        CheckConstraint(
            "normalized_gst_amount IS NULL OR normalized_gst_amount >= 0",
            name="ck_boq_summaries_norm_gst_amt_non_negative",
        ),
        CheckConstraint(
            "normalized_grand_total IS NULL OR normalized_grand_total >= 0",
            name="ck_boq_summaries_norm_grand_total_non_negative",
        ),
        CheckConstraint(
            "corrected_subtotal IS NULL OR corrected_subtotal >= 0",
            name="ck_boq_summaries_corr_subtotal_non_negative",
        ),
        CheckConstraint(
            "corrected_gst_rate_pct IS NULL OR (corrected_gst_rate_pct >= 0 AND corrected_gst_rate_pct <= 100)",
            name="ck_boq_summaries_corr_gst_rate_range",
        ),
        CheckConstraint(
            "corrected_gst_amount IS NULL OR corrected_gst_amount >= 0",
            name="ck_boq_summaries_corr_gst_amt_non_negative",
        ),
        CheckConstraint(
            "corrected_grand_total IS NULL OR corrected_grand_total >= 0",
            name="ck_boq_summaries_corr_grand_total_non_negative",
        ),
        CheckConstraint(
            "approved_subtotal IS NULL OR approved_subtotal >= 0",
            name="ck_boq_summaries_appr_subtotal_non_negative",
        ),
        CheckConstraint(
            "approved_gst_rate_pct IS NULL OR (approved_gst_rate_pct >= 0 AND approved_gst_rate_pct <= 100)",
            name="ck_boq_summaries_appr_gst_rate_range",
        ),
        CheckConstraint(
            "approved_gst_amount IS NULL OR approved_gst_amount >= 0",
            name="ck_boq_summaries_appr_gst_amt_non_negative",
        ),
        CheckConstraint(
            "approved_grand_total IS NULL OR approved_grand_total >= 0",
            name="ck_boq_summaries_appr_grand_total_non_negative",
        ),
        CheckConstraint(
            "review_status = 'approved' OR ("
            "approved_subtotal IS NULL AND approved_gst_rate_pct IS NULL "
            "AND approved_gst_amount IS NULL AND approved_grand_total IS NULL "
            "AND approved_by IS NULL AND approved_at IS NULL)",
            name="ck_boq_summaries_approved_only_when_approved",
        ),
        CheckConstraint(
            "review_status != 'approved' OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)",
            name="ck_boq_summaries_approved_meta",
        ),
        CheckConstraint(
            "review_status != 'rejected' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_boq_summaries_rejected_meta",
        ),
        ForeignKeyConstraint(
            ["extraction_id", "project_id"],
            ["boq_extractions.id", "boq_extractions.project_id"],
            name="fk_boq_summaries_extraction_project",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_boq_summaries_project_reconciliation",
            "project_id",
            "reconciliation_status",
        ),
    )

    # --- Immutable original extraction evidence ---
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    extraction_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    original_items_sum_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_subtotal_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_gst_rate_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_gst_amount_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_grand_total_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    normalized_items_sum: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    normalized_subtotal: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    normalized_gst_rate_pct: Mapped[Decimal | None] = mapped_column(Numeric(6, 3), nullable=True)
    normalized_gst_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    normalized_grand_total: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    subtotal_valid: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    gst_valid: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    grand_total_valid: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    reconciliation_status: Mapped[BOQReconciliationStatus] = mapped_column(
        _pg_enum(BOQReconciliationStatus, "boq_reconciliation_status"),
        nullable=False,
        default=BOQReconciliationStatus.INCOMPLETE,
        server_default=BOQReconciliationStatus.INCOMPLETE.value,
    )
    provenance_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    reconciliation_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    # --- Separate corrected & approved summary values ---
    corrected_subtotal: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    corrected_gst_rate_pct: Mapped[Decimal | None] = mapped_column(Numeric(6, 3), nullable=True)
    corrected_gst_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    corrected_grand_total: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    review_status: Mapped[BOQReviewStatus] = mapped_column(
        _pg_enum(BOQReviewStatus, "boq_review_status"),
        nullable=False,
        default=BOQReviewStatus.EXTRACTED,
        server_default=BOQReviewStatus.EXTRACTED.value,
    )
    approved_subtotal: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    approved_gst_rate_pct: Mapped[Decimal | None] = mapped_column(Numeric(6, 3), nullable=True)
    approved_gst_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    approved_grand_total: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    extraction: Mapped["BOQExtraction"] = relationship(back_populates="summary")


class BOQReviewEvent(Base):
    """Strictly append-only audit trail for every BOQ review, correction, and approval."""

    __tablename__ = "boq_review_events"
    __table_args__ = (
        CheckConstraint(
            "event_type != 'field_corrected' OR ("
            "field_name IS NOT NULL AND length(btrim(field_name)) > 0 "
            "AND corrected_value IS NOT NULL)",
            name="ck_boq_review_events_correction_fields",
        ),
        CheckConstraint(
            "event_type NOT IN ('item_approved', 'item_rejected') OR line_item_id IS NOT NULL",
            name="ck_boq_review_events_item_events_require_item",
        ),
        CheckConstraint(
            "event_type NOT IN ('extraction_approved', 'extraction_rejected') OR line_item_id IS NULL",
            name="ck_boq_review_events_extraction_events_no_item",
        ),
        ForeignKeyConstraint(
            ["extraction_id", "project_id"],
            ["boq_extractions.id", "boq_extractions.project_id"],
            name="fk_boq_review_events_extraction_project",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["line_item_id", "extraction_id", "project_id"],
            [
                "boq_line_items.id",
                "boq_line_items.extraction_id",
                "boq_line_items.project_id",
            ],
            name="fk_boq_review_events_line_item_extraction_project",
            ondelete="RESTRICT",
        ),
        Index("ix_boq_review_events_extraction_time", "extraction_id", "created_at"),
        Index("ix_boq_review_events_line_item_time", "line_item_id", "created_at"),
        Index(
            "ix_boq_review_events_project_reviewer",
            "project_id",
            "reviewer_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    extraction_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    line_item_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    reviewer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    event_type: Mapped[BOQReviewEventType] = mapped_column(
        _pg_enum(BOQReviewEventType, "boq_review_event_type"),
        nullable=False,
    )
    field_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    original_value: Mapped[dict | list | str | int | float | bool | None] = mapped_column(
        JSONB, nullable=True
    )
    corrected_value: Mapped[dict | list | str | int | float | bool | None] = mapped_column(
        JSONB, nullable=True
    )
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    extraction: Mapped["BOQExtraction"] = relationship(back_populates="review_events")
