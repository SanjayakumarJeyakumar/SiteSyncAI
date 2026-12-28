from __future__ import annotations

import hashlib
import os
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.dependencies import get_current_user
from backend.database.connection import get_db
from backend.models.bim import (
    BIMElement,
    BIMModel,
    BIMModelVersion,
    BIMProcessingJob,
    BIMProcessingJobStatus,
    BIMStorey,
)
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.user import User
from backend.schemas.bim import (
    BIMElementDetailResponse,
    BIMElementSummaryResponse,
    BIMModelResponse,
    BIMModelVersionResponse,
    BIMProcessingJobResponse,
    BIMStoreyResponse,
    BIMUploadResponse,
    PaginatedBIMElementsResponse,
)
from backend.services.project_service import (
    PROJECT_ADMIN_ROLES,
    PROJECT_READ_ROLES,
    PROJECT_WRITE_ROLES,
    UPLOAD_DIR,
    require_project_role,
)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
BIM_PROCESSED_DIR = PROJECT_ROOT / "storage" / "bim" / "processed"
MAX_IFC_UPLOAD_BYTES = int(os.getenv("MAX_IFC_UPLOAD_BYTES", str(200 * 1024 * 1024)))
_CHUNK_BYTES = 1024 * 1024  # 1 MB
_STEP_HEADER_PREFIX = b"ISO-10303-21;"

router = APIRouter(prefix="/api/v1", tags=["BIM"])


def _serialize_version(version: BIMModelVersion) -> BIMModelVersionResponse:
    return BIMModelVersionResponse(
        id=version.id,
        bim_model_id=version.bim_model_id,
        version_number=version.version_number,
        ifc_schema=version.ifc_schema,
        sha256=version.sha256,
        is_active=version.is_active,
        element_count=version.element_count,
        storey_count=version.storey_count,
        geometry_status=version.geometry_status,
        has_geometry=version.geometry_status in {"ready", "partial"},
        metadata_json=version.metadata_json,
        created_at=version.created_at,
        processed_at=version.processed_at,
    )


async def _stream_and_validate_ifc_upload(upload: UploadFile) -> tuple[Path, str, int, str]:
    """Stream an uploaded `.ifc` file to `UPLOAD_DIR`, validate STEP header, and hash SHA-256."""
    orig_name = (upload.filename or "").strip()
    if not orig_name or not orig_name.lower().endswith(".ifc"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only .ifc files are supported.",
        )

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stored_filename = f"{uuid4()}.ifc"
    dest_path = (UPLOAD_DIR / stored_filename).resolve()
    upload_root = UPLOAD_DIR.resolve()
    if dest_path.parent != upload_root:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid upload path.")

    digest = hashlib.sha256()
    total_bytes = 0
    header_buf = bytearray()

    try:
        with open(dest_path, "wb") as fh:
            while True:
                chunk = await upload.read(_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_IFC_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="IFC file exceeds maximum allowed upload size.",
                    )
                if len(header_buf) < 64:
                    header_buf.extend(chunk[: 64 - len(header_buf)])
                digest.update(chunk)
                fh.write(chunk)
            fh.flush()

        if total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded IFC file is empty.",
            )
        if not bytes(header_buf).lstrip().startswith(_STEP_HEADER_PREFIX):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid IFC STEP header.",
            )
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise

    return dest_path, stored_filename, total_bytes, digest.hexdigest().lower()


async def _get_model_and_authorize(
    db: AsyncSession,
    model_id: UUID,
    user_id: UUID,
    allowed_roles,
) -> BIMModel:
    model = await db.get(BIMModel, model_id)
    if model is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="BIM model not found.")
    await require_project_role(db, model.project_id, user_id, allowed_roles)
    return model


async def _get_version_and_authorize(
    db: AsyncSession,
    version_id: UUID,
    user_id: UUID,
    allowed_roles,
) -> tuple[BIMModelVersion, BIMModel]:
    version = await db.get(BIMModelVersion, version_id)
    if version is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="BIM version not found.")
    model = await _get_model_and_authorize(db, version.bim_model_id, user_id, allowed_roles)
    return version, model


@router.post(
    "/projects/{project_id}/bim/models",
    response_model=BIMUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_bim_model(
    project_id: UUID,
    file: UploadFile = File(...),
    name: str | None = Form(None),
    description: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await require_project_role(db, project_id, current_user.id, PROJECT_WRITE_ROLES)
    dest_path, stored_filename, file_size, sha256 = await _stream_and_validate_ifc_upload(file)
    model_name = (name or Path(file.filename or "BIM Model").stem).strip()[:255] or "BIM Model"

    try:
        project_file = ProjectFile(
            project_id=project_id,
            uploaded_by=current_user.id,
            original_filename=(file.filename or stored_filename)[:255],
            stored_filename=stored_filename,
            file_type=ProjectFileType.BIM,
            file_format="ifc",
            mime_type="application/x-step",
            storage_path=str(dest_path),
            file_size=file_size,
        )
        db.add(project_file)
        await db.flush()

        bim_model = BIMModel(
            project_id=project_id,
            name=model_name,
            description=description,
            created_by=current_user.id,
        )
        db.add(bim_model)
        await db.flush()

        version = BIMModelVersion(
            bim_model_id=bim_model.id,
            project_file_id=project_file.id,
            version_number=1,
            sha256=sha256,
            is_active=True,
            geometry_status="pending",
        )
        db.add(version)
        await db.flush()

        job = BIMProcessingJob(
            project_id=project_id,
            bim_model_version_id=version.id,
            status=BIMProcessingJobStatus.QUEUED,
        )
        db.add(job)
        await db.commit()
    except Exception:
        await db.rollback()
        dest_path.unlink(missing_ok=True)
        raise

    return BIMUploadResponse(
        model_id=bim_model.id,
        version_id=version.id,
        job_id=job.id,
        version_number=version.version_number,
        sha256=sha256,
        status=job.status,
    )


@router.get("/projects/{project_id}/bim/models", response_model=list[BIMModelResponse])
async def list_bim_models(
    project_id: UUID,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await require_project_role(db, project_id, current_user.id, PROJECT_READ_ROLES)
    stmt = (
        select(BIMModel)
        .where(BIMModel.project_id == project_id)
        .order_by(BIMModel.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [BIMModelResponse.model_validate(r) for r in rows]


@router.get("/bim/models/{model_id}", response_model=BIMModelResponse)
async def get_bim_model(
    model_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    model = await _get_model_and_authorize(db, model_id, current_user.id, PROJECT_READ_ROLES)
    return BIMModelResponse.model_validate(model)


@router.delete("/bim/models/{model_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_bim_model(
    model_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    model = await _get_model_and_authorize(db, model_id, current_user.id, PROJECT_ADMIN_ROLES)
    await db.delete(model)
    await db.commit()
    return None


@router.post(
    "/bim/models/{model_id}/versions",
    response_model=BIMUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_bim_version(
    model_id: UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    model = await _get_model_and_authorize(db, model_id, current_user.id, PROJECT_WRITE_ROLES)
    dest_path, stored_filename, file_size, sha256 = await _stream_and_validate_ifc_upload(file)

    try:
        max_ver = (
            await db.execute(
                select(func.coalesce(func.max(BIMModelVersion.version_number), 0)).where(
                    BIMModelVersion.bim_model_id == model.id
                )
            )
        ).scalar_one()

        project_file = ProjectFile(
            project_id=model.project_id,
            uploaded_by=current_user.id,
            original_filename=(file.filename or stored_filename)[:255],
            stored_filename=stored_filename,
            file_type=ProjectFileType.BIM,
            file_format="ifc",
            mime_type="application/x-step",
            storage_path=str(dest_path),
            file_size=file_size,
        )
        db.add(project_file)
        await db.flush()

        version = BIMModelVersion(
            bim_model_id=model.id,
            project_file_id=project_file.id,
            version_number=int(max_ver) + 1,
            sha256=sha256,
            is_active=False,
            geometry_status="pending",
        )
        db.add(version)
        await db.flush()

        job = BIMProcessingJob(
            project_id=model.project_id,
            bim_model_version_id=version.id,
            status=BIMProcessingJobStatus.QUEUED,
        )
        db.add(job)
        await db.commit()
    except Exception:
        await db.rollback()
        dest_path.unlink(missing_ok=True)
        raise

    return BIMUploadResponse(
        model_id=model.id,
        version_id=version.id,
        job_id=job.id,
        version_number=version.version_number,
        sha256=sha256,
        status=job.status,
    )


@router.get("/bim/models/{model_id}/versions", response_model=list[BIMModelVersionResponse])
async def list_bim_versions(
    model_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    model = await _get_model_and_authorize(db, model_id, current_user.id, PROJECT_READ_ROLES)
    stmt = (
        select(BIMModelVersion)
        .where(BIMModelVersion.bim_model_id == model.id)
        .order_by(BIMModelVersion.version_number.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [_serialize_version(r) for r in rows]


@router.get("/bim/versions/{version_id}", response_model=BIMModelVersionResponse)
async def get_bim_version(
    version_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    version, _ = await _get_version_and_authorize(db, version_id, current_user.id, PROJECT_READ_ROLES)
    return _serialize_version(version)


@router.get("/bim/jobs/{job_id}", response_model=BIMProcessingJobResponse)
async def get_bim_job(
    job_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    job = await db.get(BIMProcessingJob, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="BIM job not found.")
    await _get_version_and_authorize(db, job.bim_model_version_id, current_user.id, PROJECT_READ_ROLES)
    return BIMProcessingJobResponse.model_validate(job)


@router.get("/bim/versions/{version_id}/geometry")
async def get_bim_version_geometry(
    version_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    version, _ = await _get_version_and_authorize(db, version_id, current_user.id, PROJECT_READ_ROLES)
    if version.geometry_status not in {"ready", "partial"}:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Geometry is not available for this BIM version.",
        )

    processed_root = BIM_PROCESSED_DIR.resolve()
    candidate = processed_root / str(version.id) / "model.glb"
    if candidate.is_symlink():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Geometry artifact unavailable.")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(processed_root)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Geometry artifact unavailable.",
        ) from exc

    if not resolved.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Geometry artifact not found.")

    return FileResponse(
        path=str(resolved),
        media_type="model/gltf-binary",
        filename=f"{version.id}.glb",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/bim/versions/{version_id}/storeys", response_model=list[BIMStoreyResponse])
async def list_bim_storeys(
    version_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    version, _ = await _get_version_and_authorize(db, version_id, current_user.id, PROJECT_READ_ROLES)
    stmt = (
        select(BIMStorey)
        .where(BIMStorey.bim_model_version_id == version.id)
        .order_by(BIMStorey.sort_order.asc(), BIMStorey.global_id.asc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [BIMStoreyResponse.model_validate(r) for r in rows]


@router.get("/bim/versions/{version_id}/elements", response_model=PaginatedBIMElementsResponse)
async def list_bim_elements(
    version_id: UUID,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    ifc_class: str | None = Query(None, max_length=100),
    storey_id: UUID | None = Query(None),
    q: str | None = Query(None, max_length=120),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    version, _ = await _get_version_and_authorize(db, version_id, current_user.id, PROJECT_READ_ROLES)
    filters = [BIMElement.bim_model_version_id == version.id]

    if ifc_class:
        filters.append(BIMElement.ifc_class == ifc_class.strip())
    if storey_id is not None:
        storey = await db.get(BIMStorey, storey_id)
        if storey is None or storey.bim_model_version_id != version.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="storey_id does not belong to the requested BIM version.",
            )
        filters.append(BIMElement.storey_id == storey_id)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        filters.append(
            or_(
                BIMElement.name.ilike(pattern),
                BIMElement.global_id.ilike(pattern),
                BIMElement.tag.ilike(pattern),
                BIMElement.ifc_class.ilike(pattern),
            )
        )

    total = (
        await db.execute(select(func.count(BIMElement.id)).where(*filters))
    ).scalar_one()
    rows = (
        await db.execute(
            select(BIMElement)
            .where(*filters)
            .order_by(BIMElement.ifc_class.asc(), BIMElement.global_id.asc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    return PaginatedBIMElementsResponse(
        items=[BIMElementSummaryResponse.model_validate(r) for r in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


@router.get("/bim/versions/{version_id}/elements/{global_id}", response_model=BIMElementDetailResponse)
async def get_bim_element_detail(
    version_id: UUID,
    global_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    version, _ = await _get_version_and_authorize(db, version_id, current_user.id, PROJECT_READ_ROLES)
    stmt = select(BIMElement).where(
        BIMElement.bim_model_version_id == version.id,
        BIMElement.global_id == global_id,
    )
    element = (await db.execute(stmt)).scalar_one_or_none()
    if element is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="BIM element not found.")
    return BIMElementDetailResponse.model_validate(element)
