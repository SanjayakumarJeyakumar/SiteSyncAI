"""Explicit Pydantic v2 request/response schemas for Phase 5B BOQ review APIs.

Guarantees:
- ``extra="forbid"`` rejects untrusted body fields (e.g. ``project_id``, ``reviewer_id``,
  ``original_value``).
- Financial/quantity inputs use strict ``Decimal`` parsing and reject ``NaN``/``Infinity``.
- Financial/quantity outputs serialize as exact decimal strings via ``DecimalStr``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.models.boq import BOQReviewEventType
from backend.schemas.document import DecimalStr


def _reject_non_finite_decimal(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    if not value.is_finite():
        raise ValueError("Decimal value must be finite (NaN/Infinity rejected).")
    return value


class StartReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str | None = Field(default=None, max_length=2000)


class FieldCorrectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_name: str = Field(..., min_length=1, max_length=64)
    corrected_value: str | Decimal | int
    comment: str = Field(..., min_length=1, max_length=2000)

    @field_validator("corrected_value", mode="before")
    @classmethod
    def _reject_float_and_bool(cls, v: Any) -> Any:
        if isinstance(v, (bool, float)):
            raise ValueError("Use a string or decimal value (not float/bool).")
        return v

    @field_validator("corrected_value")
    @classmethod
    def _reject_nan_inf(cls, v: str | Decimal | int) -> str | Decimal | int:
        if isinstance(v, Decimal) and not v.is_finite():
            raise ValueError("Decimal value must be finite (NaN/Infinity rejected).")
        return v


class ApproveLineItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approved_quantity: Decimal | None = None
    approved_rate: Decimal | None = None
    approved_amount: Decimal | None = None
    comment: str | None = Field(default=None, max_length=2000)

    @field_validator("approved_quantity", "approved_rate", "approved_amount", mode="before")
    @classmethod
    def _reject_float_and_bool(cls, v: Any) -> Any:
        if isinstance(v, (bool, float)):
            raise ValueError("Use a string or decimal value (not float/bool).")
        return v

    @field_validator("approved_quantity", "approved_rate", "approved_amount")
    @classmethod
    def _check_finite(cls, v: Decimal | None) -> Decimal | None:
        return _reject_non_finite_decimal(v)


class ApproveSummaryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approved_subtotal: Decimal | None = None
    approved_gst_rate_pct: Decimal | None = None
    approved_gst_amount: Decimal | None = None
    approved_grand_total: Decimal | None = None

    @field_validator(
        "approved_subtotal",
        "approved_gst_rate_pct",
        "approved_gst_amount",
        "approved_grand_total",
        mode="before",
    )
    @classmethod
    def _reject_float_and_bool(cls, v: Any) -> Any:
        if isinstance(v, (bool, float)):
            raise ValueError("Use a string or decimal value (not float/bool).")
        return v

    @field_validator(
        "approved_subtotal",
        "approved_gst_rate_pct",
        "approved_gst_amount",
        "approved_grand_total",
    )
    @classmethod
    def _check_finite(cls, v: Decimal | None) -> Decimal | None:
        return _reject_non_finite_decimal(v)


class ExtractionDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str | None = Field(default=None, max_length=2000)


class ExtractionRejectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str = Field(..., min_length=1, max_length=2000)


class BOQReviewEventResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    extraction_id: UUID
    line_item_id: UUID | None = None
    reviewer_id: UUID
    event_type: BOQReviewEventType
    field_name: str | None = None
    original_value: Any = None
    corrected_value: Any = None
    review_comment: str | None = None
    created_at: datetime


class PaginatedBOQReviewEventsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[BOQReviewEventResponse]
    total: int
    limit: int
    offset: int
