"""Durable PostgreSQL-backed job service for Document Intelligence processing.

Keeps DB transactions short and never holds a transaction open during PDF rendering,
Docling conversion, or PaddleOCR inference. Every worker-owned mutation fences on:
``id``, ``status = 'processing'``, ``worker_id``, ``attempts``, and DB-time lease
validity (``lease_expires_at > func.now()``). Publication additionally locks
``document_versions`` ``FOR UPDATE`` and enforces strict generation fencing
(``job.generation > version.published_generation``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import logging
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.boq import (
    BOQExtraction,
    BOQLineItem,
    BOQReconciliationStatus,
    BOQReviewStatus,
    BOQSummary,
)
from backend.models.document import (
    DocumentExtractionMethod,
    DocumentPage,
    DocumentProcessingJob,
    DocumentProcessingJobStatus,
    DocumentUnitType,
    DocumentVersion,
    DocumentVersionStatus,
)
from backend.models.document_classification import PageClassification

logger = logging.getLogger(__name__)

IDEMPOTENCY_CONSTRAINT_NAME = "uq_document_processing_jobs_project_idempotency"


class IdempotencyConflictError(RuntimeError):
    """Raised when an idempotency key is reused for a different document version."""


@dataclass(frozen=True)
class PublishOutcome:
    published: bool
    reason: str
    job_status: DocumentProcessingJobStatus | None = None
    version_status: DocumentVersionStatus | None = None
    page_count: int = 0
    boq_extraction_id: UUID | None = None
    boq_item_count: int = 0


async def get_database_now(session: AsyncSession) -> datetime:
    """Return the PostgreSQL server's current UTC-aware timestamp."""
    result = await session.execute(select(func.now()))
    db_now = result.scalar_one()
    if db_now.tzinfo is None:
        return db_now.replace(tzinfo=timezone.utc)
    return db_now


def _is_idempotency_unique_violation(error: IntegrityError) -> bool:
    orig = getattr(error, "orig", None)
    if orig is None:
        return False
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate != "23505":
        return False
    diag = getattr(orig, "diag", None)
    cname = getattr(diag, "constraint_name", None) or getattr(orig, "constraint_name", None)
    if cname is not None:
        return cname == IDEMPOTENCY_CONSTRAINT_NAME
    return IDEMPOTENCY_CONSTRAINT_NAME in str(orig)


async def create_document_processing_job(
    session: AsyncSession,
    *,
    project_id: UUID,
    document_version_id: UUID,
    idempotency_key: str | None = None,
    max_attempts: int = 3,
) -> tuple[DocumentProcessingJob, bool]:
    """Create a queued document processing job with monotonic generation and idempotency.

    Returns ``(job, created)``. Raises ``IdempotencyConflictError`` if ``idempotency_key``
    already exists in ``project_id`` for a different ``document_version_id``.
    """
    clean_key = idempotency_key.strip() if idempotency_key is not None else None
    if idempotency_key is not None and not clean_key:
        raise ValueError("idempotency_key cannot be blank.")
    if clean_key is not None and len(clean_key) > 128:
        raise ValueError("idempotency_key must not exceed 128 characters.")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1.")

    if clean_key is not None:
        existing = (
            await session.execute(
                select(DocumentProcessingJob).where(
                    DocumentProcessingJob.project_id == project_id,
                    DocumentProcessingJob.idempotency_key == clean_key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.document_version_id != document_version_id:
                raise IdempotencyConflictError(
                    "Idempotency key already used for a different document version."
                )
            return existing, False

    # Lock the version row so concurrent job creation allocates unique monotonic generations.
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
        raise LookupError(f"DocumentVersion {document_version_id} not found in project {project_id}.")

    max_gen = (
        await session.execute(
            select(func.coalesce(func.max(DocumentProcessingJob.generation), 0)).where(
                DocumentProcessingJob.document_version_id == document_version_id
            )
        )
    ).scalar_one()
    next_generation = int(max_gen) + 1

    job = DocumentProcessingJob(
        project_id=project_id,
        document_version_id=document_version_id,
        generation=next_generation,
        status=DocumentProcessingJobStatus.QUEUED,
        attempts=0,
        max_attempts=max_attempts,
        idempotency_key=clean_key,
    )
    session.add(job)
    try:
        await session.commit()
    except IntegrityError as error:
        await session.rollback()
        if clean_key is not None and _is_idempotency_unique_violation(error):
            winner = (
                await session.execute(
                    select(DocumentProcessingJob).where(
                        DocumentProcessingJob.project_id == project_id,
                        DocumentProcessingJob.idempotency_key == clean_key,
                    )
                )
            ).scalar_one_or_none()
            if winner is not None:
                if winner.document_version_id != document_version_id:
                    raise IdempotencyConflictError(
                        "Idempotency key already used for a different document version."
                    ) from error
                return winner, False
        raise

    await session.refresh(job)
    return job, True


async def claim_next_document_job(
    session: AsyncSession,
    *,
    worker_id: str,
    lease_seconds: int = 600,
    project_id: UUID | None = None,
) -> DocumentProcessingJob | None:
    """Atomically claim the oldest queued document job using ``FOR UPDATE SKIP LOCKED``."""
    filters = [
        DocumentProcessingJob.status == DocumentProcessingJobStatus.QUEUED,
        DocumentProcessingJob.attempts < DocumentProcessingJob.max_attempts,
    ]
    if project_id is not None:
        filters.append(DocumentProcessingJob.project_id == project_id)
    stmt = (
        select(DocumentProcessingJob)
        .where(*filters)
        .order_by(DocumentProcessingJob.created_at.asc(), DocumentProcessingJob.id.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None

    db_now = await get_database_now(session)
    job.transition_to(
        DocumentProcessingJobStatus.PROCESSING,
        worker_id=worker_id,
        lease_expires_at=db_now + timedelta(seconds=lease_seconds),
        at=db_now,
    )
    await session.commit()
    await session.refresh(job)
    return job


async def renew_document_job_lease(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    claimed_attempts: int,
    lease_seconds: int = 600,
) -> datetime | None:
    """Extend a job's lease using PostgreSQL server time if still owned and unexpired."""
    stmt = (
        select(DocumentProcessingJob)
        .where(
            DocumentProcessingJob.id == job_id,
            DocumentProcessingJob.status == DocumentProcessingJobStatus.PROCESSING,
            DocumentProcessingJob.worker_id == worker_id,
            DocumentProcessingJob.attempts == claimed_attempts,
            DocumentProcessingJob.lease_expires_at.is_not(None),
            DocumentProcessingJob.lease_expires_at > func.now(),
        )
        .with_for_update()
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None

    db_now = await get_database_now(session)
    new_lease = db_now + timedelta(seconds=lease_seconds)
    job.heartbeat_at = db_now
    job.lease_expires_at = new_lease
    job.updated_at = db_now
    await session.commit()
    return new_lease


async def recover_stale_document_jobs(
    session: AsyncSession,
    *,
    limit: int = 50,
    project_id: UUID | None = None,
) -> dict[str, int]:
    """Requeue or permanently fail ``processing`` document jobs with expired DB leases."""
    filters = [
        DocumentProcessingJob.status == DocumentProcessingJobStatus.PROCESSING,
        DocumentProcessingJob.lease_expires_at.is_not(None),
        DocumentProcessingJob.lease_expires_at <= func.now(),
    ]
    if project_id is not None:
        filters.append(DocumentProcessingJob.project_id == project_id)
    stmt = (
        select(DocumentProcessingJob)
        .where(*filters)
        .order_by(DocumentProcessingJob.lease_expires_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    stale_jobs = (await session.execute(stmt)).scalars().all()
    if not stale_jobs:
        await session.rollback()
        return {"requeued": 0, "failed": 0}

    db_now = await get_database_now(session)
    requeued = 0
    failed = 0
    for job in stale_jobs:
        if job.attempts < job.max_attempts:
            job.transition_to(
                DocumentProcessingJobStatus.QUEUED,
                error_code="LEASE_EXPIRED",
                at=db_now,
            )
            requeued += 1
        else:
            job.transition_to(
                DocumentProcessingJobStatus.FAILED,
                error_code="LEASE_EXPIRED_MAX_ATTEMPTS",
                at=db_now,
            )
            failed += 1
            # Never clobber a newer already-published version.
            version = (
                await session.execute(
                    select(DocumentVersion)
                    .where(DocumentVersion.id == job.document_version_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if version is not None and job.generation > version.published_generation:
                version.processing_status = DocumentVersionStatus.FAILED
                version.latest_job_id = job.id
                meta = dict(version.metadata_json or {})
                meta["last_error_code"] = "LEASE_EXPIRED_MAX_ATTEMPTS"
                meta["outcome_code"] = "LEASE_EXPIRED_MAX_ATTEMPTS"
                version.metadata_json = meta

    await session.commit()
    logger.info("Recovered stale document jobs: requeued=%d failed=%d", requeued, failed)
    return {"requeued": requeued, "failed": failed}


async def mark_document_job_failed_or_retry(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    claimed_attempts: int,
    error_code: str,
    retryable: bool,
    outcome_code: str | None = None,
    require_valid_lease: bool = True,
) -> DocumentProcessingJobStatus | None:
    """Fenced failure handler that retries if allowed or terminally fails job and version."""
    filters = [
        DocumentProcessingJob.id == job_id,
        DocumentProcessingJob.status == DocumentProcessingJobStatus.PROCESSING,
        DocumentProcessingJob.worker_id == worker_id,
        DocumentProcessingJob.attempts == claimed_attempts,
    ]
    if require_valid_lease:
        filters.append(DocumentProcessingJob.lease_expires_at.is_not(None))
        filters.append(DocumentProcessingJob.lease_expires_at > func.now())

    job = (
        await session.execute(select(DocumentProcessingJob).where(*filters).with_for_update())
    ).scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None

    db_now = await get_database_now(session)
    target = (
        DocumentProcessingJobStatus.QUEUED
        if retryable and job.attempts < job.max_attempts
        else DocumentProcessingJobStatus.FAILED
    )
    job.transition_to(target, error_code=error_code, at=db_now)

    if target is DocumentProcessingJobStatus.FAILED:
        version = (
            await session.execute(
                select(DocumentVersion)
                .where(DocumentVersion.id == job.document_version_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if version is not None and job.generation > version.published_generation:
            version.processing_status = DocumentVersionStatus.FAILED
            version.latest_job_id = job.id
            meta = dict(version.metadata_json or {})
            meta["last_error_code"] = error_code
            meta["outcome_code"] = outcome_code or error_code
            version.metadata_json = meta

    await session.commit()
    return target


def _group_items_by_page(items: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for it in items:
        prov = it.get("provenance") or {}
        pnum = None
        for f in ("item", "amount", "description", "rate", "quantity", "unit", "grade"):
            pf = prov.get(f)
            if isinstance(pf, dict) and isinstance(pf.get("source_page"), int):
                pnum = pf["source_page"]
                break
        if pnum is not None:
            grouped.setdefault(pnum, []).append(it)
    return grouped


def _resolve_page_extraction_method(raw_method: str | None, fallback_engine: str | None) -> DocumentExtractionMethod:
    if raw_method == "ocr":
        return DocumentExtractionMethod.OCR
    if raw_method == "hybrid":
        return DocumentExtractionMethod.HYBRID
    if raw_method == "digital_text":
        return DocumentExtractionMethod.DIGITAL_TEXT
    if fallback_engine == "paddleocr":
        return DocumentExtractionMethod.OCR
    if fallback_engine == "hybrid":
        return DocumentExtractionMethod.HYBRID
    return DocumentExtractionMethod.DIGITAL_TEXT


def build_document_pages_from_extraction(
    extraction_result: dict[str, Any],
    *,
    document_version_id: UUID,
) -> list[DocumentPage]:
    """Build ``DocumentPage`` ORM objects from a normalized extraction result dictionary.

    Prefers retained full-page records from ``extraction_result["pages"]`` (Phase 7B) so
    non-BOQ pages keep their complete ``raw_text``, structured tables, layout metrics,
    and render metadata. Falls back to BOQ-item-derived text for legacy payloads.
    """
    doc_info = extraction_result.get("document") or {}
    engine = doc_info.get("extraction_engine")
    cls_pages = (extraction_result.get("classification") or {}).get("pages") or []
    cls_by_num = {
        int(p["page_number"]): p
        for p in cls_pages
        if isinstance(p.get("page_number"), int)
    }
    val = extraction_result.get("validation") or {}
    page_results = {
        int(p["page_number"]): p
        for p in (val.get("page_results") or [])
        if isinstance(p.get("page_number"), int)
    }
    items_by_page = _group_items_by_page(extraction_result.get("items") or [])
    retained_pages = extraction_result.get("pages") or []

    if retained_pages:
        pages_out: list[DocumentPage] = []
        for pg in sorted(
            (p for p in retained_pages if isinstance(p, dict) and isinstance(p.get("page_number"), int)),
            key=lambda p: int(p["page_number"]),
        ):
            pnum = int(pg["page_number"])
            if pnum < 1:
                continue
            cls_pg = cls_by_num.get(pnum) or {}
            p_res = page_results.get(pnum, {})
            p_items = items_by_page.get(pnum, [])
            p_tables = pg.get("tables") or []
            p_blocks = pg.get("text_blocks") or []

            tables_payload: dict[str, Any] | None = None
            if p_tables and p_items:
                tables_payload = {"tables": p_tables, "items": p_items}
            elif p_tables:
                tables_payload = {"tables": p_tables}
            elif p_items:
                tables_payload = {"items": p_items}

            raw_conf = pg.get("ocr_confidence")
            avg_conf = (
                round(float(raw_conf), 6)
                if isinstance(raw_conf, (int, float)) and 0.0 <= float(raw_conf) <= 1.0
                else None
            )
            pages_out.append(
                DocumentPage(
                    document_version_id=document_version_id,
                    unit_type=DocumentUnitType.PDF_PAGE,
                    unit_index=pnum,
                    unit_label=f"Page {pnum}",
                    raw_text=pg.get("raw_text") or None,
                    extraction_method=_resolve_page_extraction_method(pg.get("extraction_method"), engine),
                    extraction_confidence=avg_conf,
                    tables_json=tables_payload,
                    metadata_json={
                        "classification": cls_pg.get("classification"),
                        "engine": pg.get("engine"),
                        "status": pg.get("status"),
                        "char_count": pg.get("char_count", cls_pg.get("char_count")),
                        "image_coverage": pg.get("image_coverage", cls_pg.get("image_coverage")),
                        "image_count": pg.get("image_count", cls_pg.get("image_count")),
                        "vector_path_count": pg.get("vector_path_count", cls_pg.get("vector_path_count")),
                        "page_width_pt": pg.get("page_width_pt", cls_pg.get("page_width_pt")),
                        "page_height_pt": pg.get("page_height_pt", cls_pg.get("page_height_pt")),
                        "orientation": pg.get("orientation", cls_pg.get("orientation")),
                        "rotation_deg": pg.get("rotation_deg", cls_pg.get("rotation_deg")),
                        "deskew": pg.get("deskew", cls_pg.get("deskew")),
                        "render_metadata": pg.get("render_metadata"),
                        "text_block_count": len(p_blocks),
                        "text_blocks": p_blocks if p_blocks else None,
                        "table_count": len(p_tables),
                        "page_result": p_res or None,
                        "error": pg.get("error"),
                    },
                )
            )
        return pages_out

    # Legacy fallback when caller passes payloads without ``pages``.
    method = _resolve_page_extraction_method(None, engine)
    pages_out = []
    for cls_pg in cls_pages:
        pnum = cls_pg.get("page_number")
        if not isinstance(pnum, int) or pnum < 1:
            continue
        p_items = items_by_page.get(pnum, [])
        p_res = page_results.get(pnum, {})
        text_parts = []
        confs: list[float] = []
        for it in p_items:
            row_txt = " ".join(
                str(it.get(k))
                for k in ("item", "description", "grade", "unit", "quantity", "rate", "amount")
                if it.get(k) is not None
            )
            if row_txt:
                text_parts.append(row_txt)
            cdict = it.get("confidence") or {}
            avg_c = cdict.get("average_ocr_confidence") if isinstance(cdict, dict) else None
            if isinstance(avg_c, (int, float)) and 0.0 <= float(avg_c) <= 1.0:
                confs.append(float(avg_c))

        avg_conf = round(sum(confs) / len(confs), 6) if confs else None
        pages_out.append(
            DocumentPage(
                document_version_id=document_version_id,
                unit_type=DocumentUnitType.PDF_PAGE,
                unit_index=pnum,
                unit_label=f"Page {pnum}",
                raw_text="\n".join(text_parts) if text_parts else None,
                extraction_method=method,
                extraction_confidence=avg_conf,
                tables_json={"items": p_items} if p_items else None,
                metadata_json={
                    "classification": cls_pg.get("classification"),
                    "char_count": cls_pg.get("char_count"),
                    "image_coverage": cls_pg.get("image_coverage"),
                    "deskew": cls_pg.get("deskew"),
                    "page_result": p_res or None,
                },
            )
        )
    return pages_out


def _parse_decimal_strict(raw: Any) -> Decimal | None:
    """Parse numeric text/Decimal into exact finite Decimal without float conversion."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, int):
        return Decimal(raw)
    cleaned = str(raw).replace(",", "").replace("₹", "").replace("INR", "").strip()
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def _extract_raw_text_from_provenance(prov_entry: Any, fallback: Any) -> str | None:
    if isinstance(prov_entry, dict):
        for key in ("source_text", "original_text", "text"):
            v = prov_entry.get(key)
            if isinstance(v, str) and v.strip():
                return v
    if fallback is None:
        return None
    return str(fallback)


def _compute_reconciliation_status(
    *,
    items: list[dict[str, Any]],
    summary: dict[str, Any],
    validation: dict[str, Any],
) -> BOQReconciliationStatus:
    has_summary_val = any(
        summary.get(k) is not None
        for k in ("items_sum", "subtotal", "gst_rate_pct", "gst_amount", "grand_total")
    )
    if not items and not has_summary_val:
        return BOQReconciliationStatus.NOT_APPLICABLE

    summary_checks = [
        validation.get("subtotal_check"),
        validation.get("gst_check"),
        validation.get("grand_total_check"),
    ]
    qr_checks = [
        c.get("valid")
        for c in (validation.get("quantity_rate_check") or [])
        if isinstance(c, dict)
    ]
    if any(v is False for v in summary_checks) or any(v is False for v in qr_checks):
        return BOQReconciliationStatus.MISMATCHED
    if all(v is True for v in summary_checks):
        return BOQReconciliationStatus.MATCHED
    return BOQReconciliationStatus.INCOMPLETE


def build_boq_records_from_extraction(
    extraction_result: dict[str, Any],
    *,
    project_id: UUID,
    document_id: UUID,
    document_version_id: UUID,
    processing_job_id: UUID,
    extraction_generation: int,
) -> tuple[BOQExtraction, list[BOQLineItem], BOQSummary | None]:
    """Build immutable BOQExtraction, BOQLineItem[], and optional BOQSummary ORM objects."""
    doc_info = extraction_result.get("document") or {}
    items = extraction_result.get("items") or []
    summary = extraction_result.get("summary") or {}
    val = extraction_result.get("validation") or {}
    qr_list = val.get("quantity_rate_check") or []
    sum_prov = val.get("summary_provenance") or {}
    reconciliation = val.get("reconciliation")

    ext_status = doc_info.get("extraction_status") or "FAILED"
    outcome_code = doc_info.get("outcome_code") or ext_status
    extraction_id = uuid4()

    boq_extraction = BOQExtraction(
        id=extraction_id,
        project_id=project_id,
        document_id=document_id,
        document_version_id=document_version_id,
        processing_job_id=processing_job_id,
        extraction_generation=extraction_generation,
        extraction_engine=str(doc_info.get("extraction_engine") or "none"),
        extraction_status=str(ext_status),
        outcome_code=str(outcome_code),
        validation_json={
            "quantity_rate_check": qr_list,
            "subtotal_check": val.get("subtotal_check"),
            "gst_check": val.get("gst_check"),
            "grand_total_check": val.get("grand_total_check"),
            "reconciliation": reconciliation,
            "page_results": val.get("page_results") or [],
            "warnings": val.get("warnings") or [],
        },
        metadata_json={
            "filename": doc_info.get("filename"),
            "page_count": doc_info.get("page_count"),
            "document_type": doc_info.get("document_type"),
            "duration_seconds": doc_info.get("duration_seconds"),
            "classification": extraction_result.get("classification"),
            "error": extraction_result.get("error"),
        },
        review_status=BOQReviewStatus.EXTRACTED,
    )

    line_items: list[BOQLineItem] = []
    for idx, it in enumerate(items):
        prov = it.get("provenance") or {}
        qr = qr_list[idx] if idx < len(qr_list) and isinstance(qr_list[idx], dict) else {}
        page_num = None
        for f in ("item", "amount", "description", "rate", "quantity", "unit", "grade"):
            pf = prov.get(f)
            if isinstance(pf, dict) and isinstance(pf.get("source_page"), int) and pf["source_page"] >= 1:
                page_num = pf["source_page"]
                break

        cdict = it.get("confidence") or {}
        avg_c = cdict.get("average_ocr_confidence") if isinstance(cdict, dict) else None
        conf_val = float(avg_c) if isinstance(avg_c, (int, float)) else None

        line_items.append(
            BOQLineItem(
                id=uuid4(),
                extraction_id=extraction_id,
                project_id=project_id,
                row_index=idx,
                page_number=page_num,
                item_code=str(it["item"]) if it.get("item") is not None else None,
                original_description=str(it["description"]) if it.get("description") is not None else None,
                original_grade=str(it["grade"]) if it.get("grade") is not None else None,
                original_unit=str(it["unit"]) if it.get("unit") is not None else None,
                original_quantity=_extract_raw_text_from_provenance(prov.get("quantity"), it.get("quantity")),
                original_rate=_extract_raw_text_from_provenance(prov.get("rate"), it.get("rate")),
                original_amount=_extract_raw_text_from_provenance(prov.get("amount"), it.get("amount")),
                normalized_quantity=_parse_decimal_strict(it.get("quantity")),
                normalized_rate=_parse_decimal_strict(it.get("rate")),
                normalized_amount=_parse_decimal_strict(it.get("amount")),
                calculated_amount=_parse_decimal_strict(qr.get("calculated_amount")),
                amount_valid=qr.get("valid") if isinstance(qr.get("valid"), bool) else None,
                needs_review=bool(qr.get("needs_review", False)),
                extraction_confidence=conf_val,
                provenance_json=prov or None,
                validation_flags_json=it.get("flags") or None,
                review_status=BOQReviewStatus.EXTRACTED,
            )
        )

    has_summary_content = bool(items) or any(
        summary.get(k) is not None
        for k in ("items_sum", "subtotal", "gst_rate_pct", "gst_amount", "grand_total")
    ) or reconciliation is not None

    boq_summary: BOQSummary | None = None
    if has_summary_content:
        boq_summary = BOQSummary(
            id=uuid4(),
            extraction_id=extraction_id,
            project_id=project_id,
            original_items_sum_text=_extract_raw_text_from_provenance(
                sum_prov.get("items_sum"), summary.get("items_sum")
            ),
            original_subtotal_text=_extract_raw_text_from_provenance(
                sum_prov.get("subtotal"), summary.get("subtotal")
            ),
            original_gst_rate_text=_extract_raw_text_from_provenance(
                sum_prov.get("gst_rate_pct"), summary.get("gst_rate_pct")
            ),
            original_gst_amount_text=_extract_raw_text_from_provenance(
                sum_prov.get("gst_amount"), summary.get("gst_amount")
            ),
            original_grand_total_text=_extract_raw_text_from_provenance(
                sum_prov.get("grand_total"), summary.get("grand_total")
            ),
            normalized_items_sum=_parse_decimal_strict(summary.get("items_sum")),
            normalized_subtotal=_parse_decimal_strict(summary.get("subtotal")),
            normalized_gst_rate_pct=_parse_decimal_strict(summary.get("gst_rate_pct")),
            normalized_gst_amount=_parse_decimal_strict(summary.get("gst_amount")),
            normalized_grand_total=_parse_decimal_strict(summary.get("grand_total")),
            subtotal_valid=val.get("subtotal_check") if isinstance(val.get("subtotal_check"), bool) else None,
            gst_valid=val.get("gst_check") if isinstance(val.get("gst_check"), bool) else None,
            grand_total_valid=(
                val.get("grand_total_check") if isinstance(val.get("grand_total_check"), bool) else None
            ),
            reconciliation_status=_compute_reconciliation_status(
                items=items,
                summary=summary,
                validation=val,
            ),
            provenance_json=sum_prov or None,
            reconciliation_json=reconciliation if isinstance(reconciliation, dict) else None,
            review_status=BOQReviewStatus.EXTRACTED,
        )

    return boq_extraction, line_items, boq_summary


async def persist_and_finalize_document_job(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    claimed_attempts: int,
    extraction_result: dict[str, Any],
) -> PublishOutcome:
    """Atomically publish extraction results with DB-time lease and generation fencing.

    Locks both ``document_processing_jobs`` and ``document_versions`` ``FOR UPDATE``.
    If ownership is lost, lease expired, or ``job.generation <= version.published_generation``,
    rolls back and refuses to write any page or version rows.
    """
    job = (
        await session.execute(
            select(DocumentProcessingJob)
            .where(
                DocumentProcessingJob.id == job_id,
                DocumentProcessingJob.status == DocumentProcessingJobStatus.PROCESSING,
                DocumentProcessingJob.worker_id == worker_id,
                DocumentProcessingJob.attempts == claimed_attempts,
                DocumentProcessingJob.lease_expires_at.is_not(None),
                DocumentProcessingJob.lease_expires_at > func.now(),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if job is None:
        await session.rollback()
        logger.warning(
            "Refusing to publish document job_id=%s attempt=%d worker=%s: lease expired or ownership lost",
            job_id,
            claimed_attempts,
            worker_id,
        )
        return PublishOutcome(published=False, reason="ownership_or_lease_lost")

    version = (
        await session.execute(
            select(DocumentVersion)
            .where(DocumentVersion.id == job.document_version_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if version is None:
        await session.rollback()
        raise RuntimeError(f"DocumentVersion {job.document_version_id} not found.")

    if job.generation <= version.published_generation:
        db_now = await get_database_now(session)
        job.transition_to(
            DocumentProcessingJobStatus.FAILED,
            error_code="STALE_GENERATION",
            at=db_now,
        )
        await session.commit()
        logger.warning(
            "Rejected stale publish for job_id=%s generation=%d <= published_generation=%d",
            job_id,
            job.generation,
            version.published_generation,
        )
        return PublishOutcome(
            published=False,
            reason="stale_generation",
            job_status=DocumentProcessingJobStatus.FAILED,
            version_status=version.processing_status,
        )

    db_now = await get_database_now(session)
    doc_info = extraction_result.get("document") or {}
    ext_status = doc_info.get("extraction_status") or "FAILED"
    outcome_code = doc_info.get("outcome_code") or ext_status
    err_obj = extraction_result.get("error") or {}
    val = extraction_result.get("validation") or {}

    if ext_status == "SUCCESS":
        ver_status = DocumentVersionStatus.READY
        job_target = DocumentProcessingJobStatus.SUCCEEDED
        err_code = None
    elif ext_status == "PARTIAL_SUCCESS":
        ver_status = DocumentVersionStatus.PARTIAL
        job_target = DocumentProcessingJobStatus.SUCCEEDED
        err_code = None
    elif ext_status == "EMPTY_EXTRACTION":
        # Extraction pipeline ran cleanly; never treat empty extraction as an infra failure.
        job_target = DocumentProcessingJobStatus.SUCCEEDED
        err_code = None
        if outcome_code == "BOQ_NOT_DETECTED":
            ver_status = DocumentVersionStatus.PARTIAL
        elif outcome_code in ("OCR_NO_READABLE_TEXT", "NO_EXTRACTABLE_TEXT"):
            ver_status = DocumentVersionStatus.FAILED
        else:
            ver_status = DocumentVersionStatus.FAILED
    elif ext_status in ("UNSUPPORTED_MIXED_DOCUMENT", "EMPTY_DOCUMENT"):
        ver_status = DocumentVersionStatus.FAILED
        job_target = DocumentProcessingJobStatus.FAILED
        err_code = outcome_code
    else:
        ver_status = DocumentVersionStatus.FAILED
        job_target = DocumentProcessingJobStatus.FAILED
        err_code = err_obj.get("code") or outcome_code

    # Upsert pages by (document_version_id, unit_type, unit_index) inside the same fenced tx.
    # Preserves existing DocumentPage.id values so immutable page_classifications FK
    # (ondelete=RESTRICT) never blocks safe same-version reprocessing.
    pages: list[DocumentPage] = []
    boq_extraction_id: UUID | None = None
    boq_item_count = 0
    if job_target is DocumentProcessingJobStatus.SUCCEEDED:
        existing_pages = (
            await session.execute(
                select(DocumentPage).where(DocumentPage.document_version_id == version.id)
            )
        ).scalars().all()
        existing_by_key = {(p.unit_type, p.unit_index): p for p in existing_pages}

        incoming_pages = build_document_pages_from_extraction(
            extraction_result,
            document_version_id=version.id,
        )
        seen_keys: set[tuple[DocumentUnitType, int]] = set()
        to_insert: list[DocumentPage] = []
        for incoming in incoming_pages:
            key = (incoming.unit_type, incoming.unit_index)
            seen_keys.add(key)
            existing = existing_by_key.get(key)
            if existing is not None:
                existing.unit_label = incoming.unit_label
                existing.raw_text = incoming.raw_text
                existing.extraction_method = incoming.extraction_method
                existing.extraction_confidence = incoming.extraction_confidence
                existing.tables_json = incoming.tables_json
                existing.metadata_json = incoming.metadata_json
                pages.append(existing)
            else:
                to_insert.append(incoming)
                pages.append(incoming)

        stale_ids = [
            p.id
            for key, p in existing_by_key.items()
            if key not in seen_keys
        ]
        if stale_ids:
            referenced_ids = set(
                (
                    await session.execute(
                        select(PageClassification.document_page_id).where(
                            PageClassification.document_page_id.in_(stale_ids)
                        )
                    )
                ).scalars().all()
            )
            deletable_ids = [pid for pid in stale_ids if pid not in referenced_ids]
            if deletable_ids:
                await session.execute(
                    delete(DocumentPage).where(DocumentPage.id.in_(deletable_ids))
                )

        if to_insert:
            session.add_all(to_insert)
        await session.flush()

        boq_extraction, boq_line_items, boq_summary = build_boq_records_from_extraction(
            extraction_result,
            project_id=job.project_id,
            document_id=version.document_id,
            document_version_id=version.id,
            processing_job_id=job.id,
            extraction_generation=job.generation,
        )
        session.add(boq_extraction)
        await session.flush()
        if boq_line_items:
            session.add_all(boq_line_items)
            await session.flush()
        if boq_summary is not None:
            session.add(boq_summary)
            await session.flush()
        boq_extraction_id = boq_extraction.id
        boq_item_count = len(boq_line_items)

    version.processing_status = ver_status
    version.published_generation = job.generation
    version.latest_job_id = job.id
    version.unit_count = len(pages) if job_target is DocumentProcessingJobStatus.SUCCEEDED else version.unit_count
    version.processed_at = db_now
    version.metadata_json = {
        "extraction_engine": doc_info.get("extraction_engine"),
        "extraction_status": ext_status,
        "outcome_code": outcome_code,
        "duration_seconds": doc_info.get("duration_seconds"),
        "summary": extraction_result.get("summary"),
        "reconciliation": val.get("reconciliation"),
        "classification": extraction_result.get("classification"),
        "warnings": val.get("warnings") or [],
        "error": err_obj or None,
        "boq_extraction_id": str(boq_extraction_id) if boq_extraction_id else None,
    }

    job.transition_to(job_target, error_code=err_code, at=db_now)
    await session.commit()
    return PublishOutcome(
        published=True,
        reason="published",
        job_status=job_target,
        version_status=ver_status,
        page_count=len(pages),
        boq_extraction_id=boq_extraction_id,
        boq_item_count=boq_item_count,
    )

