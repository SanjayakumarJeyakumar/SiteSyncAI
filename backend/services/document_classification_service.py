"""Service layer for Phase 7D page classification persistence, section grouping, and human review.

Security & integrity guarantees:
- Strictly enforces project/document/version/page isolation.
- Enforces server-side project role authorization (owner/admin/engineer) for overrides
  and confirmations — never trusts frontend-supplied reviewer IDs.
- Preserves immutable original predictions via DB trigger and appends every review
  decision to ``page_classification_review_events``.
- Uses ``FOR UPDATE`` row locking during concurrent reviews/overrides.
- Atomically rebuilds ``document_sections`` inside the same transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.document import DocumentPage, DocumentUnitType, DocumentVersion
from backend.models.document_classification import (
    DocumentSection,
    PageClassification,
    PageClassificationReviewEvent,
    PageClassificationReviewStatus,
)
from backend.models.project import Project
from backend.models.project_member import ProjectMember, ProjectRole
from backend.services.document_processing.page_classifier import (
    CLASSIFIER_VERSION,
    PageDocumentCategory,
    classify_document_pages,
)

REVIEW_ALLOWED_ROLES = frozenset({ProjectRole.ADMIN, ProjectRole.ENGINEER})


class ClassificationAuthorizationError(PermissionError):
    """Raised when a user lacks permission to confirm/override page classifications."""


class ClassificationValidationError(ValueError):
    """Raised when input classification payloads or target records fail integrity checks."""


@dataclass(frozen=True)
class SectionSpan:
    section_index: int
    category: PageDocumentCategory
    start_page: int
    end_page: int
    page_count: int
    source: str  # "auto" | "human"


def group_pages_into_sections(
    classifications: list[PageClassification],
) -> list[SectionSpan]:
    """Group consecutive pages sharing the same effective category into ordered sections.

    Supports multiple non-contiguous sections of the same category (e.g. Pages 1–3 BOQ,
    Pages 4–5 ARCHITECTURAL, Pages 6–8 BOQ) and handles UNKNOWN / NEEDS_REVIEW ranges.
    Gaps in page numbering always split sections.
    """
    if not classifications:
        return []

    ordered = sorted(classifications, key=lambda c: c.page_number)
    spans: list[SectionSpan] = []

    cur_cat = ordered[0].effective_category
    cur_start = ordered[0].page_number
    cur_end = ordered[0].page_number
    cur_human = ordered[0].human_override_category is not None

    for item in ordered[1:]:
        eff = item.effective_category
        is_human = item.human_override_category is not None
        if eff == cur_cat and item.page_number == cur_end + 1:
            cur_end = item.page_number
            cur_human = cur_human or is_human
        else:
            spans.append(
                SectionSpan(
                    section_index=len(spans) + 1,
                    category=cur_cat,
                    start_page=cur_start,
                    end_page=cur_end,
                    page_count=cur_end - cur_start + 1,
                    source="human" if cur_human else "auto",
                )
            )
            cur_cat = eff
            cur_start = item.page_number
            cur_end = item.page_number
            cur_human = is_human

    spans.append(
        SectionSpan(
            section_index=len(spans) + 1,
            category=cur_cat,
            start_page=cur_start,
            end_page=cur_end,
            page_count=cur_end - cur_start + 1,
            source="human" if cur_human else "auto",
        )
    )
    return spans


async def _require_reviewer_role(
    session: AsyncSession,
    *,
    project_id: UUID,
    user_id: UUID,
) -> None:
    proj = (
        await session.execute(select(Project.owner_id).where(Project.id == project_id))
    ).scalar_one_or_none()
    if proj is None:
        raise ClassificationValidationError(f"Project {project_id} not found.")
    if proj == user_id:
        return
    role = (
        await session.execute(
            select(ProjectMember.role).where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if role not in REVIEW_ALLOWED_ROLES:
        raise ClassificationAuthorizationError(
            "Only project owners, admins, or engineers can confirm or override classifications."
        )


async def _rebuild_sections_for_generation(
    session: AsyncSession,
    *,
    project_id: UUID,
    document_id: UUID,
    document_version_id: UUID,
    classifier_generation: int,
) -> list[DocumentSection]:
    rows = (
        await session.execute(
            select(PageClassification)
            .where(
                PageClassification.document_version_id == document_version_id,
                PageClassification.classifier_generation == classifier_generation,
            )
            .order_by(PageClassification.page_number.asc())
        )
    ).scalars().all()

    await session.execute(
        delete(DocumentSection).where(
            DocumentSection.document_version_id == document_version_id,
            DocumentSection.classifier_generation == classifier_generation,
        )
    )
    spans = group_pages_into_sections(list(rows))
    section_objs = [
        DocumentSection(
            project_id=project_id,
            document_id=document_id,
            document_version_id=document_version_id,
            classifier_generation=classifier_generation,
            section_index=sp.section_index,
            category=sp.category,
            start_page=sp.start_page,
            end_page=sp.end_page,
            page_count=sp.page_count,
            source=sp.source,
        )
        for sp in spans
    ]
    session.add_all(section_objs)
    await session.flush()
    return section_objs


async def persist_page_classifications(
    session: AsyncSession,
    *,
    project_id: UUID,
    document_version_id: UUID,
    classification_results: list[dict[str, Any]],
    classifier_generation: int | None = None,
) -> tuple[list[PageClassification], list[DocumentSection]]:
    """Atomically persist Phase 7C page classification results and rebuild DocumentSection rows."""
    if not classification_results:
        raise ClassificationValidationError("classification_results must not be empty.")

    version = (
        await session.execute(
            select(DocumentVersion)
            .where(
                DocumentVersion.id == document_version_id,
                DocumentVersion.project_id == project_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if version is None:
        await session.rollback()
        raise ClassificationValidationError(
            f"DocumentVersion {document_version_id} not found in project {project_id}."
        )

    pages = (
        await session.execute(
            select(DocumentPage).where(
                DocumentPage.document_version_id == document_version_id,
                DocumentPage.unit_type == DocumentUnitType.PDF_PAGE,
            )
        )
    ).scalars().all()
    page_by_num = {int(p.unit_index): p for p in pages}

    if classifier_generation is None:
        max_gen = (
            await session.execute(
                select(func.coalesce(func.max(PageClassification.classifier_generation), 0)).where(
                    PageClassification.document_version_id == document_version_id
                )
            )
        ).scalar_one()
        gen = int(max_gen) + 1
    else:
        gen = int(classifier_generation)
        if gen < 1:
            await session.rollback()
            raise ClassificationValidationError("classifier_generation must be >= 1.")

    seen_pages: set[int] = set()
    to_insert: list[PageClassification] = []
    for item in classification_results:
        pnum = int(item["page_number"])
        if pnum in seen_pages:
            await session.rollback()
            raise ClassificationValidationError(f"Duplicate classification for page_number={pnum}.")
        seen_pages.add(pnum)

        page_row = page_by_num.get(pnum)
        if page_row is None:
            await session.rollback()
            raise ClassificationValidationError(
                f"DocumentPage not found for page_number={pnum} in version {document_version_id}."
            )

        pred_cat = PageDocumentCategory(item["predicted_category"])
        runner_raw = item.get("runner_up_category")
        runner_cat = PageDocumentCategory(runner_raw) if runner_raw is not None else None
        rev_status = PageClassificationReviewStatus(item.get("review_status", "auto"))

        to_insert.append(
            PageClassification(
                project_id=project_id,
                document_id=version.document_id,
                document_version_id=version.id,
                document_page_id=page_row.id,
                page_number=pnum,
                classifier_generation=gen,
                is_active=True,
                predicted_category=pred_cat,
                raw_score=float(item["raw_score"]),
                score_is_calibrated=bool(item.get("score_is_calibrated", False)),
                runner_up_category=runner_cat,
                runner_up_score=(
                    float(item["runner_up_score"])
                    if item.get("runner_up_score") is not None
                    else None
                ),
                evidence_json=list(item.get("evidence") or []),
                classifier_version=str(item["classifier_version"]),
                classification_method=str(item["classification_method"]),
                decision_reason=str(item.get("decision_reason") or "rules_threshold_met"),
                review_status=rev_status,
            )
        )

    try:
        # Deactivate previous active rows for these pages before inserting the new active generation.
        target_page_ids = [row.document_page_id for row in to_insert]
        await session.execute(
            update(PageClassification)
            .where(
                PageClassification.document_page_id.in_(target_page_ids),
                PageClassification.is_active.is_(True),
            )
            .values(is_active=False)
        )
        session.add_all(to_insert)
        await session.flush()

        sections = await _rebuild_sections_for_generation(
            session,
            project_id=project_id,
            document_id=version.document_id,
            document_version_id=version.id,
            classifier_generation=gen,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    for row in to_insert:
        await session.refresh(row)
    for sec in sections:
        await session.refresh(sec)
    return to_insert, sections


async def override_page_classification(
    session: AsyncSession,
    *,
    page_classification_id: UUID,
    project_id: UUID,
    authenticated_user_id: UUID,
    new_category: PageDocumentCategory | str,
    reason: str | None = None,
) -> tuple[PageClassification, list[DocumentSection]]:
    """Apply an audited human override while preserving the immutable original prediction."""
    await _require_reviewer_role(
        session,
        project_id=project_id,
        user_id=authenticated_user_id,
    )
    target_cat = PageDocumentCategory(new_category)
    now = datetime.now(timezone.utc)

    row = (
        await session.execute(
            select(PageClassification)
            .where(
                PageClassification.id == page_classification_id,
                PageClassification.project_id == project_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        await session.rollback()
        raise ClassificationValidationError(
            f"PageClassification {page_classification_id} not found in project {project_id}."
        )

    previous_cat = row.effective_category
    row.human_override_category = target_cat
    row.review_status = PageClassificationReviewStatus.OVERRIDDEN
    row.reviewer_id = authenticated_user_id
    row.reviewed_at = now
    row.override_reason = reason
    row.updated_at = now

    session.add(
        PageClassificationReviewEvent(
            project_id=project_id,
            page_classification_id=row.id,
            event_type="overridden",
            previous_category=previous_cat,
            new_category=target_cat,
            reason=reason,
            reviewer_id=authenticated_user_id,
        )
    )
    await session.flush()

    sections = await _rebuild_sections_for_generation(
        session,
        project_id=row.project_id,
        document_id=row.document_id,
        document_version_id=row.document_version_id,
        classifier_generation=row.classifier_generation,
    )
    await session.commit()
    await session.refresh(row)
    return row, sections


async def confirm_page_classification(
    session: AsyncSession,
    *,
    page_classification_id: UUID,
    project_id: UUID,
    authenticated_user_id: UUID,
    reason: str | None = None,
) -> PageClassification:
    """Confirm the classifier's original prediction with an append-only review event."""
    await _require_reviewer_role(
        session,
        project_id=project_id,
        user_id=authenticated_user_id,
    )
    now = datetime.now(timezone.utc)

    row = (
        await session.execute(
            select(PageClassification)
            .where(
                PageClassification.id == page_classification_id,
                PageClassification.project_id == project_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        await session.rollback()
        raise ClassificationValidationError(
            f"PageClassification {page_classification_id} not found in project {project_id}."
        )

    previous_cat = row.effective_category
    row.review_status = PageClassificationReviewStatus.CONFIRMED
    row.human_override_category = None
    row.reviewer_id = authenticated_user_id
    row.reviewed_at = now
    row.override_reason = reason
    row.updated_at = now

    session.add(
        PageClassificationReviewEvent(
            project_id=project_id,
            page_classification_id=row.id,
            event_type="confirmed",
            previous_category=previous_cat,
            new_category=row.predicted_category,
            reason=reason,
            reviewer_id=authenticated_user_id,
        )
    )
    await session.commit()
    await session.refresh(row)
    return row


def _build_classifier_page_dict(page_row: DocumentPage) -> dict[str, Any]:
    """Build a Phase 7B-compatible page dictionary directly from a persisted ``DocumentPage``."""
    meta = page_row.metadata_json if isinstance(page_row.metadata_json, dict) else {}
    tj = page_row.tables_json
    if isinstance(tj, list):
        tables = [t for t in tj if isinstance(t, dict)]
    elif isinstance(tj, dict) and isinstance(tj.get("tables"), list):
        tables = [t for t in tj["tables"] if isinstance(t, dict)]
    else:
        tables = []
    raw_blocks = meta.get("text_blocks")
    text_blocks = [b for b in raw_blocks if isinstance(b, dict)] if isinstance(raw_blocks, list) else []
    return {
        "page_number": int(page_row.unit_index),
        "status": str(meta.get("status") or "ok"),
        "raw_text": page_row.raw_text or "",
        "text_blocks": text_blocks,
        "tables": tables,
        "orientation": meta.get("orientation"),
        "page_width_pt": meta.get("page_width_pt"),
        "page_height_pt": meta.get("page_height_pt"),
        "vector_path_count": int(meta.get("vector_path_count") or 0),
        "image_coverage": float(meta.get("image_coverage") or 0.0),
    }


async def classify_and_persist_version_pages(
    session: AsyncSession,
    *,
    project_id: UUID,
    document_version_id: UUID,
    classifier_generation: int,
    classifier_fn=classify_document_pages,
) -> dict[str, Any]:
    """Run deterministic rules-v2.1.0 classification on persisted pages with generation fencing.

    Guarantees:
    - Never invokes any VLM/LLM runtime (deterministic rules only).
    - Strict generation fencing: skips if ``classifier_generation < version.published_generation``.
    - Idempotent: if rows already exist for ``(document_version_id, classifier_generation)``,
      skips duplicate insertion without modifying existing predictions.
    - Updates ``version.metadata_json["page_classification"]`` for observability without
      requiring any database schema change.
    """
    if classifier_generation < 1:
        raise ClassificationValidationError("classifier_generation must be >= 1.")

    version = (
        await session.execute(
            select(DocumentVersion)
            .where(
                DocumentVersion.id == document_version_id,
                DocumentVersion.project_id == project_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if version is None:
        await session.rollback()
        raise ClassificationValidationError(
            f"DocumentVersion {document_version_id} not found in project {project_id}."
        )

    # Generation fencing: never let an older generation overwrite a newer published generation.
    pub_gen = int(version.published_generation or 0)
    if classifier_generation < pub_gen:
        await session.rollback()
        return {
            "status": "skipped_stale_generation",
            "classifier_generation": classifier_generation,
            "published_generation": pub_gen,
            "page_count": 0,
            "section_count": 0,
        }

    # Idempotency: do not duplicate rows for an already-classified (version, generation).
    existing_count = (
        await session.execute(
            select(func.count(PageClassification.id)).where(
                PageClassification.document_version_id == document_version_id,
                PageClassification.classifier_generation == classifier_generation,
            )
        )
    ).scalar_one()
    if int(existing_count) > 0:
        sec_count = (
            await session.execute(
                select(func.count(DocumentSection.id)).where(
                    DocumentSection.document_version_id == document_version_id,
                    DocumentSection.classifier_generation == classifier_generation,
                )
            )
        ).scalar_one()
        await session.rollback()
        return {
            "status": "skipped_already_classified",
            "classifier_generation": classifier_generation,
            "page_count": int(existing_count),
            "section_count": int(sec_count),
        }

    pages = (
        await session.execute(
            select(DocumentPage)
            .where(
                DocumentPage.document_version_id == document_version_id,
                DocumentPage.unit_type == DocumentUnitType.PDF_PAGE,
            )
            .order_by(DocumentPage.unit_index.asc(), DocumentPage.id.asc())
        )
    ).scalars().all()

    if not pages:
        meta = dict(version.metadata_json or {})
        meta["page_classification"] = {
            "status": "skipped_no_pages",
            "classifier_version": CLASSIFIER_VERSION,
            "classifier_generation": classifier_generation,
            "page_count": 0,
            "section_count": 0,
        }
        version.metadata_json = meta
        await session.commit()
        return meta["page_classification"]

    page_dicts = [_build_classifier_page_dict(p) for p in pages]
    results = classifier_fn(page_dicts)

    cls_rows, sec_rows = await persist_page_classifications(
        session,
        project_id=project_id,
        document_version_id=document_version_id,
        classification_results=results,
        classifier_generation=classifier_generation,
    )

    # Record observable status on the version metadata without mutating processing_status.
    ver_after = (
        await session.execute(
            select(DocumentVersion)
            .where(
                DocumentVersion.id == document_version_id,
                DocumentVersion.project_id == project_id,
            )
            .with_for_update()
        )
    ).scalar_one()
    meta = dict(ver_after.metadata_json or {})
    status_info = {
        "status": "succeeded",
        "classifier_version": CLASSIFIER_VERSION,
        "classifier_generation": classifier_generation,
        "page_count": len(cls_rows),
        "section_count": len(sec_rows),
    }
    meta["page_classification"] = status_info
    ver_after.metadata_json = meta
    await session.commit()
    return status_info
