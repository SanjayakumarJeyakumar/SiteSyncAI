"""Explicit Pydantic response schemas for Phase 5A Document Intelligence APIs.

Guarantees:
- Never exposes mutable ORM objects, internal filesystem paths, credentials,
  or raw exception tracebacks.
- Serializes financial ``Decimal`` values as exact decimal strings (never floats).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, PlainSerializer

from backend.models.boq import BOQReconciliationStatus, BOQReviewStatus
from backend.models.document import (
    DocumentCategory,
    DocumentExtractionMethod,
    DocumentProcessingJobStatus,
    DocumentUnitType,
    DocumentVersionStatus,
)

DecimalStr = Annotated[
    Decimal,
    PlainSerializer(lambda v: format(v, "f"), return_type=str, when_used="json"),
]


class DocumentUploadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    version_id: UUID
    job_id: UUID
    project_id: UUID
    version_number: int
    sha256: str
    processing_status: DocumentVersionStatus
    job_status: DocumentProcessingJobStatus
    duplicate_content_warning: bool = False
    existing_version_id: UUID | None = None
    idempotent_replay: bool = False
    created_at: datetime


class DocumentVersionSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    document_id: UUID
    version_number: int
    is_active: bool
    sha256: str
    unit_count: int
    processing_status: DocumentVersionStatus
    extraction_engine: str | None = None
    extraction_status: str | None = None
    outcome_code: str | None = None
    published_generation: int
    latest_job_id: UUID | None = None
    created_at: datetime
    processed_at: datetime | None = None


class DocumentListItemResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    title: str
    category: DocumentCategory
    description: str | None = None
    is_archived: bool
    archived_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    current_version_id: UUID | None = None
    current_version_number: int | None = None
    processing_status: DocumentVersionStatus | None = None
    outcome_code: str | None = None
    published_generation: int | None = None


class PaginatedDocumentsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[DocumentListItemResponse]
    total: int
    limit: int
    offset: int


class DocumentDetailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    title: str
    category: DocumentCategory
    description: str | None = None
    is_archived: bool
    archived_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    current_version: DocumentVersionSummaryResponse | None = None


class PageProcessingSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_number: int
    status: str
    error_code: str | None = None
    duration_seconds: float | None = None
    raw_region_count: int | None = None
    text_element_count: int | None = None
    text_char_count: int | None = None
    table_count: int | None = None
    table_cell_count: int | None = None
    has_readable_content: bool | None = None


class DocumentJobStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    document_id: UUID
    document_version_id: UUID
    generation: int
    status: DocumentProcessingJobStatus
    attempts: int
    max_attempts: int
    error_code: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime
    page_summary: list[PageProcessingSummaryResponse] = []


class BOQOriginalLineValues(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    grade: str | None = None
    unit: str | None = None
    quantity_text: str | None = None
    rate_text: str | None = None
    amount_text: str | None = None
    normalized_quantity: DecimalStr | None = None
    normalized_rate: DecimalStr | None = None
    normalized_amount: DecimalStr | None = None
    calculated_amount: DecimalStr | None = None
    amount_valid: bool | None = None
    needs_review: bool = False
    extraction_confidence: float | None = None
    validation_flags: list[Any] | dict[str, Any] | None = None


class BOQCorrectedLineValues(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    grade: str | None = None
    unit: str | None = None
    quantity: DecimalStr | None = None
    rate: DecimalStr | None = None
    amount: DecimalStr | None = None


class BOQApprovedLineValues(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity: DecimalStr | None = None
    rate: DecimalStr | None = None
    amount: DecimalStr | None = None


class BOQLineItemResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    row_index: int
    page_number: int | None = None
    item_code: str | None = None
    original: BOQOriginalLineValues
    corrected: BOQCorrectedLineValues
    approved: BOQApprovedLineValues
    provenance: dict[str, Any] | None = None
    review_status: BOQReviewStatus
    is_eligible_for_downstream: bool


class BOQSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    original_items_sum_text: str | None = None
    original_subtotal_text: str | None = None
    original_gst_rate_text: str | None = None
    original_gst_amount_text: str | None = None
    original_grand_total_text: str | None = None
    normalized_items_sum: DecimalStr | None = None
    normalized_subtotal: DecimalStr | None = None
    normalized_gst_rate_pct: DecimalStr | None = None
    normalized_gst_amount: DecimalStr | None = None
    normalized_grand_total: DecimalStr | None = None
    corrected_subtotal: DecimalStr | None = None
    corrected_gst_rate_pct: DecimalStr | None = None
    corrected_gst_amount: DecimalStr | None = None
    corrected_grand_total: DecimalStr | None = None
    approved_subtotal: DecimalStr | None = None
    approved_gst_rate_pct: DecimalStr | None = None
    approved_gst_amount: DecimalStr | None = None
    approved_grand_total: DecimalStr | None = None
    subtotal_valid: bool | None = None
    gst_valid: bool | None = None
    grand_total_valid: bool | None = None
    reconciliation_status: BOQReconciliationStatus
    provenance: dict[str, Any] | None = None
    review_status: BOQReviewStatus
    is_eligible_for_downstream: bool


class BOQExtractionMetadataResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    document_id: UUID
    document_version_id: UUID
    processing_job_id: UUID
    extraction_generation: int
    extraction_engine: str
    extraction_status: str
    outcome_code: str
    review_status: BOQReviewStatus
    is_eligible_for_downstream: bool
    reviewed_at: datetime | None = None
    approved_at: datetime | None = None
    review_comment: str | None = None
    created_at: datetime


class DocumentBOQResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    extraction: BOQExtractionMetadataResponse
    items: list[BOQLineItemResponse]
    validation: dict[str, Any]
    summary: BOQSummaryResponse | None = None


class DocumentPageContentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    document_id: UUID
    version_id: UUID
    page_number: int
    unit_type: DocumentUnitType
    unit_index: int
    unit_label: str | None = None
    raw_text: str | None = None
    extraction_method: DocumentExtractionMethod
    extraction_confidence: float | None = None
    tables_json: dict[str, Any] | list[Any] | None = None
    page_width_pt: float | None = None
    page_height_pt: float | None = None
    orientation: str | None = None
    vector_path_count: int | None = None
    image_coverage: float | None = None
    text_blocks: list[dict[str, Any]] | None = None


class PaginatedDocumentPagesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    version_id: UUID
    unit_count: int
    processing_status: DocumentVersionStatus
    outcome_code: str | None = None
    items: list[DocumentPageContentResponse]
    total: int
    limit: int
    offset: int
    include_blocks: bool = False
