"""Transactional BOQ review & approval service with RBAC and invariant enforcement.

Preserves:
- Immutable original extracted evidence.
- Separate corrected and approved values.
- Strictly append-only ``boq_review_events``.
- Strict project isolation and existing project RBAC (``PROJECT_WRITE_ROLES``).
- Deterministic lock order (``boq_extractions`` -> ``boq_line_items`` -> ``boq_summaries``)
  to prevent deadlocks and serialize concurrent approval attempts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.boq import (
    BOQExtraction,
    BOQLineItem,
    BOQReviewEvent,
    BOQReviewEventType,
    BOQReviewStatus,
    BOQSummary,
)
from backend.services.project_service import PROJECT_WRITE_ROLES, get_project_role

BOQ_REVIEW_ROLES = PROJECT_WRITE_ROLES


class BOQReviewError(RuntimeError):
    """Base domain error for BOQ review operations."""


class BOQNotFoundError(BOQReviewError):
    """Raised when a BOQ record does not exist in the specified project."""


class BOQUnauthorizedError(BOQReviewError):
    """Raised when a user lacks permission to review/approve a project's BOQ."""


class BOQStateTransitionError(BOQReviewError):
    """Raised when a review lifecycle transition is invalid."""


class BOQApprovalValidationError(BOQReviewError):
    """Raised when extraction approval invariants are not satisfied."""


class BOQValidationError(BOQReviewError):
    """Raised when review correction or override inputs fail validation."""


_LINE_ITEM_STR_LIMITS: dict[str, tuple[str, int]] = {
    "description": ("corrected_description", 4000),
    "grade": ("corrected_grade", 255),
    "unit": ("corrected_unit", 64),
}
_LINE_ITEM_NUM_SPECS: dict[str, tuple[str, int, int, Decimal, Decimal | None]] = {
    "quantity": ("corrected_quantity", 12, 6, Decimal("0"), None),
    "rate": ("corrected_rate", 14, 4, Decimal("0"), None),
    "amount": ("corrected_amount", 16, 2, Decimal("0"), None),
}
_SUMMARY_NUM_SPECS: dict[str, tuple[str, int, int, Decimal, Decimal | None]] = {
    "subtotal": ("corrected_subtotal", 16, 2, Decimal("0"), None),
    "gst_rate_pct": ("corrected_gst_rate_pct", 3, 3, Decimal("0"), Decimal("100")),
    "gst_amount": ("corrected_gst_amount", 16, 2, Decimal("0"), None),
    "grand_total": ("corrected_grand_total", 16, 2, Decimal("0"), None),
}
PERMITTED_LINE_ITEM_CORRECTION_FIELDS = frozenset(_LINE_ITEM_STR_LIMITS) | frozenset(_LINE_ITEM_NUM_SPECS)
PERMITTED_SUMMARY_CORRECTION_FIELDS = frozenset(_SUMMARY_NUM_SPECS)
_MAX_COMMENT_LEN = 2000


def _validate_comment(comment: str | None, *, required: bool) -> str | None:
    if comment is None:
        if required:
            raise BOQValidationError("A non-empty review comment is required.")
        return None
    if not isinstance(comment, str):
        raise BOQValidationError("Review comment must be a string.")
    clean = comment.strip()
    if not clean:
        if required:
            raise BOQValidationError("A non-empty review comment is required.")
        return None
    if len(clean) > _MAX_COMMENT_LEN:
        raise BOQValidationError(f"Review comment must not exceed {_MAX_COMMENT_LEN} characters.")
    return clean


def _validate_decimal_value(
    raw: Any,
    *,
    field_name: str,
    max_int_digits: int,
    max_scale: int,
    min_val: Decimal,
    max_val: Decimal | None,
) -> Decimal:
    if raw is None or isinstance(raw, bool):
        raise BOQValidationError(f"Field {field_name!r} must be a valid decimal value.")
    if isinstance(raw, Decimal):
        val = raw
    elif isinstance(raw, (int, str)):
        text_val = str(raw).strip()
        if not text_val:
            raise BOQValidationError(f"Field {field_name!r} cannot be blank.")
        try:
            val = Decimal(text_val)
        except InvalidOperation as exc:
            raise BOQValidationError(f"Field {field_name!r} is not a valid decimal.") from exc
    else:
        raise BOQValidationError(f"Field {field_name!r} must be a decimal string or number (not float).")

    if not val.is_finite():
        raise BOQValidationError(f"Field {field_name!r} must be finite (NaN/Infinity rejected).")
    if val < min_val:
        raise BOQValidationError(f"Field {field_name!r} must be >= {min_val}.")
    if max_val is not None and val > max_val:
        raise BOQValidationError(f"Field {field_name!r} must be <= {max_val}.")

    _, digits, exp = val.as_tuple()
    assert isinstance(exp, int)
    scale = -exp if exp < 0 else 0
    int_digits = max(len(digits) - scale, 1) if digits else 1
    if exp > 0:
        int_digits = len(digits) + exp
    if scale > max_scale:
        raise BOQValidationError(f"Field {field_name!r} exceeds maximum decimal scale ({max_scale}).")
    if int_digits > max_int_digits:
        raise BOQValidationError(f"Field {field_name!r} exceeds maximum integer precision ({max_int_digits} digits).")
    return val


def _json_safe_value(value: Any) -> Any:
    return format(value, "f") if isinstance(value, Decimal) else value


async def _get_db_now(session: AsyncSession) -> datetime:
    db_now = (await session.execute(select(func.now()))).scalar_one()
    return db_now if db_now.tzinfo is not None else db_now.replace(tzinfo=timezone.utc)


async def _require_reviewer(
    session: AsyncSession,
    project_id: UUID,
    reviewer_id: UUID,
) -> None:
    role = await get_project_role(session, project_id, reviewer_id)
    if role is None or role not in BOQ_REVIEW_ROLES:
        raise BOQUnauthorizedError(
            f"User {reviewer_id} is not authorized to review BOQ records in project {project_id}."
        )


async def _lock_extraction(
    session: AsyncSession,
    project_id: UUID,
    extraction_id: UUID,
) -> BOQExtraction:
    extraction = (
        await session.execute(
            select(BOQExtraction)
            .where(
                BOQExtraction.id == extraction_id,
                BOQExtraction.project_id == project_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if extraction is None:
        raise BOQNotFoundError(
            f"BOQExtraction {extraction_id} not found in project {project_id}."
        )
    return extraction


async def start_extraction_review(
    session: AsyncSession,
    *,
    project_id: UUID,
    extraction_id: UUID,
    reviewer_id: UUID,
    comment: str | None = None,
) -> BOQExtraction:
    """Transition an extraction (and its ``extracted`` children) to ``under_review`` atomically."""
    try:
        clean_comment = _validate_comment(comment, required=False)
        extraction = await _lock_extraction(session, project_id, extraction_id)
        await _require_reviewer(session, project_id, reviewer_id)
        if extraction.review_status is not BOQReviewStatus.EXTRACTED:
            raise BOQStateTransitionError(
                f"Cannot start review: extraction status is {extraction.review_status.value!r}."
            )
        db_now = await _get_db_now(session)
        extraction.review_status = BOQReviewStatus.UNDER_REVIEW
        extraction.reviewed_by = reviewer_id
        extraction.reviewed_at = db_now
        if clean_comment is not None:
            extraction.review_comment = clean_comment

        # Consistent lock order: extraction -> line_items -> summary
        items = (
            await session.execute(
                select(BOQLineItem)
                .where(
                    BOQLineItem.extraction_id == extraction.id,
                    BOQLineItem.project_id == project_id,
                )
                .order_by(BOQLineItem.row_index.asc())
                .with_for_update()
            )
        ).scalars().all()
        for it in items:
            if it.review_status is BOQReviewStatus.EXTRACTED:
                it.review_status = BOQReviewStatus.UNDER_REVIEW
                it.reviewed_by = reviewer_id
                it.reviewed_at = db_now

        summary = (
            await session.execute(
                select(BOQSummary)
                .where(
                    BOQSummary.extraction_id == extraction.id,
                    BOQSummary.project_id == project_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if summary is not None and summary.review_status is BOQReviewStatus.EXTRACTED:
            summary.review_status = BOQReviewStatus.UNDER_REVIEW
            summary.reviewed_by = reviewer_id
            summary.reviewed_at = db_now

        session.add(
            BOQReviewEvent(
                id=uuid4(),
                project_id=project_id,
                extraction_id=extraction.id,
                line_item_id=None,
                reviewer_id=reviewer_id,
                event_type=BOQReviewEventType.START_REVIEW,
                review_comment=clean_comment,
            )
        )
        await session.commit()
        await session.refresh(extraction)
        return extraction
    except Exception:
        await session.rollback()
        raise


async def correct_boq_line_item_field(
    session: AsyncSession,
    *,
    project_id: UUID,
    extraction_id: UUID,
    line_item_id: UUID,
    reviewer_id: UUID,
    field_name: str,
    corrected_value: Any,
    comment: str,
) -> BOQLineItem:
    """Record a validated correction on a line item without altering original extracted evidence."""
    try:
        clean_field = (field_name or "").strip()
        if clean_field not in PERMITTED_LINE_ITEM_CORRECTION_FIELDS:
            raise BOQValidationError(
                f"Field {field_name!r} is not permitted for line-item correction."
            )
        clean_comment = _validate_comment(comment, required=True)

        if clean_field in _LINE_ITEM_STR_LIMITS:
            attr_name, max_len = _LINE_ITEM_STR_LIMITS[clean_field]
            if not isinstance(corrected_value, str) or not corrected_value.strip():
                raise BOQValidationError(f"Field {clean_field!r} must be a non-empty string.")
            new_val: Any = corrected_value.strip()
            if len(new_val) > max_len:
                raise BOQValidationError(f"Field {clean_field!r} exceeds maximum length ({max_len}).")
        else:
            attr_name, max_int, max_scale, min_val, max_val = _LINE_ITEM_NUM_SPECS[clean_field]
            new_val = _validate_decimal_value(
                corrected_value,
                field_name=clean_field,
                max_int_digits=max_int,
                max_scale=max_scale,
                min_val=min_val,
                max_val=max_val,
            )

        extraction = await _lock_extraction(session, project_id, extraction_id)
        await _require_reviewer(session, project_id, reviewer_id)
        if extraction.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Extraction must be 'under_review' to correct line items (current: {extraction.review_status.value!r})."
            )

        item = (
            await session.execute(
                select(BOQLineItem)
                .where(
                    BOQLineItem.id == line_item_id,
                    BOQLineItem.extraction_id == extraction_id,
                    BOQLineItem.project_id == project_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if item is None:
            raise BOQNotFoundError(
                f"BOQLineItem {line_item_id} not found in extraction {extraction_id}."
            )
        if item.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Line item must be 'under_review' to accept corrections (current: {item.review_status.value!r})."
            )

        orig_attr_map = {
            "description": "original_description",
            "grade": "original_grade",
            "unit": "original_unit",
            "quantity": "normalized_quantity",
            "rate": "normalized_rate",
            "amount": "normalized_amount",
        }
        prev_corr = getattr(item, attr_name)
        previous_value = prev_corr if prev_corr is not None else getattr(item, orig_attr_map[clean_field])

        db_now = await _get_db_now(session)
        setattr(item, attr_name, new_val)
        item.reviewed_by = reviewer_id
        item.reviewed_at = db_now

        session.add(
            BOQReviewEvent(
                id=uuid4(),
                project_id=project_id,
                extraction_id=extraction_id,
                line_item_id=item.id,
                reviewer_id=reviewer_id,
                event_type=BOQReviewEventType.FIELD_CORRECTED,
                field_name=clean_field,
                original_value=_json_safe_value(previous_value),
                corrected_value=_json_safe_value(new_val),
                review_comment=clean_comment,
            )
        )
        await session.commit()
        await session.refresh(item)
        return item
    except Exception:
        await session.rollback()
        raise


async def correct_boq_summary_field(
    session: AsyncSession,
    *,
    project_id: UUID,
    extraction_id: UUID,
    reviewer_id: UUID,
    field_name: str,
    corrected_value: Any,
    comment: str,
) -> BOQSummary:
    """Record a validated correction on a BOQ summary without altering original extracted values."""
    try:
        clean_field = (field_name or "").strip()
        if clean_field not in PERMITTED_SUMMARY_CORRECTION_FIELDS:
            raise BOQValidationError(
                f"Field {field_name!r} is not permitted for summary correction."
            )
        clean_comment = _validate_comment(comment, required=True)
        attr_name, max_int, max_scale, min_val, max_val = _SUMMARY_NUM_SPECS[clean_field]
        new_val = _validate_decimal_value(
            corrected_value,
            field_name=clean_field,
            max_int_digits=max_int,
            max_scale=max_scale,
            min_val=min_val,
            max_val=max_val,
        )

        extraction = await _lock_extraction(session, project_id, extraction_id)
        await _require_reviewer(session, project_id, reviewer_id)
        if extraction.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Extraction must be 'under_review' to correct summary (current: {extraction.review_status.value!r})."
            )

        summary = (
            await session.execute(
                select(BOQSummary)
                .where(
                    BOQSummary.extraction_id == extraction_id,
                    BOQSummary.project_id == project_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if summary is None:
            raise BOQNotFoundError(
                f"BOQSummary not found for extraction {extraction_id} in project {project_id}."
            )
        if summary.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Summary must be 'under_review' to accept corrections (current: {summary.review_status.value!r})."
            )

        orig_attr_map = {
            "subtotal": "normalized_subtotal",
            "gst_rate_pct": "normalized_gst_rate_pct",
            "gst_amount": "normalized_gst_amount",
            "grand_total": "normalized_grand_total",
        }
        prev_corr = getattr(summary, attr_name)
        previous_value = prev_corr if prev_corr is not None else getattr(summary, orig_attr_map[clean_field])

        db_now = await _get_db_now(session)
        setattr(summary, attr_name, new_val)
        summary.reviewed_by = reviewer_id
        summary.reviewed_at = db_now

        session.add(
            BOQReviewEvent(
                id=uuid4(),
                project_id=project_id,
                extraction_id=extraction_id,
                line_item_id=None,
                reviewer_id=reviewer_id,
                event_type=BOQReviewEventType.FIELD_CORRECTED,
                field_name=f"summary.{clean_field}",
                original_value=_json_safe_value(previous_value),
                corrected_value=_json_safe_value(new_val),
                review_comment=clean_comment,
            )
        )
        await session.commit()
        await session.refresh(summary)
        return summary
    except Exception:
        await session.rollback()
        raise


async def list_boq_review_events(
    session: AsyncSession,
    *,
    project_id: UUID,
    extraction_id: UUID,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[BOQReviewEvent], int]:
    """Return paginated append-only review events for an extraction in chronological order."""
    exists = (
        await session.execute(
            select(BOQExtraction.id).where(
                BOQExtraction.id == extraction_id,
                BOQExtraction.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if exists is None:
        raise BOQNotFoundError(
            f"BOQExtraction {extraction_id} not found in project {project_id}."
        )

    base = select(BOQReviewEvent).where(
        BOQReviewEvent.extraction_id == extraction_id,
        BOQReviewEvent.project_id == project_id,
    )
    total = (
        await session.execute(select(func.count()).select_from(base.subquery()))
    ).scalar_one()
    events = (
        await session.execute(
            base.order_by(BOQReviewEvent.created_at.asc(), BOQReviewEvent.id.asc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return list(events), int(total)


async def approve_boq_line_item(
    session: AsyncSession,
    *,
    project_id: UUID,
    extraction_id: UUID,
    line_item_id: UUID,
    reviewer_id: UUID,
    approved_quantity: Decimal | None = None,
    approved_rate: Decimal | None = None,
    approved_amount: Decimal | None = None,
    comment: str | None = None,
) -> BOQLineItem:
    """Approve one ``under_review`` BOQ line item, appending an immutable audit event."""
    try:
        clean_comment = _validate_comment(comment, required=False)
        extraction = await _lock_extraction(session, project_id, extraction_id)
        await _require_reviewer(session, project_id, reviewer_id)
        if extraction.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Extraction must be 'under_review' to approve line items (current: {extraction.review_status.value!r})."
            )
        if approved_quantity is not None:
            approved_quantity = _validate_decimal_value(approved_quantity, field_name="quantity", max_int_digits=12, max_scale=6, min_val=Decimal("0"), max_val=None)
        if approved_rate is not None:
            approved_rate = _validate_decimal_value(approved_rate, field_name="rate", max_int_digits=14, max_scale=4, min_val=Decimal("0"), max_val=None)
        if approved_amount is not None:
            approved_amount = _validate_decimal_value(approved_amount, field_name="amount", max_int_digits=16, max_scale=2, min_val=Decimal("0"), max_val=None)
        item = (
            await session.execute(
                select(BOQLineItem)
                .where(
                    BOQLineItem.id == line_item_id,
                    BOQLineItem.extraction_id == extraction_id,
                    BOQLineItem.project_id == project_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if item is None:
            raise BOQNotFoundError(
                f"BOQLineItem {line_item_id} not found in extraction {extraction_id}."
            )
        if item.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Line item must be 'under_review' before approval (current: {item.review_status.value!r})."
            )
        db_now = await _get_db_now(session)
        item.review_status = BOQReviewStatus.APPROVED
        item.approved_quantity = (
            approved_quantity
            if approved_quantity is not None
            else (item.corrected_quantity if item.corrected_quantity is not None else item.normalized_quantity)
        )
        item.approved_rate = (
            approved_rate
            if approved_rate is not None
            else (item.corrected_rate if item.corrected_rate is not None else item.normalized_rate)
        )
        item.approved_amount = (
            approved_amount
            if approved_amount is not None
            else (item.corrected_amount if item.corrected_amount is not None else item.normalized_amount)
        )
        item.reviewed_by = reviewer_id
        item.reviewed_at = db_now
        item.approved_by = reviewer_id
        item.approved_at = db_now

        session.add(
            BOQReviewEvent(
                id=uuid4(),
                project_id=project_id,
                extraction_id=extraction_id,
                line_item_id=item.id,
                reviewer_id=reviewer_id,
                event_type=BOQReviewEventType.ITEM_APPROVED,
                review_comment=clean_comment,
            )
        )
        await session.commit()
        await session.refresh(item)
        return item
    except Exception:
        await session.rollback()
        raise


async def approve_boq_summary(
    session: AsyncSession,
    *,
    project_id: UUID,
    extraction_id: UUID,
    reviewer_id: UUID,
    approved_subtotal: Decimal | None = None,
    approved_gst_rate_pct: Decimal | None = None,
    approved_gst_amount: Decimal | None = None,
    approved_grand_total: Decimal | None = None,
) -> BOQSummary:
    """Approve an ``under_review`` BOQ summary atomically."""
    try:
        extraction = await _lock_extraction(session, project_id, extraction_id)
        await _require_reviewer(session, project_id, reviewer_id)
        if extraction.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Extraction must be 'under_review' to approve summary (current: {extraction.review_status.value!r})."
            )
        if approved_subtotal is not None:
            approved_subtotal = _validate_decimal_value(approved_subtotal, field_name="subtotal", max_int_digits=16, max_scale=2, min_val=Decimal("0"), max_val=None)
        if approved_gst_rate_pct is not None:
            approved_gst_rate_pct = _validate_decimal_value(approved_gst_rate_pct, field_name="gst_rate_pct", max_int_digits=3, max_scale=3, min_val=Decimal("0"), max_val=Decimal("100"))
        if approved_gst_amount is not None:
            approved_gst_amount = _validate_decimal_value(approved_gst_amount, field_name="gst_amount", max_int_digits=16, max_scale=2, min_val=Decimal("0"), max_val=None)
        if approved_grand_total is not None:
            approved_grand_total = _validate_decimal_value(approved_grand_total, field_name="grand_total", max_int_digits=16, max_scale=2, min_val=Decimal("0"), max_val=None)
        summary = (
            await session.execute(
                select(BOQSummary)
                .where(
                    BOQSummary.extraction_id == extraction_id,
                    BOQSummary.project_id == project_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if summary is None:
            raise BOQNotFoundError(
                f"BOQSummary not found for extraction {extraction_id} in project {project_id}."
            )
        if summary.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Summary must be 'under_review' before approval (current: {summary.review_status.value!r})."
            )
        db_now = await _get_db_now(session)
        summary.review_status = BOQReviewStatus.APPROVED
        summary.approved_subtotal = (
            approved_subtotal
            if approved_subtotal is not None
            else (summary.corrected_subtotal if summary.corrected_subtotal is not None else summary.normalized_subtotal)
        )
        summary.approved_gst_rate_pct = (
            approved_gst_rate_pct
            if approved_gst_rate_pct is not None
            else (summary.corrected_gst_rate_pct if summary.corrected_gst_rate_pct is not None else summary.normalized_gst_rate_pct)
        )
        summary.approved_gst_amount = (
            approved_gst_amount
            if approved_gst_amount is not None
            else (summary.corrected_gst_amount if summary.corrected_gst_amount is not None else summary.normalized_gst_amount)
        )
        summary.approved_grand_total = (
            approved_grand_total
            if approved_grand_total is not None
            else (summary.corrected_grand_total if summary.corrected_grand_total is not None else summary.normalized_grand_total)
        )
        summary.reviewed_by = reviewer_id
        summary.reviewed_at = db_now
        summary.approved_by = reviewer_id
        summary.approved_at = db_now
        await session.commit()
        await session.refresh(summary)
        return summary
    except Exception:
        await session.rollback()
        raise


async def approve_boq_extraction(
    session: AsyncSession,
    *,
    project_id: UUID,
    extraction_id: UUID,
    reviewer_id: UUID,
    comment: str | None = None,
) -> BOQExtraction:
    """Atomically approve a BOQ extraction after enforcing all review invariants.

    Invariants (also enforced by PostgreSQL trigger ``protect_boq_extraction_evidence``):
    1. Reviewer must be project owner, admin, or engineer.
    2. Extraction must currently be ``under_review``.
    3. All child line items must be ``approved`` (zero extracted/under_review/rejected).
    4. If a ``boq_summaries`` row exists, it must be ``approved``.
    5. Appends an immutable ``EXTRACTION_APPROVED`` review event in the same transaction.
    """
    try:
        extraction = await _lock_extraction(session, project_id, extraction_id)
        await _require_reviewer(session, project_id, reviewer_id)

        if extraction.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Extraction must be 'under_review' before approval "
                f"(current: {extraction.review_status.value!r})."
            )

        items = (
            await session.execute(
                select(BOQLineItem)
                .where(
                    BOQLineItem.extraction_id == extraction_id,
                    BOQLineItem.project_id == project_id,
                )
                .order_by(BOQLineItem.row_index.asc())
                .with_for_update()
            )
        ).scalars().all()

        non_approved = [it for it in items if it.review_status is not BOQReviewStatus.APPROVED]
        if non_approved:
            counts: dict[str, int] = {}
            for it in non_approved:
                key = it.review_status.value
                counts[key] = counts.get(key, 0) + 1
            raise BOQApprovalValidationError(
                f"Cannot approve extraction {extraction_id}: "
                f"{len(non_approved)} of {len(items)} line item(s) not approved ({counts})."
            )

        summary = (
            await session.execute(
                select(BOQSummary)
                .where(
                    BOQSummary.extraction_id == extraction_id,
                    BOQSummary.project_id == project_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if summary is not None and summary.review_status is not BOQReviewStatus.APPROVED:
            raise BOQApprovalValidationError(
                f"Cannot approve extraction {extraction_id}: "
                f"summary review_status is {summary.review_status.value!r}, expected 'approved'."
            )

        db_now = await _get_db_now(session)
        extraction.review_status = BOQReviewStatus.APPROVED
        extraction.approved_by = reviewer_id
        extraction.approved_at = db_now
        if comment is not None:
            extraction.review_comment = comment

        session.add(
            BOQReviewEvent(
                id=uuid4(),
                project_id=project_id,
                extraction_id=extraction.id,
                line_item_id=None,
                reviewer_id=reviewer_id,
                event_type=BOQReviewEventType.EXTRACTION_APPROVED,
                review_comment=comment,
            )
        )
        await session.commit()
        await session.refresh(extraction)
        return extraction
    except Exception:
        await session.rollback()
        raise


async def reject_boq_extraction(
    session: AsyncSession,
    *,
    project_id: UUID,
    extraction_id: UUID,
    reviewer_id: UUID,
    comment: str | None = None,
) -> BOQExtraction:
    """Atomically reject an ``under_review`` BOQ extraction and record an audit event."""
    try:
        clean_comment = _validate_comment(comment, required=True)
        extraction = await _lock_extraction(session, project_id, extraction_id)
        await _require_reviewer(session, project_id, reviewer_id)
        if extraction.review_status is not BOQReviewStatus.UNDER_REVIEW:
            raise BOQStateTransitionError(
                f"Extraction must be 'under_review' before rejection "
                f"(current: {extraction.review_status.value!r})."
            )
        db_now = await _get_db_now(session)
        extraction.review_status = BOQReviewStatus.REJECTED
        extraction.reviewed_by = reviewer_id
        extraction.reviewed_at = db_now
        extraction.review_comment = clean_comment

        session.add(
            BOQReviewEvent(
                id=uuid4(),
                project_id=project_id,
                extraction_id=extraction.id,
                line_item_id=None,
                reviewer_id=reviewer_id,
                event_type=BOQReviewEventType.EXTRACTION_REJECTED,
                review_comment=clean_comment,
            )
        )
        await session.commit()
        await session.refresh(extraction)
        return extraction
    except Exception:
        await session.rollback()
        raise
