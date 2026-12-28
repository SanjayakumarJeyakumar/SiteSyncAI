"""Authenticated Phase 5B BOQ human review & approval REST endpoints.

Delegates all state transitions, validation, lock ordering, RBAC, and audit-event
persistence directly to ``backend.services.boq_review_service`` (no duplicated rules).

Endpoints (all prefixed with ``/api/v1``):
- ``POST /api/v1/documents/{document_id}/boq/{extraction_id}/review/start``
- ``POST /api/v1/documents/{document_id}/boq/{extraction_id}/items/{line_item_id}/corrections``
- ``POST /api/v1/documents/{document_id}/boq/{extraction_id}/items/{line_item_id}/approve``
- ``POST /api/v1/documents/{document_id}/boq/{extraction_id}/summary/corrections``
- ``POST /api/v1/documents/{document_id}/boq/{extraction_id}/summary/approve``
- ``POST /api/v1/documents/{document_id}/boq/{extraction_id}/approve``
- ``POST /api/v1/documents/{document_id}/boq/{extraction_id}/reject``
- ``GET  /api/v1/documents/{document_id}/boq/{extraction_id}/review-events``
"""

from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.dependencies import get_current_user
from backend.database.connection import get_db
from backend.models.boq import BOQExtraction, BOQLineItem, BOQReviewStatus, BOQSummary
from backend.models.document import Document
from backend.models.user import User
from backend.schemas.boq_review import (
    ApproveLineItemRequest,
    ApproveSummaryRequest,
    BOQReviewEventResponse,
    ExtractionDecisionRequest,
    ExtractionRejectionRequest,
    FieldCorrectionRequest,
    PaginatedBOQReviewEventsResponse,
    StartReviewRequest,
)
from backend.schemas.document import (
    BOQApprovedLineValues,
    BOQCorrectedLineValues,
    BOQExtractionMetadataResponse,
    BOQLineItemResponse,
    BOQOriginalLineValues,
    BOQSummaryResponse,
)
from backend.services.boq_review_service import (
    BOQApprovalValidationError,
    BOQNotFoundError,
    BOQStateTransitionError,
    BOQUnauthorizedError,
    BOQValidationError,
    approve_boq_extraction,
    approve_boq_line_item,
    approve_boq_summary,
    correct_boq_line_item_field,
    correct_boq_summary_field,
    list_boq_review_events,
    reject_boq_extraction,
    start_extraction_review,
)
from backend.services.project_service import (
    PROJECT_READ_ROLES,
    PROJECT_WRITE_ROLES,
    require_project_role,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["BOQ Review"])


def _serialize_extraction_metadata(ext: BOQExtraction) -> BOQExtractionMetadataResponse:
    return BOQExtractionMetadataResponse(
        id=ext.id,
        project_id=ext.project_id,
        document_id=ext.document_id,
        document_version_id=ext.document_version_id,
        processing_job_id=ext.processing_job_id,
        extraction_generation=ext.extraction_generation,
        extraction_engine=ext.extraction_engine,
        extraction_status=ext.extraction_status,
        outcome_code=ext.outcome_code,
        review_status=ext.review_status,
        is_eligible_for_downstream=ext.is_eligible_for_downstream,
        reviewed_at=ext.reviewed_at,
        approved_at=ext.approved_at,
        review_comment=ext.review_comment,
        created_at=ext.created_at,
    )


def _serialize_line_item(it: BOQLineItem) -> BOQLineItemResponse:
    return BOQLineItemResponse(
        id=it.id,
        row_index=it.row_index,
        page_number=it.page_number,
        item_code=it.item_code,
        original=BOQOriginalLineValues(
            description=it.original_description,
            grade=it.original_grade,
            unit=it.original_unit,
            quantity_text=it.original_quantity,
            rate_text=it.original_rate,
            amount_text=it.original_amount,
            normalized_quantity=it.normalized_quantity,
            normalized_rate=it.normalized_rate,
            normalized_amount=it.normalized_amount,
            calculated_amount=it.calculated_amount,
            amount_valid=it.amount_valid,
            needs_review=it.needs_review,
            extraction_confidence=it.extraction_confidence,
            validation_flags=it.validation_flags_json,
        ),
        corrected=BOQCorrectedLineValues(
            description=it.corrected_description,
            grade=it.corrected_grade,
            unit=it.corrected_unit,
            quantity=it.corrected_quantity,
            rate=it.corrected_rate,
            amount=it.corrected_amount,
        ),
        approved=BOQApprovedLineValues(
            quantity=it.approved_quantity,
            rate=it.approved_rate,
            amount=it.approved_amount,
        ),
        provenance=it.provenance_json,
        review_status=it.review_status,
        is_eligible_for_downstream=it.is_eligible_for_downstream,
    )


def _serialize_summary(summary: BOQSummary) -> BOQSummaryResponse:
    return BOQSummaryResponse(
        original_items_sum_text=summary.original_items_sum_text,
        original_subtotal_text=summary.original_subtotal_text,
        original_gst_rate_text=summary.original_gst_rate_text,
        original_gst_amount_text=summary.original_gst_amount_text,
        original_grand_total_text=summary.original_grand_total_text,
        normalized_items_sum=summary.normalized_items_sum,
        normalized_subtotal=summary.normalized_subtotal,
        normalized_gst_rate_pct=summary.normalized_gst_rate_pct,
        normalized_gst_amount=summary.normalized_gst_amount,
        normalized_grand_total=summary.normalized_grand_total,
        corrected_subtotal=summary.corrected_subtotal,
        corrected_gst_rate_pct=summary.corrected_gst_rate_pct,
        corrected_gst_amount=summary.corrected_gst_amount,
        corrected_grand_total=summary.corrected_grand_total,
        approved_subtotal=summary.approved_subtotal,
        approved_gst_rate_pct=summary.approved_gst_rate_pct,
        approved_gst_amount=summary.approved_gst_amount,
        approved_grand_total=summary.approved_grand_total,
        subtotal_valid=summary.subtotal_valid,
        gst_valid=summary.gst_valid,
        grand_total_valid=summary.grand_total_valid,
        reconciliation_status=summary.reconciliation_status,
        provenance=summary.provenance_json,
        review_status=summary.review_status,
        is_eligible_for_downstream=(summary.review_status is BOQReviewStatus.APPROVED),
    )


async def _authorize_document_and_extraction(
    db: AsyncSession,
    *,
    document_id: UUID,
    extraction_id: UUID,
    user_id: UUID,
    allowed_roles,
) -> Document:
    """Verify document existence, project RBAC, and extraction→document→project linkage."""
    doc = await db.get(Document, document_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
    await require_project_role(db, doc.project_id, user_id, allowed_roles)

    ext_exists = (
        await db.execute(
            select(BOQExtraction.id).where(
                BOQExtraction.id == extraction_id,
                BOQExtraction.document_id == doc.id,
                BOQExtraction.project_id == doc.project_id,
            )
        )
    ).scalar_one_or_none()
    if ext_exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ extraction not found for this document.",
        )
    return doc


def _translate_service_error(error: Exception) -> HTTPException:
    if isinstance(error, BOQNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="BOQ resource not found.")
    if isinstance(error, BOQUnauthorizedError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to review this BOQ.")
    if isinstance(error, (BOQStateTransitionError, BOQApprovalValidationError)):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    if isinstance(error, BOQValidationError):
        return HTTPException(status_code=422, detail=str(error))
    if isinstance(error, (IntegrityError, DBAPIError)):
        logger.warning("BOQ review DB invariant rejected mutation: %s", type(error).__name__)
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="BOQ review operation rejected by database integrity constraints.",
        )
    logger.exception("Unexpected BOQ review error")
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="BOQ review operation failed.",
    )


@router.post(
    "/documents/{document_id}/boq/{extraction_id}/review/start",
    response_model=BOQExtractionMetadataResponse,
)
async def api_start_boq_review(
    document_id: UUID,
    extraction_id: UUID,
    payload: StartReviewRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _authorize_document_and_extraction(
        db, document_id=document_id, extraction_id=extraction_id,
        user_id=current_user.id, allowed_roles=PROJECT_WRITE_ROLES,
    )
    try:
        ext = await start_extraction_review(
            db, project_id=doc.project_id, extraction_id=extraction_id,
            reviewer_id=current_user.id, comment=payload.comment,
        )
    except Exception as exc:
        raise _translate_service_error(exc) from exc
    return _serialize_extraction_metadata(ext)


@router.post(
    "/documents/{document_id}/boq/{extraction_id}/items/{line_item_id}/corrections",
    response_model=BOQLineItemResponse,
)
async def api_correct_boq_line_item(
    document_id: UUID,
    extraction_id: UUID,
    line_item_id: UUID,
    payload: FieldCorrectionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _authorize_document_and_extraction(
        db, document_id=document_id, extraction_id=extraction_id,
        user_id=current_user.id, allowed_roles=PROJECT_WRITE_ROLES,
    )
    try:
        item = await correct_boq_line_item_field(
            db, project_id=doc.project_id, extraction_id=extraction_id,
            line_item_id=line_item_id, reviewer_id=current_user.id,
            field_name=payload.field_name, corrected_value=payload.corrected_value,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _translate_service_error(exc) from exc
    return _serialize_line_item(item)


@router.post(
    "/documents/{document_id}/boq/{extraction_id}/items/{line_item_id}/approve",
    response_model=BOQLineItemResponse,
)
async def api_approve_boq_line_item(
    document_id: UUID,
    extraction_id: UUID,
    line_item_id: UUID,
    payload: ApproveLineItemRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _authorize_document_and_extraction(
        db, document_id=document_id, extraction_id=extraction_id,
        user_id=current_user.id, allowed_roles=PROJECT_WRITE_ROLES,
    )
    try:
        item = await approve_boq_line_item(
            db, project_id=doc.project_id, extraction_id=extraction_id,
            line_item_id=line_item_id, reviewer_id=current_user.id,
            approved_quantity=payload.approved_quantity,
            approved_rate=payload.approved_rate,
            approved_amount=payload.approved_amount,
            comment=payload.comment,
        )
    except Exception as exc:
        raise _translate_service_error(exc) from exc
    return _serialize_line_item(item)


@router.post(
    "/documents/{document_id}/boq/{extraction_id}/summary/corrections",
    response_model=BOQSummaryResponse,
)
async def api_correct_boq_summary(
    document_id: UUID,
    extraction_id: UUID,
    payload: FieldCorrectionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _authorize_document_and_extraction(
        db, document_id=document_id, extraction_id=extraction_id,
        user_id=current_user.id, allowed_roles=PROJECT_WRITE_ROLES,
    )
    try:
        summary = await correct_boq_summary_field(
            db, project_id=doc.project_id, extraction_id=extraction_id,
            reviewer_id=current_user.id, field_name=payload.field_name,
            corrected_value=payload.corrected_value, comment=payload.comment,
        )
    except Exception as exc:
        raise _translate_service_error(exc) from exc
    return _serialize_summary(summary)


@router.post(
    "/documents/{document_id}/boq/{extraction_id}/summary/approve",
    response_model=BOQSummaryResponse,
)
async def api_approve_boq_summary(
    document_id: UUID,
    extraction_id: UUID,
    payload: ApproveSummaryRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _authorize_document_and_extraction(
        db, document_id=document_id, extraction_id=extraction_id,
        user_id=current_user.id, allowed_roles=PROJECT_WRITE_ROLES,
    )
    try:
        summary = await approve_boq_summary(
            db, project_id=doc.project_id, extraction_id=extraction_id,
            reviewer_id=current_user.id,
            approved_subtotal=payload.approved_subtotal,
            approved_gst_rate_pct=payload.approved_gst_rate_pct,
            approved_gst_amount=payload.approved_gst_amount,
            approved_grand_total=payload.approved_grand_total,
        )
    except Exception as exc:
        raise _translate_service_error(exc) from exc
    return _serialize_summary(summary)


@router.post(
    "/documents/{document_id}/boq/{extraction_id}/approve",
    response_model=BOQExtractionMetadataResponse,
)
async def api_approve_boq_extraction(
    document_id: UUID,
    extraction_id: UUID,
    payload: ExtractionDecisionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _authorize_document_and_extraction(
        db, document_id=document_id, extraction_id=extraction_id,
        user_id=current_user.id, allowed_roles=PROJECT_WRITE_ROLES,
    )
    try:
        ext = await approve_boq_extraction(
            db, project_id=doc.project_id, extraction_id=extraction_id,
            reviewer_id=current_user.id, comment=payload.comment,
        )
    except Exception as exc:
        raise _translate_service_error(exc) from exc
    return _serialize_extraction_metadata(ext)


@router.post(
    "/documents/{document_id}/boq/{extraction_id}/reject",
    response_model=BOQExtractionMetadataResponse,
)
async def api_reject_boq_extraction(
    document_id: UUID,
    extraction_id: UUID,
    payload: ExtractionRejectionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _authorize_document_and_extraction(
        db, document_id=document_id, extraction_id=extraction_id,
        user_id=current_user.id, allowed_roles=PROJECT_WRITE_ROLES,
    )
    try:
        ext = await reject_boq_extraction(
            db, project_id=doc.project_id, extraction_id=extraction_id,
            reviewer_id=current_user.id, comment=payload.comment,
        )
    except Exception as exc:
        raise _translate_service_error(exc) from exc
    return _serialize_extraction_metadata(ext)


@router.get(
    "/documents/{document_id}/boq/{extraction_id}/review-events",
    response_model=PaginatedBOQReviewEventsResponse,
)
async def api_list_boq_review_events(
    document_id: UUID,
    extraction_id: UUID,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _authorize_document_and_extraction(
        db, document_id=document_id, extraction_id=extraction_id,
        user_id=current_user.id, allowed_roles=PROJECT_READ_ROLES,
    )
    try:
        events, total = await list_boq_review_events(
            db, project_id=doc.project_id, extraction_id=extraction_id,
            limit=limit, offset=offset,
        )
    except Exception as exc:
        raise _translate_service_error(exc) from exc
    return PaginatedBOQReviewEventsResponse(
        items=[
            BOQReviewEventResponse(
                id=ev.id,
                extraction_id=ev.extraction_id,
                line_item_id=ev.line_item_id,
                reviewer_id=ev.reviewer_id,
                event_type=ev.event_type,
                field_name=ev.field_name,
                original_value=ev.original_value,
                corrected_value=ev.corrected_value,
                review_comment=ev.review_comment,
                created_at=ev.created_at,
            )
            for ev in events
        ],
        total=total,
        limit=limit,
        offset=offset,
    )
