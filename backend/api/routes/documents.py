"""Authenticated Phase 5A Document Intelligence REST endpoints.

Endpoints (all prefixed with ``/api/v1``):
- ``POST   /api/v1/projects/{project_id}/documents``
- ``GET    /api/v1/projects/{project_id}/documents``
- ``GET    /api/v1/documents/{document_id}``
- ``GET    /api/v1/documents/{document_id}/versions``
- ``GET    /api/v1/documents/{document_id}/jobs/{job_id}``
- ``GET    /api/v1/documents/{document_id}/boq``

Never runs OCR/Docling inside an HTTP request and never exposes filesystem paths,
credentials, raw exception messages, or mutable ORM objects.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
import os
from pathlib import Path
import re
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from backend.api.dependencies import get_current_user
from backend.database.connection import get_db
from backend.models.boq import (
    BOQExtraction,
    BOQLineItem,
    BOQReviewStatus,
    BOQSummary,
)
from backend.models.document import (
    Document,
    DocumentCategory,
    DocumentPage,
    DocumentProcessingJob,
    DocumentProcessingJobStatus,
    DocumentVersion,
    DocumentVersionStatus,
)
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.user import User
from backend.schemas.document import (
    BOQApprovedLineValues,
    BOQCorrectedLineValues,
    BOQExtractionMetadataResponse,
    BOQLineItemResponse,
    BOQOriginalLineValues,
    BOQSummaryResponse,
    DocumentBOQResponse,
    DocumentDetailResponse,
    DocumentJobStatusResponse,
    DocumentListItemResponse,
    DocumentPageContentResponse,
    DocumentUploadResponse,
    DocumentVersionSummaryResponse,
    PageProcessingSummaryResponse,
    PaginatedDocumentPagesResponse,
    PaginatedDocumentsResponse,
)
from backend.services.project_service import (
    PROJECT_READ_ROLES,
    PROJECT_WRITE_ROLES,
    UPLOAD_DIR,
    require_project_role,
)

logger = logging.getLogger(__name__)


def _read_positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    val = int(raw.strip())
    if val < 1:
        raise RuntimeError(f"{name} must be >= 1, got {val}.")
    return val


MAX_DOCUMENT_UPLOAD_BYTES = _read_positive_int_env("MAX_DOCUMENT_UPLOAD_BYTES", 50 * 1024 * 1024)
_CHUNK_BYTES = 1024 * 1024  # 1 MB
_ALLOWED_PDF_CONTENT_TYPES = frozenset({"application/pdf"})
_PDF_SIGNATURE_RE = re.compile(rb"^%PDF-\d\.\d")
_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Z0-9_]{1,100}$")
_IDEMPOTENCY_CONSTRAINT_NAME = "uq_document_processing_jobs_project_idempotency"

router = APIRouter(prefix="/api/v1", tags=["Documents"])


def _sanitize_error_code(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().upper()
    return cleaned if _SAFE_ERROR_CODE_RE.fullmatch(cleaned) else "PROCESSING_ERROR"


def _validate_and_normalize_filename(raw_name: str | None) -> str:
    """Reject traversal/separator/null-byte filenames and require strictly ``.pdf`` extension."""
    if not raw_name or "\x00" in raw_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filename.")
    stripped = raw_name.strip()
    if not stripped:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filename.")
    if "/" in stripped or "\\" in stripped or ".." in stripped.split("/") or ".." in stripped:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filename.")
    if not stripped.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only PDF files (.pdf) are supported.",
        )
    return stripped[:255]


def _validate_content_type(raw_ct: str | None) -> None:
    media_type = (raw_ct or "").split(";", 1)[0].strip().lower()
    if media_type not in _ALLOWED_PDF_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Only application/pdf uploads are supported.",
        )


def _resolve_idempotency_key(
    header_value: str | None,
    form_value: str | None,
) -> str | None:
    clean_header = header_value.strip() if header_value is not None else None
    clean_form = form_value.strip() if form_value is not None else None
    if header_value is not None and not clean_header:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Idempotency-Key cannot be blank.")
    if form_value is not None and not clean_form:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="idempotency_key cannot be blank.")
    if clean_header and clean_form and clean_header != clean_form:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Conflicting Idempotency-Key header and idempotency_key form field.",
        )
    key = clean_header or clean_form
    if key is not None and len(key) > 128:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Idempotency key must not exceed 128 characters.",
        )
    return key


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
        return cname == _IDEMPOTENCY_CONSTRAINT_NAME
    return _IDEMPOTENCY_CONSTRAINT_NAME in str(orig)


async def _stage_and_validate_pdf_upload(
    upload: UploadFile,
    *,
    upload_root: Path,
    max_bytes: int,
) -> tuple[Path, int, str]:
    """Stream upload to temporary staging dir, validate size/signature, and compute SHA-256."""
    staging_dir = (upload_root / ".staging").resolve()
    root_resolved = upload_root.resolve()
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged_path = (staging_dir / f"{uuid4()}.part").resolve()
    if staged_path.parent != staging_dir or staging_dir.parent != root_resolved:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid upload staging path.")

    digest = hashlib.sha256()
    total_bytes = 0
    header_buf = bytearray()

    try:
        with staged_path.open("xb") as fh:
            while True:
                chunk = await upload.read(_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        detail=f"PDF file exceeds the maximum allowed upload size ({max_bytes // (1024 * 1024)} MB).",
                    )
                if len(header_buf) < 64:
                    header_buf.extend(chunk[: 64 - len(header_buf)])
                digest.update(chunk)
                fh.write(chunk)
            fh.flush()
            os.fsync(fh.fileno())

        if total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded PDF file is empty.",
            )
        if not _PDF_SIGNATURE_RE.match(bytes(header_buf).lstrip()):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid PDF file signature.",
            )
    except Exception:
        staged_path.unlink(missing_ok=True)
        raise
    finally:
        await upload.close()

    return staged_path, total_bytes, digest.hexdigest().lower()


def _promote_staged_file(staged_path: Path, *, upload_root: Path) -> tuple[Path, str]:
    root_resolved = upload_root.resolve()
    root_resolved.mkdir(parents=True, exist_ok=True)
    stored_filename = f"{uuid4()}.pdf"
    final_path = (root_resolved / stored_filename).resolve()
    if final_path.parent != root_resolved or final_path.exists():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not allocate upload storage path.",
        )
    os.replace(staged_path, final_path)
    return final_path, stored_filename


async def _find_job_bundle_by_idempotency_key(
    db: AsyncSession,
    *,
    project_id: UUID,
    idempotency_key: str,
) -> tuple[DocumentProcessingJob, DocumentVersion, Document] | None:
    row = (
        await db.execute(
            select(DocumentProcessingJob, DocumentVersion, Document)
            .join(DocumentVersion, DocumentVersion.id == DocumentProcessingJob.document_version_id)
            .join(Document, Document.id == DocumentVersion.document_id)
            .where(
                DocumentProcessingJob.project_id == project_id,
                DocumentProcessingJob.idempotency_key == idempotency_key,
            )
        )
    ).first()
    if row is None:
        return None
    return row[0], row[1], row[2]


def _serialize_version_summary(version: DocumentVersion) -> DocumentVersionSummaryResponse:
    meta = version.metadata_json if isinstance(version.metadata_json, dict) else {}
    return DocumentVersionSummaryResponse(
        id=version.id,
        document_id=version.document_id,
        version_number=version.version_number,
        is_active=version.is_active,
        sha256=version.sha256,
        unit_count=version.unit_count,
        processing_status=version.processing_status,
        extraction_engine=meta.get("extraction_engine") if isinstance(meta.get("extraction_engine"), str) else None,
        extraction_status=meta.get("extraction_status") if isinstance(meta.get("extraction_status"), str) else None,
        outcome_code=meta.get("outcome_code") if isinstance(meta.get("outcome_code"), str) else None,
        published_generation=version.published_generation,
        latest_job_id=version.latest_job_id,
        created_at=version.created_at,
        processed_at=version.processed_at,
    )


def _sanitize_page_summary(raw_pages: Any) -> list[PageProcessingSummaryResponse]:
    if not isinstance(raw_pages, list):
        return []
    out: list[PageProcessingSummaryResponse] = []
    for entry in raw_pages:
        if not isinstance(entry, dict):
            continue
        pnum = entry.get("page_number")
        if not isinstance(pnum, int) or pnum < 1:
            continue
        err = entry.get("error")
        err_code = _sanitize_error_code(err.get("code")) if isinstance(err, dict) else None
        out.append(
            PageProcessingSummaryResponse(
                page_number=pnum,
                status=str(entry.get("status") or "unknown"),
                error_code=err_code,
                duration_seconds=entry.get("duration_seconds") if isinstance(entry.get("duration_seconds"), (int, float)) else None,
                raw_region_count=entry.get("raw_region_count") if isinstance(entry.get("raw_region_count"), int) else None,
                text_element_count=entry.get("text_element_count") if isinstance(entry.get("text_element_count"), int) else None,
                text_char_count=entry.get("text_char_count") if isinstance(entry.get("text_char_count"), int) else None,
                table_count=entry.get("table_count") if isinstance(entry.get("table_count"), int) else None,
                table_cell_count=entry.get("table_cell_count") if isinstance(entry.get("table_cell_count"), int) else None,
                has_readable_content=entry.get("has_readable_content") if isinstance(entry.get("has_readable_content"), bool) else None,
            )
        )
    return out


async def _get_document_and_authorize(
    db: AsyncSession,
    document_id: UUID,
    user_id: UUID,
    allowed_roles,
) -> Document:
    doc = await db.get(Document, document_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
    await require_project_role(db, doc.project_id, user_id, allowed_roles)
    return doc


async def _get_current_version(db: AsyncSession, document_id: UUID) -> DocumentVersion | None:
    active = (
        await db.execute(
            select(DocumentVersion).where(
                DocumentVersion.document_id == document_id,
                DocumentVersion.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if active is not None:
        return active
    return (
        await db.execute(
            select(DocumentVersion)
            .where(DocumentVersion.document_id == document_id)
            .order_by(DocumentVersion.version_number.desc(), DocumentVersion.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _verify_upload_committed(db: AsyncSession, job_id: UUID | None) -> bool | None:
    """Check in a fresh session bound to the same engine whether commit actually succeeded."""
    if job_id is None:
        return None
    bind = db.get_bind()
    if bind is None:
        return None
    try:
        if isinstance(bind, AsyncEngine):
            async_engine = bind
        elif isinstance(bind, Engine):
            async_engine = AsyncEngine(bind)
        else:
            row = (
                await db.execute(
                    select(DocumentProcessingJob.id).where(DocumentProcessingJob.id == job_id)
                )
            ).scalar_one_or_none()
            return row is not None

        async with AsyncSession(bind=async_engine) as check_session:
            row = (
                await check_session.execute(
                    select(DocumentProcessingJob.id).where(DocumentProcessingJob.id == job_id)
                )
            ).scalar_one_or_none()
            return row is not None
    except Exception:
        logger.exception("Unable to verify document upload commit outcome for job_id=%s", job_id)
        return None


def _build_replay_or_conflict(
    bundle: tuple[DocumentProcessingJob, DocumentVersion, Document],
    *,
    uploaded_sha256: str,
    file_size: int,
) -> DocumentUploadResponse:
    job, version, doc = bundle
    if version.sha256 != uploaded_sha256:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency key already used with different document content.",
        )
    return DocumentUploadResponse(
        document_id=doc.id,
        version_id=version.id,
        job_id=job.id,
        project_id=doc.project_id,
        version_number=version.version_number,
        sha256=version.sha256,
        processing_status=version.processing_status,
        job_status=job.status,
        duplicate_content_warning=False,
        existing_version_id=None,
        idempotent_replay=True,
        created_at=job.created_at or version.created_at or datetime.now(timezone.utc),
    )


# --------------------------------------------------
# 1. DOCUMENT UPLOAD API
# --------------------------------------------------

@router.post(
    "/projects/{project_id}/documents",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_document(
    project_id: UUID,
    file: UploadFile = File(...),
    title: Annotated[str | None, Form()] = None,
    category: Annotated[DocumentCategory, Form()] = DocumentCategory.OTHER,
    description: Annotated[str | None, Form()] = None,
    idempotency_key: Annotated[str | None, Form()] = None,
    idempotency_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await require_project_role(
        db,
        project_id,
        current_user.id,
        PROJECT_WRITE_ROLES,
        forbidden_detail="Viewers cannot upload documents.",
    )

    resolved_key = _resolve_idempotency_key(idempotency_header, idempotency_key)
    safe_original_name = _validate_and_normalize_filename(file.filename)
    _validate_content_type(file.content_type)

    staged_path, file_size, sha256 = await _stage_and_validate_pdf_upload(
        file,
        upload_root=UPLOAD_DIR,
        max_bytes=MAX_DOCUMENT_UPLOAD_BYTES,
    )

    final_path: Path | None = None
    commit_attempted = False
    created_job_id: UUID | None = None

    try:
        # Check idempotency key before promoting staged file to permanent storage.
        if resolved_key is not None:
            existing_bundle = await _find_job_bundle_by_idempotency_key(
                db,
                project_id=project_id,
                idempotency_key=resolved_key,
            )
            if existing_bundle is not None:
                staged_path.unlink(missing_ok=True)
                return _build_replay_or_conflict(
                    existing_bundle,
                    uploaded_sha256=sha256,
                    file_size=file_size,
                )

        # Check identical SHA-256 warning inside the same project (duplicates allowed per Stage 2A).
        existing_dup_version_id = (
            await db.execute(
                select(DocumentVersion.id)
                .where(
                    DocumentVersion.project_id == project_id,
                    DocumentVersion.sha256 == sha256,
                )
                .order_by(DocumentVersion.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        final_path, stored_filename = _promote_staged_file(staged_path, upload_root=UPLOAD_DIR)

        doc_title = (title or Path(safe_original_name).stem).strip()[:255] or "Untitled Document"
        doc_desc = description.strip() or None if description is not None else None

        project_file = ProjectFile(
            project_id=project_id,
            uploaded_by=current_user.id,
            original_filename=safe_original_name,
            stored_filename=stored_filename,
            file_type=ProjectFileType.DOCUMENT,
            file_format="pdf",
            mime_type="application/pdf",
            storage_path=str(final_path),
            file_size=file_size,
        )
        db.add(project_file)
        await db.flush()

        document = Document(
            project_id=project_id,
            title=doc_title,
            category=category,
            description=doc_desc,
            created_by=current_user.id,
        )
        db.add(document)
        await db.flush()

        version = DocumentVersion(
            project_id=project_id,
            document_id=document.id,
            project_file_id=project_file.id,
            version_number=1,
            sha256=sha256,
            is_active=True,
            unit_count=0,
            processing_status=DocumentVersionStatus.PENDING,
            published_generation=0,
        )
        db.add(version)
        await db.flush()

        job = DocumentProcessingJob(
            project_id=project_id,
            document_version_id=version.id,
            generation=1,
            status=DocumentProcessingJobStatus.QUEUED,
            attempts=0,
            max_attempts=3,
            idempotency_key=resolved_key,
        )
        db.add(job)
        await db.flush()
        created_job_id = job.id

        commit_attempted = True
        await db.commit()
        await db.refresh(job)

        return DocumentUploadResponse(
            document_id=document.id,
            version_id=version.id,
            job_id=job.id,
            project_id=project_id,
            version_number=version.version_number,
            sha256=sha256,
            processing_status=version.processing_status,
            job_status=job.status,
            duplicate_content_warning=existing_dup_version_id is not None,
            existing_version_id=existing_dup_version_id,
            idempotent_replay=False,
            created_at=job.created_at or datetime.now(timezone.utc),
        )

    except HTTPException:
        staged_path.unlink(missing_ok=True)
        if final_path is not None and not commit_attempted:
            final_path.unlink(missing_ok=True)
        raise

    except IntegrityError as error:
        await db.rollback()
        staged_path.unlink(missing_ok=True)
        if final_path is not None:
            final_path.unlink(missing_ok=True)
        if resolved_key is not None and _is_idempotency_unique_violation(error):
            winner = await _find_job_bundle_by_idempotency_key(
                db,
                project_id=project_id,
                idempotency_key=resolved_key,
            )
            if winner is not None:
                return _build_replay_or_conflict(
                    winner,
                    uploaded_sha256=sha256,
                    file_size=file_size,
                )
        logger.exception("Document upload integrity error for project_id=%s", project_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Document upload failed. Please try again.",
        ) from error

    except Exception as error:
        try:
            await db.rollback()
        except Exception:
            logger.exception("Rollback failed after document upload error for project_id=%s", project_id)

        staged_path.unlink(missing_ok=True)
        should_remove_final = final_path is not None
        if should_remove_final and commit_attempted and not isinstance(error, DataError):
            commit_state = await _verify_upload_committed(db, created_job_id)
            if commit_state is not False:
                # Commit succeeded or is ambiguous: keep final file to avoid dangling DB reference.
                should_remove_final = False
        if should_remove_final and final_path is not None:
            final_path.unlink(missing_ok=True)

        logger.exception("Document upload failed for project_id=%s", project_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Document upload failed. Please try again.",
        ) from error


# --------------------------------------------------
# 2. DOCUMENT LIST API
# --------------------------------------------------

@router.get(
    "/projects/{project_id}/documents",
    response_model=PaginatedDocumentsResponse,
)
async def list_documents(
    project_id: UUID,
    category: DocumentCategory | None = Query(None),
    processing_status: DocumentVersionStatus | None = Query(None, alias="status"),
    is_archived: bool | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await require_project_role(db, project_id, current_user.id, PROJECT_READ_ROLES)

    base = (
        select(Document, DocumentVersion)
        .outerjoin(
            DocumentVersion,
            (DocumentVersion.document_id == Document.id) & (DocumentVersion.is_active.is_(True)),
        )
        .where(Document.project_id == project_id)
    )
    if category is not None:
        base = base.where(Document.category == category)
    if is_archived is not None:
        base = base.where(Document.is_archived.is_(is_archived))
    if processing_status is not None:
        base = base.where(DocumentVersion.processing_status == processing_status)

    total = (
        await db.execute(select(func.count()).select_from(base.subquery()))
    ).scalar_one()

    rows = (
        await db.execute(
            base.order_by(Document.created_at.desc(), Document.id.asc())
            .limit(limit)
            .offset(offset)
        )
    ).all()

    items: list[DocumentListItemResponse] = []
    for doc, ver in rows:
        meta = ver.metadata_json if (ver is not None and isinstance(ver.metadata_json, dict)) else {}
        items.append(
            DocumentListItemResponse(
                id=doc.id,
                project_id=doc.project_id,
                title=doc.title,
                category=doc.category,
                description=doc.description,
                is_archived=doc.is_archived,
                archived_at=doc.archived_at,
                created_at=doc.created_at,
                updated_at=doc.updated_at,
                current_version_id=ver.id if ver is not None else None,
                current_version_number=ver.version_number if ver is not None else None,
                processing_status=ver.processing_status if ver is not None else None,
                outcome_code=meta.get("outcome_code") if isinstance(meta.get("outcome_code"), str) else None,
                published_generation=ver.published_generation if ver is not None else None,
            )
        )

    return PaginatedDocumentsResponse(items=items, total=int(total), limit=limit, offset=offset)


# --------------------------------------------------
# 3. DOCUMENT DETAILS API
# --------------------------------------------------

@router.get("/documents/{document_id}", response_model=DocumentDetailResponse)
async def get_document_details(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_READ_ROLES)
    current_ver = await _get_current_version(db, doc.id)
    return DocumentDetailResponse(
        id=doc.id,
        project_id=doc.project_id,
        title=doc.title,
        category=doc.category,
        description=doc.description,
        is_archived=doc.is_archived,
        archived_at=doc.archived_at,
        created_at=doc.created_at,
        updated_at=doc.updated_at,
        current_version=_serialize_version_summary(current_ver) if current_ver is not None else None,
    )


# --------------------------------------------------
# 4. VERSION HISTORY API
# --------------------------------------------------

@router.get(
    "/documents/{document_id}/versions",
    response_model=list[DocumentVersionSummaryResponse],
)
async def list_document_versions(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_READ_ROLES)
    versions = (
        await db.execute(
            select(DocumentVersion)
            .where(
                DocumentVersion.document_id == doc.id,
                DocumentVersion.project_id == doc.project_id,
            )
            .order_by(DocumentVersion.version_number.desc(), DocumentVersion.id.asc())
        )
    ).scalars().all()
    return [_serialize_version_summary(v) for v in versions]


# --------------------------------------------------
# 5. PROCESSING STATUS API
# --------------------------------------------------

@router.get(
    "/documents/{document_id}/jobs/{job_id}",
    response_model=DocumentJobStatusResponse,
)
async def get_document_job_status(
    document_id: UUID,
    job_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_READ_ROLES)
    row = (
        await db.execute(
            select(DocumentProcessingJob, DocumentVersion)
            .join(DocumentVersion, DocumentVersion.id == DocumentProcessingJob.document_version_id)
            .where(
                DocumentProcessingJob.id == job_id,
                DocumentProcessingJob.project_id == doc.project_id,
                DocumentVersion.document_id == doc.id,
            )
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Processing job not found.")

    job, version = row
    boq_ext = (
        await db.execute(
            select(BOQExtraction.validation_json).where(
                BOQExtraction.processing_job_id == job.id,
                BOQExtraction.project_id == doc.project_id,
            )
        )
    ).scalar_one_or_none()
    page_summary: list[PageProcessingSummaryResponse] = []
    if isinstance(boq_ext, dict):
        page_summary = _sanitize_page_summary(boq_ext.get("page_results"))

    return DocumentJobStatusResponse(
        id=job.id,
        document_id=doc.id,
        document_version_id=job.document_version_id,
        generation=job.generation,
        status=job.status,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        error_code=_sanitize_error_code(job.error_code),
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        updated_at=job.updated_at,
        page_summary=page_summary,
    )


# --------------------------------------------------
# 6. BOQ RETRIEVAL API
# --------------------------------------------------

@router.get("/documents/{document_id}/boq", response_model=DocumentBOQResponse)
async def get_document_boq(
    document_id: UUID,
    version_id: UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_READ_ROLES)

    if version_id is not None:
        version = (
            await db.execute(
                select(DocumentVersion).where(
                    DocumentVersion.id == version_id,
                    DocumentVersion.document_id == doc.id,
                    DocumentVersion.project_id == doc.project_id,
                )
            )
        ).scalar_one_or_none()
        if version is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document version not found.")
    else:
        version = await _get_current_version(db, doc.id)
        if version is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document version not found.")

    extraction = (
        await db.execute(
            select(BOQExtraction)
            .where(
                BOQExtraction.project_id == doc.project_id,
                BOQExtraction.document_id == doc.id,
                BOQExtraction.document_version_id == version.id,
            )
            .order_by(BOQExtraction.extraction_generation.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if extraction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="BOQ extraction not found for this document.",
        )

    line_items = (
        await db.execute(
            select(BOQLineItem)
            .where(
                BOQLineItem.extraction_id == extraction.id,
                BOQLineItem.project_id == doc.project_id,
            )
            .order_by(BOQLineItem.row_index.asc())
        )
    ).scalars().all()

    summary = (
        await db.execute(
            select(BOQSummary).where(
                BOQSummary.extraction_id == extraction.id,
                BOQSummary.project_id == doc.project_id,
            )
        )
    ).scalar_one_or_none()

    raw_val = extraction.validation_json if isinstance(extraction.validation_json, dict) else {}
    safe_validation = {
        "quantity_rate_check": raw_val.get("quantity_rate_check") or [],
        "subtotal_check": raw_val.get("subtotal_check"),
        "gst_check": raw_val.get("gst_check"),
        "grand_total_check": raw_val.get("grand_total_check"),
        "reconciliation": raw_val.get("reconciliation"),
        "warnings": raw_val.get("warnings") or [],
        "page_summary": [p.model_dump() for p in _sanitize_page_summary(raw_val.get("page_results"))],
    }

    return DocumentBOQResponse(
        extraction=BOQExtractionMetadataResponse(
            id=extraction.id,
            project_id=extraction.project_id,
            document_id=extraction.document_id,
            document_version_id=extraction.document_version_id,
            processing_job_id=extraction.processing_job_id,
            extraction_generation=extraction.extraction_generation,
            extraction_engine=extraction.extraction_engine,
            extraction_status=extraction.extraction_status,
            outcome_code=extraction.outcome_code,
            review_status=extraction.review_status,
            is_eligible_for_downstream=extraction.is_eligible_for_downstream,
            reviewed_at=extraction.reviewed_at,
            approved_at=extraction.approved_at,
            review_comment=extraction.review_comment,
            created_at=extraction.created_at,
        ),
        items=[
            BOQLineItemResponse(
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
            for it in line_items
        ],
        validation=safe_validation,
        summary=(
            BOQSummaryResponse(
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
            if summary is not None
            else None
        ),
    )


def _sanitize_download_filename(raw_name: str | None) -> str:
    """Build a header-safe PDF filename free of separators, quotes, or control chars."""
    candidate = Path(raw_name or "document.pdf").name
    cleaned = re.sub(r'[\x00-\x1f\x7f"\\/;:]', "_", candidate).strip()
    if not cleaned:
        cleaned = "document.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned = f"{cleaned}.pdf"
    return cleaned[:200]


async def _resolve_authorized_version(
    db: AsyncSession,
    *,
    doc: Document,
    version_id: UUID | None,
) -> DocumentVersion:
    if version_id is not None:
        version = (
            await db.execute(
                select(DocumentVersion).where(
                    DocumentVersion.id == version_id,
                    DocumentVersion.document_id == doc.id,
                    DocumentVersion.project_id == doc.project_id,
                )
            )
        ).scalar_one_or_none()
        if version is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Document version not found.",
            )
        return version
    version = await _get_current_version(db, doc.id)
    if version is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document version not found.",
        )
    return version


# --------------------------------------------------
# 7. ORIGINAL PDF FILE API (PHASE 8A)
# --------------------------------------------------

@router.get("/documents/{document_id}/file")
async def get_document_file(
    document_id: UUID,
    version_id: UUID | None = Query(None),
    download: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_READ_ROLES)
    version = await _resolve_authorized_version(db, doc=doc, version_id=version_id)

    project_file = (
        await db.execute(
            select(ProjectFile).where(
                ProjectFile.id == version.project_file_id,
                ProjectFile.project_id == doc.project_id,
            )
        )
    ).scalar_one_or_none()
    if project_file is None or not project_file.storage_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document file not found.",
        )

    upload_root = UPLOAD_DIR.resolve()
    try:
        resolved_path = Path(project_file.storage_path).resolve()
        is_inside_root = resolved_path.is_relative_to(upload_root)
    except Exception:
        is_inside_root = False

    if not is_inside_root or not resolved_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document file not found.",
        )

    safe_name = _sanitize_download_filename(project_file.original_filename)
    disposition = "attachment" if download else "inline"
    return FileResponse(
        path=str(resolved_path),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{disposition}; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


# --------------------------------------------------
# 8. GENERIC PAGE CONTENT API (PHASE 8B)
# --------------------------------------------------

@router.get(
    "/documents/{document_id}/pages",
    response_model=PaginatedDocumentPagesResponse,
)
async def list_document_pages(
    document_id: UUID,
    version_id: UUID | None = Query(None),
    page_number: int | None = Query(None, ge=1),
    limit: int = Query(10, ge=1, le=100),
    offset: int = Query(0, ge=0),
    include_blocks: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = await _get_document_and_authorize(db, document_id, current_user.id, PROJECT_READ_ROLES)
    version = await _resolve_authorized_version(db, doc=doc, version_id=version_id)

    base = select(DocumentPage).where(DocumentPage.document_version_id == version.id)
    if page_number is not None:
        base = base.where(DocumentPage.unit_index == page_number)

    total = (
        await db.execute(select(func.count()).select_from(base.subquery()))
    ).scalar_one()

    rows = (
        await db.execute(
            base.order_by(DocumentPage.unit_index.asc(), DocumentPage.id.asc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    items: list[DocumentPageContentResponse] = []
    for pg in rows:
        meta = pg.metadata_json if isinstance(pg.metadata_json, dict) else {}
        blocks_payload: list[dict[str, Any]] | None = None
        if include_blocks:
            raw_blocks = meta.get("text_blocks")
            if isinstance(raw_blocks, list):
                blocks_payload = [b for b in raw_blocks if isinstance(b, dict)]
            else:
                blocks_payload = []

        items.append(
            DocumentPageContentResponse(
                id=pg.id,
                document_id=doc.id,
                version_id=version.id,
                page_number=pg.unit_index,
                unit_type=pg.unit_type,
                unit_index=pg.unit_index,
                unit_label=pg.unit_label,
                raw_text=pg.raw_text,
                extraction_method=pg.extraction_method,
                extraction_confidence=pg.extraction_confidence,
                tables_json=pg.tables_json,
                page_width_pt=(
                    float(meta["page_width_pt"])
                    if isinstance(meta.get("page_width_pt"), (int, float))
                    else None
                ),
                page_height_pt=(
                    float(meta["page_height_pt"])
                    if isinstance(meta.get("page_height_pt"), (int, float))
                    else None
                ),
                orientation=(
                    str(meta["orientation"])
                    if isinstance(meta.get("orientation"), str)
                    else None
                ),
                vector_path_count=(
                    int(meta["vector_path_count"])
                    if isinstance(meta.get("vector_path_count"), int)
                    and not isinstance(meta.get("vector_path_count"), bool)
                    else None
                ),
                image_coverage=(
                    float(meta["image_coverage"])
                    if isinstance(meta.get("image_coverage"), (int, float))
                    and not isinstance(meta.get("image_coverage"), bool)
                    else None
                ),
                text_blocks=blocks_payload,
            )
        )

    ver_meta = version.metadata_json if isinstance(version.metadata_json, dict) else {}
    outcome_code = (
        ver_meta.get("outcome_code")
        if isinstance(ver_meta.get("outcome_code"), str)
        else None
    )

    return PaginatedDocumentPagesResponse(
        document_id=doc.id,
        version_id=version.id,
        unit_count=version.unit_count,
        processing_status=version.processing_status,
        outcome_code=outcome_code,
        items=items,
        total=int(total),
        limit=limit,
        offset=offset,
        include_blocks=include_blocks,
    )
