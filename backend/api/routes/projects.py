
import uuid
import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.dependencies import get_current_user
from backend.database.connection import get_db
from backend.models.user import User
from backend.models.construction_zone import ConstructionZone
from backend.models.inference_job import InferenceJobStatus
from backend.models.inspection import Inspection
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.project_member import ProjectRole
from backend.schemas.construction_zone import (
    ConstructionZoneCreate,
    ConstructionZoneUpdate,
    ConstructionZoneResponse,
)
from backend.schemas.inference_job import (
    InferenceJobArtifactsResponse,
    InferenceJobStatusResponse,
)
from backend.schemas.inspection import (
    InspectionCreate,
    InspectionResponse,
)
from backend.schemas.project import (
    ProjectCreate,
    ProjectUpdate,
    ProjectResponse,
)
from backend.services.inference_job_service import get_project_inference_job
from backend.services.project_service import (
    PROJECT_ADMIN_ROLES,
    PROJECT_WRITE_ROLES,
    create_project,
    get_user_projects,
    get_project_by_id,
    require_project_role,
    update_project,
    delete_project,
)

router = APIRouter(
    prefix="/api/v1/projects",
    tags=["Projects"],
)


async def _require_zone_manager(
    db: AsyncSession,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    await require_project_role(
        db,
        project_id,
        user_id,
        PROJECT_ADMIN_ROLES,
        forbidden_detail="Only project owners and admins can manage construction zones.",
    )


@router.get(
    "/{project_id}/zones",
    response_model=list[ConstructionZoneResponse],
    status_code=status.HTTP_200_OK,
)
async def list_project_zones_endpoint(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List construction zones for a project the current user can access."""
    project = await get_project_by_id(db, project_id, current_user.id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")

    result = await db.execute(
        select(ConstructionZone)
        .where(ConstructionZone.project_id == project_id)
        .order_by(ConstructionZone.name.asc())
    )
    return list(result.scalars().all())


@router.post(
    "/{project_id}/zones",
    response_model=ConstructionZoneResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_project_zone_endpoint(
    project_id: uuid.UUID,
    zone_data: ConstructionZoneCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a construction zone in a project (owner or admin only)."""
    await _require_zone_manager(db, project_id, current_user.id)

    existing = await db.execute(
        select(ConstructionZone.id).where(
            ConstructionZone.project_id == project_id,
            ConstructionZone.name == zone_data.name,
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A zone with this name already exists in the project.",
        )

    zone = ConstructionZone(
        project_id=project_id,
        name=zone_data.name,
        description=zone_data.description,
    )
    db.add(zone)
    try:
        await db.commit()
    except IntegrityError as error:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A zone with this name already exists in the project.",
        ) from error

    await db.refresh(zone)
    return zone


@router.get(
    "/{project_id}/zones/{zone_id}",
    response_model=ConstructionZoneResponse,
    status_code=status.HTTP_200_OK,
)
async def get_project_zone_endpoint(
    project_id: uuid.UUID,
    zone_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Retrieve one construction zone for an accessible project."""
    project = await get_project_by_id(db, project_id, current_user.id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")

    result = await db.execute(
        select(ConstructionZone).where(
            ConstructionZone.id == zone_id,
            ConstructionZone.project_id == project_id,
        )
    )
    zone = result.scalar_one_or_none()
    if zone is None:
        raise HTTPException(status_code=404, detail="Construction zone not found.")
    return zone


@router.patch(
    "/{project_id}/zones/{zone_id}",
    response_model=ConstructionZoneResponse,
    status_code=status.HTTP_200_OK,
)
async def update_project_zone_endpoint(
    project_id: uuid.UUID,
    zone_id: uuid.UUID,
    zone_data: ConstructionZoneUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update a construction zone in a project (owner or admin only)."""
    await _require_zone_manager(db, project_id, current_user.id)

    update_data = zone_data.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one field must be provided.",
        )

    result = await db.execute(
        select(ConstructionZone).where(
            ConstructionZone.id == zone_id,
            ConstructionZone.project_id == project_id,
        )
    )
    zone = result.scalar_one_or_none()
    if zone is None:
        raise HTTPException(status_code=404, detail="Construction zone not found.")

    if "name" in update_data and update_data["name"] is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Zone name cannot be empty.",
        )

    if "name" in update_data and update_data["name"] != zone.name:
        dup = await db.execute(
            select(ConstructionZone.id).where(
                ConstructionZone.project_id == project_id,
                ConstructionZone.name == update_data["name"],
                ConstructionZone.id != zone_id,
            )
        )
        if dup.scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A zone with this name already exists in the project.",
            )

    for field, value in update_data.items():
        setattr(zone, field, value)

    try:
        await db.commit()
    except IntegrityError as error:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A zone with this name already exists in the project.",
        ) from error

    await db.refresh(zone)
    return zone


@router.delete(
    "/{project_id}/zones/{zone_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_project_zone_endpoint(
    project_id: uuid.UUID,
    zone_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete a construction zone (owner or admin only); linked inspections keep zone_id = NULL."""
    await _require_zone_manager(db, project_id, current_user.id)

    result = await db.execute(
        select(ConstructionZone).where(
            ConstructionZone.id == zone_id,
            ConstructionZone.project_id == project_id,
        )
    )
    zone = result.scalar_one_or_none()
    if zone is None:
        raise HTTPException(status_code=404, detail="Construction zone not found.")

    await db.delete(zone)
    await db.commit()


def _build_inspection_response(
    inspection: Inspection,
    image_file: ProjectFile,
    zone: ConstructionZone | None,
) -> InspectionResponse:
    return InspectionResponse(
        id=inspection.id,
        project_id=inspection.project_id,
        image_id=inspection.image_id,
        zone_id=inspection.zone_id,
        zone_name=zone.name if zone is not None else None,
        notes=inspection.notes,
        inspected_at=inspection.inspected_at,
        original_filename=image_file.original_filename,
        file_size=image_file.file_size,
        latitude=image_file.latitude,
        longitude=image_file.longitude,
    )


@router.get(
    "/{project_id}/inspections",
    response_model=list[InspectionResponse],
    status_code=status.HTTP_200_OK,
)
async def list_project_inspections_endpoint(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List inspection records linked to site images for an accessible project."""
    project = await get_project_by_id(db, project_id, current_user.id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")

    result = await db.execute(
        select(Inspection, ProjectFile, ConstructionZone)
        .join(ProjectFile, ProjectFile.id == Inspection.image_id)
        .outerjoin(
            ConstructionZone,
            and_(
                ConstructionZone.id == Inspection.zone_id,
                ConstructionZone.project_id == project_id,
            ),
        )
        .where(
            Inspection.project_id == project_id,
            ProjectFile.project_id == project_id,
        )
        .order_by(Inspection.inspected_at.desc())
    )
    return [
        _build_inspection_response(inspection, image_file, zone)
        for inspection, image_file, zone in result.all()
    ]


@router.post(
    "/{project_id}/inspections",
    response_model=InspectionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_project_inspection_endpoint(
    project_id: uuid.UUID,
    inspection_data: InspectionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create an inspection record linked to an existing site image in the project."""
    await require_project_role(
        db,
        project_id,
        current_user.id,
        PROJECT_WRITE_ROLES,
        forbidden_detail="Viewers cannot create inspection records.",
    )

    image_result = await db.execute(
        select(ProjectFile).where(
            ProjectFile.id == inspection_data.image_id,
            ProjectFile.project_id == project_id,
            ProjectFile.file_type == ProjectFileType.SITE_IMAGE,
        )
    )
    image_file = image_result.scalar_one_or_none()
    if image_file is None:
        raise HTTPException(status_code=404, detail="Image not found.")

    zone: ConstructionZone | None = None
    if inspection_data.zone_id is not None:
        zone_result = await db.execute(
            select(ConstructionZone).where(
                ConstructionZone.id == inspection_data.zone_id,
                ConstructionZone.project_id == project_id,
            )
        )
        zone = zone_result.scalar_one_or_none()
        if zone is None:
            raise HTTPException(
                status_code=404,
                detail="Construction zone not found.",
            )

    existing_result = await db.execute(
        select(Inspection.id).where(Inspection.image_id == image_file.id)
    )
    if existing_result.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An inspection record already exists for this image.",
        )

    inspection = Inspection(
        project_id=project_id,
        image_id=image_file.id,
        zone_id=zone.id if zone is not None else None,
        notes=inspection_data.notes,
    )
    db.add(inspection)
    try:
        await db.commit()
    except IntegrityError as error:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An inspection record already exists for this image.",
        ) from error

    await db.refresh(inspection)
    return _build_inspection_response(inspection, image_file, zone)


@router.get(
    "/{project_id}/inspections/{inspection_id}",
    response_model=InspectionResponse,
    status_code=status.HTTP_200_OK,
)
async def get_project_inspection_endpoint(
    project_id: uuid.UUID,
    inspection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Retrieve one inspection record belonging to an accessible project."""
    project = await get_project_by_id(db, project_id, current_user.id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")

    result = await db.execute(
        select(Inspection, ProjectFile, ConstructionZone)
        .join(ProjectFile, ProjectFile.id == Inspection.image_id)
        .outerjoin(
            ConstructionZone,
            and_(
                ConstructionZone.id == Inspection.zone_id,
                ConstructionZone.project_id == project_id,
            ),
        )
        .where(
            Inspection.id == inspection_id,
            Inspection.project_id == project_id,
            ProjectFile.project_id == project_id,
        )
    )
    record = result.one_or_none()
    if record is None:
        raise HTTPException(status_code=404, detail="Inspection not found.")

    inspection, image_file, zone = record
    return _build_inspection_response(inspection, image_file, zone)


@router.get("/{project_id}/images", status_code=status.HTTP_200_OK)
async def get_project_images_endpoint(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List site images for a project the current user can access."""
    project = await get_project_by_id(db, project_id, current_user.id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")

    result = await db.execute(
        select(ProjectFile)
        .where(
            ProjectFile.project_id == project_id,
            ProjectFile.file_type == ProjectFileType.SITE_IMAGE,
        )
        .order_by(ProjectFile.created_at.desc())
    )
    return [
        {
            "id": str(item.id),
            "original_filename": item.original_filename,
            "file_size": item.file_size,
            "created_at": item.created_at,
            "latitude": item.latitude,
            "longitude": item.longitude,
        }
        for item in result.scalars().all()
    ]


async def _get_authorized_site_image_and_paths(
    db: AsyncSession,
    project_id: uuid.UUID,
    image_id: uuid.UUID,
    user_id: uuid.UUID,
) -> tuple[ProjectFile, Path, Path]:
    project = await get_project_by_id(db, project_id, user_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")

    result = await db.execute(
        select(ProjectFile).where(
            ProjectFile.id == image_id,
            ProjectFile.project_id == project_id,
            ProjectFile.file_type == ProjectFileType.SITE_IMAGE,
        )
    )
    image_file = result.scalar_one_or_none()
    if image_file is None:
        raise HTTPException(status_code=404, detail="Image not found.")

    project_root = Path(__file__).resolve().parents[3]
    uploads_root = (project_root / "storage" / "uploads").resolve()
    processed_root = (project_root / "storage" / "processed").resolve()

    image_path = Path(image_file.storage_path).resolve()
    try:
        image_path.relative_to(uploads_root)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="Image not found.") from error

    processed_dir = (processed_root / image_path.stem).resolve()
    try:
        processed_dir.relative_to(processed_root)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="Image not found.") from error

    return image_file, image_path, processed_dir


def _resolve_job_artifacts(
    project_id: uuid.UUID,
    image_file: ProjectFile,
) -> InferenceJobArtifactsResponse:
    """Build safe relative API artifact URLs for a succeeded InferenceJob."""
    base_url = f"/api/v1/projects/{project_id}/images/{image_file.id}"
    project_root = Path(__file__).resolve().parents[3]
    uploads_root = (project_root / "storage" / "uploads").resolve()
    processed_root = (project_root / "storage" / "processed").resolve()

    annotated_url: str | None = None
    overlay_url: str | None = None
    analysis_url: str | None = None

    try:
        image_path = Path(image_file.storage_path).resolve()
        image_path.relative_to(uploads_root)
        processed_dir = (processed_root / image_path.stem).resolve()
        processed_dir.relative_to(processed_root)
    except (OSError, ValueError):
        return InferenceJobArtifactsResponse(original_url=f"{base_url}/file")

    annotated_path = (processed_dir / "annotated_image.jpg").resolve()
    overlay_path = (processed_dir / "segmented_overlay.jpg").resolve()
    results_path = (processed_dir / "results.json").resolve()

    try:
        annotated_path.relative_to(processed_dir)
        if annotated_path.is_file():
            annotated_url = f"{base_url}/annotated"
    except ValueError:
        pass

    try:
        overlay_path.relative_to(processed_dir)
        if overlay_path.is_file():
            overlay_url = f"{base_url}/overlay"
    except ValueError:
        pass

    try:
        results_path.relative_to(processed_dir)
        if results_path.is_file():
            analysis_url = f"{base_url}/analysis"
    except ValueError:
        pass

    return InferenceJobArtifactsResponse(
        original_url=f"{base_url}/file",
        annotated_url=annotated_url,
        overlay_url=overlay_url,
        analysis_url=analysis_url,
    )


@router.get(
    "/{project_id}/jobs/{job_id}",
    response_model=InferenceJobStatusResponse,
    status_code=status.HTTP_200_OK,
)
async def get_project_job_status_endpoint(
    project_id: uuid.UUID,
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Retrieve safe status and artifact links for a project inference job."""
    project = await get_project_by_id(db, project_id, current_user.id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")

    row = await get_project_inference_job(db, project_id, job_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Inference job not found.")

    job, image_file = row
    artifacts: InferenceJobArtifactsResponse | None = None
    if job.status == InferenceJobStatus.SUCCEEDED:
        artifacts = _resolve_job_artifacts(project_id, image_file)

    return InferenceJobStatusResponse(
        project_id=job.project_id,
        job_id=job.id,
        image_id=job.image_id,
        status=job.status,
        prompt_profile=job.prompt_profile,
        processing_version=job.processing_version,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        error_code=job.error_code,
        artifacts=artifacts,
    )


def sanitize_analysis_payload(
    raw_analysis: dict,
    has_annotated_image: bool,
    has_segmented_overlay: bool = False,
) -> dict:
    """Strip server filesystem paths before returning AI analysis JSON."""
    objects = []
    for item in raw_analysis.get("objects") or []:
        if not isinstance(item, dict):
            continue
        objects.append(
            {
                "object_id": item.get("object_id"),
                "label": item.get("label"),
                "detection_confidence": item.get("detection_confidence"),
                "bounding_box": item.get("bounding_box"),
                "segmentation_score": item.get("segmentation_score"),
                "mask_area_pixels": item.get("mask_area_pixels"),
            }
        )

    return {
        "image_width": raw_analysis.get("image_width"),
        "image_height": raw_analysis.get("image_height"),
        "prompt_profile": raw_analysis.get("prompt_profile"),
        "prompt": raw_analysis.get("prompt"),
        "detection_count": raw_analysis.get("detection_count"),
        "segmentation_count": raw_analysis.get("segmentation_count"),
        "objects": objects,
        "has_annotated_image": has_annotated_image,
        "has_segmented_overlay": has_segmented_overlay,
    }


@router.get("/{project_id}/images/{image_id}/analysis")
async def get_project_image_analysis_endpoint(
    project_id: uuid.UUID,
    image_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    image_file, _, processed_dir = await _get_authorized_site_image_and_paths(
        db,
        project_id,
        image_id,
        current_user.id,
    )
    result_path = (processed_dir / "results.json").resolve()
    try:
        result_path.relative_to(processed_dir)
        with result_path.open("r", encoding="utf-8") as file:
            raw_analysis = json.load(file)
    except (ValueError, OSError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=404, detail="Saved analysis not found.") from error

    if not isinstance(raw_analysis, dict):
        raise HTTPException(status_code=404, detail="Saved analysis not found.")

    annotated_path = (processed_dir / "annotated_image.jpg").resolve()
    try:
        annotated_path.relative_to(processed_dir)
        has_annotated_image = annotated_path.is_file()
    except ValueError:
        has_annotated_image = False

    overlay_path = (processed_dir / "segmented_overlay.jpg").resolve()
    try:
        overlay_path.relative_to(processed_dir)
        has_segmented_overlay = overlay_path.is_file()
    except ValueError:
        has_segmented_overlay = False

    return {
        "image": {
            "id": str(image_file.id),
            "original_filename": image_file.original_filename,
        },
        "analysis": sanitize_analysis_payload(
            raw_analysis,
            has_annotated_image,
            has_segmented_overlay,
        ),
    }


@router.get("/{project_id}/images/{image_id}/overlay")
async def get_project_image_overlay_endpoint(
    project_id: uuid.UUID,
    image_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _, _, processed_dir = await _get_authorized_site_image_and_paths(
        db,
        project_id,
        image_id,
        current_user.id,
    )
    overlay_path = (processed_dir / "segmented_overlay.jpg").resolve()
    try:
        overlay_path.relative_to(processed_dir)
    except ValueError as error:
        raise HTTPException(
            status_code=404,
            detail="Segmentation overlay not found.",
        ) from error
    if not overlay_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="Segmentation overlay not found.",
        )
    return FileResponse(overlay_path, media_type="image/jpeg")


@router.get("/{project_id}/images/{image_id}/annotated")
async def get_project_image_annotated_endpoint(
    project_id: uuid.UUID,
    image_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _, _, processed_dir = await _get_authorized_site_image_and_paths(
        db,
        project_id,
        image_id,
        current_user.id,
    )
    annotated_path = (processed_dir / "annotated_image.jpg").resolve()
    try:
        annotated_path.relative_to(processed_dir)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="Annotated image not found.") from error
    if not annotated_path.is_file():
        raise HTTPException(status_code=404, detail="Annotated image not found.")
    return FileResponse(annotated_path, media_type="image/jpeg")


@router.get("/{project_id}/images/{image_id}/file")
async def get_project_image_file_endpoint(
    project_id: uuid.UUID,
    image_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    image_file, path, _ = await _get_authorized_site_image_and_paths(
        db,
        project_id,
        image_id,
        current_user.id,
    )
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Image file not found.")
    return FileResponse(path, media_type=image_file.mime_type)


@router.post(
    "",
    response_model=ProjectResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_project_endpoint(
    project_data: ProjectCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a project owned by the authenticated user."""

    project = await create_project(
        db=db,
        project_data=project_data,
        owner_id=current_user.id,
    )

    return project


@router.get(
    "",
    response_model=list[ProjectResponse],
    status_code=status.HTTP_200_OK,
)
async def get_user_projects_endpoint(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Retrieve projects owned by or shared with the current user."""

    projects = await get_user_projects(
        db=db,
        user_id=current_user.id,
    )

    return projects


@router.get(
    "/{project_id}",
    response_model=ProjectResponse,
    status_code=status.HTTP_200_OK,
)
async def get_project_by_id_endpoint(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Retrieve one project accessible to the current user."""

    project = await get_project_by_id(
        db=db,
        project_id=project_id,
        user_id=current_user.id,
    )

    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    return project


@router.patch(
    "/{project_id}",
    response_model=ProjectResponse,
    status_code=status.HTTP_200_OK,
)
async def update_project_endpoint(
    project_id: uuid.UUID,
    project_data: ProjectUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update a project if the user is its owner or an admin."""

    try:
        project = await update_project(
            db=db,
            project_id=project_id,
            user_id=current_user.id,
            project_data=project_data,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        ) from error

    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )

    return project


@router.delete(
    "/{project_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_project_endpoint(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete a project only if the current user is its owner."""

    deleted = await delete_project(
        db=db,
        project_id=project_id,
        user_id=current_user.id,
    )

    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found.",
        )
