"""Explicit Pydantic schemas for Phase 8E.2 page classification & document section APIs.

Guarantees:
- Never exposes internal filesystem paths, credentials, or mutable ORM objects.
- Explicitly surfaces ``score_is_calibrated`` (always ``False`` for uncalibrated rules scores).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from backend.models.document_classification import PageClassificationReviewStatus
from backend.services.document_processing.page_classifier import PageDocumentCategory


class PageClassificationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    document_id: UUID
    document_version_id: UUID
    document_page_id: UUID
    page_number: int
    classifier_generation: int
    is_active: bool
    predicted_category: PageDocumentCategory
    effective_category: PageDocumentCategory
    raw_score: float
    score_is_calibrated: bool
    runner_up_category: PageDocumentCategory | None = None
    runner_up_score: float | None = None
    evidence: list[dict[str, Any]] = []
    classifier_version: str
    classification_method: str
    decision_reason: str
    review_status: PageClassificationReviewStatus
    human_override_category: PageDocumentCategory | None = None
    reviewer_id: UUID | None = None
    reviewed_at: datetime | None = None
    override_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class DocumentClassificationsListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    version_id: UUID
    classifier_generation: int | None = None
    score_note: str = "raw_score is an uncalibrated additive evidence score, not a probability."
    items: list[PageClassificationResponse]
    total: int


class DocumentSectionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    document_id: UUID
    document_version_id: UUID
    classifier_generation: int
    section_index: int
    category: PageDocumentCategory
    start_page: int
    end_page: int
    page_count: int
    source: str
    created_at: datetime
    updated_at: datetime


class DocumentSectionsListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    version_id: UUID
    classifier_generation: int | None = None
    items: list[DocumentSectionResponse]
    total: int


class ConfirmPageClassificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=2000)


class OverridePageClassificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_category: PageDocumentCategory
    reason: str | None = Field(default=None, max_length=2000)


class OverridePageClassificationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    classification: PageClassificationResponse
    sections: list[DocumentSectionResponse]
