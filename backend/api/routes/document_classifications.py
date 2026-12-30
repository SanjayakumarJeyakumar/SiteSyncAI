"""Authenticated Phase 8E.2 page classification & document section REST endpoints.

Delegates all confirmation, override, RBAC, immutability, section rebuilding, and
audit-event persistence directly to ``backend.services.document_classification_service``.

Endpoints (all prefixed with ``/api/v1``):
- ``GET  /api/v1/documents/{document_id}/classifications``
- ``GET  /api/v1/documents/{document_id}/sections``
- ``POST /api/v1/documents/{document_id}/classifications/{classification_id}/confirm``
- ``POST /api/v1/documents/{document_id}/classifications/{classification_id}/override``
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.dependencies import get_current_user
from backend.api.routes.documents import (
    _get_document_and_authorize,
    _resolve_authorized_version,
)
from backend.database.connection import get_db
from backend.models.document_classification import DocumentSection, PageClassification
from backend.models.user import User
from backend.schemas.document_classification import (
    ConfirmPageClassificationRequest,
    DocumentClassificationsListResponse,
    DocumentSectionResponse,
    DocumentSectionsListResponse,
    OverridePageClassificationRequest,
    OverridePageClassificationResponse,
    PageClassificationResponse,
)
from backend.services.document_classification_service import (
    ClassificationAuthorizationError,
    ClassificationValidationError,
    confirm_page_classification,
    override_page_classification,
)
from backend.services.project_service import PROJECT_READ_ROLES, PROJECT_WRITE_ROLES, require_project_role

router = APIRouter(prefix="/api/v1", tags=["Document Classifications"])


def _serialize_classification(row: PageClassification) -> PageClassificationResponse:
    return PageClassificationResponse(
        id=row.id,
        document_id=row.document_id,
        document_version_id=row.document_version_id,
        document_page_id=row.document_page_id,
        page_number=row.page_number,
        classifier_generation=row.classifier_generation,
        is_active=row.is_active,
        predicted_category=row.predicted_category,
        effective_category=row.effective_category,
        raw_score=row.raw_score,
        score_is_calibrated=row.score_is_calibrated,
        runner_up_category=row.runner_up_category,
        runner_up_score=row.runner_up_score,
        evidence=list(row.evidence_json or []),
        classifier_version=row.classifier_version,
        classification_method=row.classification_method,
        decision_reason=row.decision_reason,
        review_status=row.review_status,
        human_override_category=row.human_override_category,
        reviewer_id=row.reviewer_id,
        reviewed_at=row.reviewed_at,
        override_reason=row.override_reason,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _serialize_section(sec: DocumentSection) -> DocumentSectionResponse:
    return DocumentSectionResponse(
        id=sec.id,
        document_id=sec.document_id,
        document_version_id=sec.document_version_id,
        classifier_generation=sec.classifier_generation,
        section_index=sec.section_index,
        category=sec.category,
        start_page=sec.start_page,
        end_page=sec.end_page,
        page_count=sec.page_count,
        source=sec.source,
        created_at=sec.created_at,
        updated_at=sec.updated_at,
    )


async def _verify_classification_belongs_to_document(
    db: AsyncSession,
    *,
    document_id: UUID,
    project_id: UUID,
    classification_id: UUID,
) -> None:
    row = (
        await db.execute(
            select(PageClassification.id).where(
                PageClassification.id == classification_id,
                PageClassification.document_id == document_id,
                PageClassification.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Page classification not found for this document.",
        )


@router.get(
    "/documents/{document_id}/classifications",
    response_model=DocumentClassificationsListResponse,
)
async def get_document_classifications(
    document_id: UUID,
    version_id: UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_READ_ROLES)
    version = await _resolve_authorized_version(db, doc=doc, version_id=version_id)

    rows = (
        await db.execute(
            select(PageClassification)
            .where(
                PageClassification.project_id == doc.project_id,
                PageClassification.document_id == doc.id,
                PageClassification.document_version_id == version.id,
                PageClassification.is_active.is_(True),
            )
            .order_by(PageClassification.page_number.asc(), PageClassification.id.asc())
        )
    ).scalars().all()

    active_gen = max((r.classifier_generation for r in rows), default=None)
    return DocumentClassificationsListResponse(
        document_id=doc.id,
        version_id=version.id,
        classifier_generation=active_gen,
        items=[_serialize_classification(r) for r in rows],
        total=len(rows),
    )


@router.get(
    "/documents/{document_id}/sections",
    response_model=DocumentSectionsListResponse,
)
async def get_document_sections(
    document_id: UUID,
    version_id: UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_READ_ROLES)
    version = await _resolve_authorized_version(db, doc=doc, version_id=version_id)

    latest_gen = (
        await db.execute(
            select(func.max(DocumentSection.classifier_generation)).where(
                DocumentSection.project_id == doc.project_id,
                DocumentSection.document_id == doc.id,
                DocumentSection.document_version_id == version.id,
            )
        )
    ).scalar_one_or_none()

    if latest_gen is None:
        return DocumentSectionsListResponse(
            document_id=doc.id,
            version_id=version.id,
            classifier_generation=None,
            items=[],
            total=0,
        )

    sections = (
        await db.execute(
            select(DocumentSection)
            .where(
                DocumentSection.project_id == doc.project_id,
                DocumentSection.document_id == doc.id,
                DocumentSection.document_version_id == version.id,
                DocumentSection.classifier_generation == latest_gen,
            )
            .order_by(DocumentSection.section_index.asc())
        )
    ).scalars().all()

    return DocumentSectionsListResponse(
        document_id=doc.id,
        version_id=version.id,
        classifier_generation=int(latest_gen),
        items=[_serialize_section(sec) for sec in sections],
        total=len(sections),
    )


@router.post(
    "/documents/{document_id}/classifications/{classification_id}/confirm",
    response_model=PageClassificationResponse,
)
async def confirm_classification(
    document_id: UUID,
    classification_id: UUID,
    payload: ConfirmPageClassificationRequest = ConfirmPageClassificationRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_WRITE_ROLES)
    await require_project_role(
        db,
        doc.project_id,
        current_user.id,
        PROJECT_WRITE_ROLES,
        forbidden_detail="Viewers cannot confirm page classifications.",
    )
    await _verify_classification_belongs_to_document(
        db,
        document_id=doc.id,
        project_id=doc.project_id,
        classification_id=classification_id,
    )

    try:
        updated = await confirm_page_classification(
            db,
            page_classification_id=classification_id,
            project_id=doc.project_id,
            authenticated_user_id=current_user.id,
            reason=payload.reason,
        )
    except ClassificationAuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ClassificationValidationError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return _serialize_classification(updated)


@router.post(
    "/documents/{document_id}/classifications/{classification_id}/override",
    response_model=OverridePageClassificationResponse,
)
async def override_classification(
    document_id: UUID,
    classification_id: UUID,
    payload: OverridePageClassificationRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_WRITE_ROLES)
    await require_project_role(
        db,
        doc.project_id,
        current_user.id,
        PROJECT_WRITE_ROLES,
        forbidden_detail="Viewers cannot override page classifications.",
    )
    await _verify_classification_belongs_to_document(
        db,
        document_id=doc.id,
        project_id=doc.project_id,
        classification_id=classification_id,
    )

    try:
        updated, sections = await override_page_classification(
            db,
            page_classification_id=classification_id,
            project_id=doc.project_id,
            authenticated_user_id=current_user.id,
            new_category=payload.new_category,
            reason=payload.reason,
        )
    except ClassificationAuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ClassificationValidationError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return OverridePageClassificationResponse(
        classification=_serialize_classification(updated),
        sections=[_serialize_section(sec) for sec in sections],
    )
