from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import logging
import math
import os
from pathlib import Path
import threading
import warnings
from uuid import UUID, uuid4
import asyncio
from typing import Annotated

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select, text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
import torch

from backend.api.dependencies import get_current_user
from backend.api.routes.auth import router as auth_router
from backend.api.routes.projects import router as projects_router
from backend.api.routes.bim import router as bim_router
from backend.api.routes.documents import router as documents_router
from backend.api.routes.document_classifications import router as document_classifications_router
from backend.api.routes.boq_review import router as boq_review_router
from backend.database.connection import AsyncSessionLocal, close_database, engine, get_db
from backend.models.construction_zone import ConstructionZone
from backend.models.inference_job import InferenceJob, InferenceJobStatus
from backend.models.inspection import Inspection
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.user import User
from backend.schemas.inference_job import ImageDimensionsResponse, UploadAcceptedResponse
from backend.services.construction_vision_pipeline import resolve_prompt_profile
from backend.services.inference_job_service import get_upload_bundle_by_idempotency_key
from backend.services.project_service import (
    PROJECT_WRITE_ROLES,
    get_project_by_id,
    require_project_role,
)


# --------------------------------------------------
# LOGGING
# --------------------------------------------------

logger = logging.getLogger(__name__)


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

def _read_positive_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as error:
        raise RuntimeError(f"Configuration {name} must be an integer, got {raw!r}.") from error
    if value < minimum:
        raise RuntimeError(f"Configuration {name} must be >= {minimum}, got {value}.")
    return value


PROJECT_ROOT = Path(__file__).resolve().parents[1]

UPLOAD_DIR = PROJECT_ROOT / "storage" / "uploads"
PROCESSED_DIR = PROJECT_ROOT / "storage" / "processed"

MAX_UPLOAD_BYTES = _read_positive_int_env("MAX_UPLOAD_BYTES", 15 * 1024 * 1024)  # 15 MB
MAX_UPLOAD_SIZE = MAX_UPLOAD_BYTES  # Backward-compatible alias
MAX_IMAGE_WIDTH = _read_positive_int_env("MAX_IMAGE_WIDTH", 10_000)
MAX_IMAGE_HEIGHT = _read_positive_int_env("MAX_IMAGE_HEIGHT", 10_000)
MAX_IMAGE_PIXELS = _read_positive_int_env("MAX_IMAGE_PIXELS", 40_000_000)  # 40 MP
MAX_CONCURRENT_UPLOADS = _read_positive_int_env("MAX_CONCURRENT_UPLOADS", 4)
DEFAULT_PROCESSING_VERSION = "pipeline_v1"
IDEMPOTENCY_CONSTRAINT_NAME = "uq_inference_jobs_project_id_idempotency_key"

# Configure Pillow's global decompression-bomb limit once at module load
# (never mutate globally per request in a concurrent server).
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

ALLOWED_FORMATS = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
}

ALLOWED_CONTENT_TYPES = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/webp": "WEBP",
}


class UploadAdmissionController:
    """Thread-safe bounded admission gate for concurrent upload buffering & decoding.

    Bounds peak RAM usage from concurrent 15 MB upload reads and 40 MP Pillow
    decodes while GPU inference concurrency is managed independently by the
    standalone worker process.
    """

    def __init__(self, max_concurrent: int = MAX_CONCURRENT_UPLOADS):
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1")
        self.max_concurrent = max_concurrent
        self._lock = threading.Lock()
        self._in_flight = 0

    def try_acquire(self) -> bool:
        with self._lock:
            if self._in_flight >= self.max_concurrent:
                return False
            self._in_flight += 1
            return True

    def release(self) -> None:
        with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight


# --------------------------------------------------
# APPLICATION LIFECYCLE
# --------------------------------------------------

upload_admission = UploadAdmissionController(MAX_CONCURRENT_UPLOADS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    loop = asyncio.get_running_loop()
    logger.info("FastAPI runtime event loop: %s", type(loop).__name__)

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)

    logger.info("Connecting to PostgreSQL...")
    async with engine.connect() as connection:
        result = await connection.execute(text("SELECT 1"))
        logger.info("PostgreSQL connection verified: %s", result.scalar_one())

    logger.info("SiteSync AI API is ready (inference decoupled to standalone worker).")

    yield

    logger.info("Shutting down SiteSync AI API...")
    await close_database()
    logger.info("PostgreSQL connection pool closed.")


# --------------------------------------------------
# FASTAPI APPLICATION
# --------------------------------------------------

app = FastAPI(
    title="SiteSync AI",
    description="AI-powered Construction Monitoring Platform",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(auth_router)
app.include_router(projects_router)
app.include_router(bim_router)
app.include_router(documents_router)
app.include_router(document_classifications_router)
app.include_router(boq_review_router)


# --------------------------------------------------
# ROOT & HEALTH ENDPOINTS
# --------------------------------------------------

@app.get("/")
def root():
    return {
        "application": "SiteSync AI",
        "message": "Construction Monitoring API is running",
    }


@app.get("/health")
def health_check():
    gpu_available = torch.cuda.is_available()
    return {
        "status": "healthy",
        "inference_mode": "async_worker",
        "gpu_available": gpu_available,
        "gpu_name": torch.cuda.get_device_name(0) if gpu_available else None,
        "models_loaded": False,
    }


def read_exif_gps(image: Image.Image) -> tuple[float | None, float | None]:
    """Read and validate latitude/longitude independently from EXIF GPS metadata."""
    try:
        gps = image.getexif().get_ifd(34853)
    except (AttributeError, TypeError, ValueError):
        return None, None

    if not gps:
        return None, None

    def normalize_ref(raw_ref) -> str | None:
        if isinstance(raw_ref, bytes):
            raw_ref = raw_ref.decode("ascii", errors="ignore")
        if not isinstance(raw_ref, str):
            return None
        return raw_ref.strip().upper() or None

    def decimal(
        ref_key: int,
        value_key: int,
        valid_refs: tuple[str, str],
        max_abs: float,
    ) -> float | None:
        try:
            ref = normalize_ref(gps.get(ref_key))
            if ref not in valid_refs:
                return None

            values = gps.get(value_key)
            if not values or len(values) != 3:
                return None

            degrees, minutes, seconds = (float(part) for part in values)
            if not all(math.isfinite(part) for part in (degrees, minutes, seconds)):
                return None

            if not (0.0 <= degrees <= max_abs and 0.0 <= minutes < 60.0 and 0.0 <= seconds < 60.0):
                return None

            value = degrees + minutes / 60.0 + seconds / 3600.0
            if not math.isfinite(value) or value > max_abs:
                return None

            if ref == valid_refs[1]:
                value = -value
            return value
        except (AttributeError, TypeError, ValueError, ZeroDivisionError):
            return None

    latitude = decimal(1, 2, ("N", "S"), 90.0)
    longitude = decimal(3, 4, ("E", "W"), 180.0)
    return latitude, longitude


def _validate_image_dimensions(width: int, height: int) -> None:
    if width <= 0 or height <= 0:
        raise HTTPException(
            status_code=400,
            detail="Invalid image dimensions.",
        )
    if width > MAX_IMAGE_WIDTH or height > MAX_IMAGE_HEIGHT:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Image dimensions ({width}x{height}) exceed maximum allowed "
                f"({MAX_IMAGE_WIDTH}x{MAX_IMAGE_HEIGHT})."
            ),
        )
    if width * height > MAX_IMAGE_PIXELS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Image pixel count ({width * height:,}) exceeds maximum allowed "
                f"({MAX_IMAGE_PIXELS:,})."
            ),
        )


def validate_and_decode_image(
    image_bytes: bytes,
    declared_content_type: str | None,
) -> tuple[str, int, int, float | None, float | None]:
    """Validate format, MIME match, dimensions, decompression-bomb limits, and decode pixels."""
    expected_format = ALLOWED_CONTENT_TYPES.get(declared_content_type or "")
    if expected_format is None:
        raise HTTPException(
            status_code=415,
            detail="Only JPEG, PNG and WEBP images are supported.",
        )

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)

            with Image.open(BytesIO(image_bytes)) as image:
                image.verify()

            with Image.open(BytesIO(image_bytes)) as image:
                raw_format = image.format
                image_format = "JPEG" if raw_format == "MPO" else raw_format

                if image_format not in ALLOWED_FORMATS:
                    raise HTTPException(
                        status_code=415,
                        detail=(
                            f"Unsupported image format detected: {raw_format or 'unknown'}. "
                            "Export as JPEG, PNG, or WEBP and retry."
                        ),
                    )

                if image_format != expected_format:
                    raise HTTPException(
                        status_code=415,
                        detail="Declared content type does not match actual image format.",
                    )

                raw_width, raw_height = image.size
                _validate_image_dimensions(raw_width, raw_height)

                latitude, longitude = read_exif_gps(image)

                # Decode full pixel data to catch truncated or corrupted payloads
                # that pass header-only verify().
                image.load()

                orientation = image.getexif().get(274)
                if orientation in {5, 6, 7, 8}:
                    image_width, image_height = raw_height, raw_width
                else:
                    image_width, image_height = raw_width, raw_height
                _validate_image_dimensions(image_width, image_height)

                return image_format, image_width, image_height, latitude, longitude

    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise HTTPException(
            status_code=413,
            detail="Image exceeds safe decoded pixel limits.",
        )
    except UnidentifiedImageError:
        raise HTTPException(
            status_code=400,
            detail="Uploaded file is not a valid image.",
        )
    except OSError:
        raise HTTPException(
            status_code=400,
            detail="Image file is corrupted or invalid.",
        )


def _compute_file_sha256(file_path: Path, uploads_root: Path) -> str | None:
    resolved = file_path.resolve()
    try:
        resolved.relative_to(uploads_root.resolve())
    except ValueError:
        return None
    if not resolved.is_file():
        return None
    digest = hashlib.sha256()
    with resolved.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cleanup_upload_artifacts(
    saved_path: Path,
    *,
    source_created: bool,
) -> None:
    """Best-effort, idempotent cleanup of the uploaded source file created by one request."""
    if source_created:
        try:
            saved_path.unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not remove failed upload source file: %s", saved_path)


async def verify_upload_committed(project_file_id: UUID | None) -> bool | None:
    """Check in a fresh DB session whether the upload record actually committed.

    Returns:
        True  - record exists (commit succeeded despite exception).
        False - query succeeded and record does not exist (safe to clean up).
        None  - outcome could not be determined (preserve artifacts).
    """
    if project_file_id is None:
        return None

    try:
        async with AsyncSessionLocal() as check_db:
            result = await check_db.execute(
                select(ProjectFile.id).where(ProjectFile.id == project_file_id)
            )
            return result.scalar_one_or_none() is not None
    except Exception:
        logger.exception(
            "Unable to verify upload commit outcome in fresh DB session for project_file_id=%s",
            project_file_id,
        )
        return None


def _resolve_idempotency_key(
    header_value: str | None,
    form_value: str | None,
) -> str | None:
    clean_header = header_value.strip() if header_value is not None else None
    clean_form = form_value.strip() if form_value is not None else None

    if header_value is not None and not clean_header:
        raise HTTPException(status_code=422, detail="Idempotency-Key cannot be blank.")
    if form_value is not None and not clean_form:
        raise HTTPException(status_code=422, detail="idempotency_key cannot be blank.")

    if clean_header and clean_form and clean_header != clean_form:
        raise HTTPException(
            status_code=422,
            detail="Conflicting Idempotency-Key header and idempotency_key form field.",
        )

    key = clean_header or clean_form
    if key is not None and len(key) > 128:
        raise HTTPException(
            status_code=422,
            detail="Idempotency key must not exceed 128 characters.",
        )
    return key


def _is_idempotency_unique_violation(error: IntegrityError) -> bool:
    """Return True only when DB error proves a 23505 violation on the idempotency constraint."""
    orig = getattr(error, "orig", None)
    if orig is None:
        return False

    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate != "23505":
        return False

    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) or getattr(orig, "constraint_name", None)
    if constraint_name is not None:
        return constraint_name == IDEMPOTENCY_CONSTRAINT_NAME

    return IDEMPOTENCY_CONSTRAINT_NAME in str(orig)


async def _build_idempotent_replay_or_conflict(
    bundle: tuple[InferenceJob, ProjectFile, Inspection, ConstructionZone | None],
    *,
    project_id: UUID,
    uploaded_bytes_len: int,
    uploaded_sha256: str,
    image_width: int,
    image_height: int,
    resolved_profile: str,
    processing_version: str,
    zone_uuid: UUID | None,
    normalized_notes: str | None,
) -> UploadAcceptedResponse:
    existing_job, existing_file, existing_inspection, existing_zone = bundle

    if (
        existing_job.processing_version != processing_version
        or existing_job.prompt_profile != resolved_profile
        or existing_inspection.zone_id != zone_uuid
        or existing_inspection.notes != normalized_notes
        or existing_file.file_size != uploaded_bytes_len
    ):
        raise HTTPException(
            status_code=409,
            detail="Idempotency key already used with different upload parameters or image data.",
        )

    existing_sha256 = await asyncio.to_thread(
        _compute_file_sha256,
        Path(existing_file.storage_path),
        UPLOAD_DIR,
    )
    if existing_sha256 is None or existing_sha256 != uploaded_sha256:
        raise HTTPException(
            status_code=409,
            detail="Idempotency key already used with different upload parameters or image data.",
        )

    return UploadAcceptedResponse(
        status="accepted",
        project_id=project_id,
        image_id=existing_file.id,
        inspection_id=existing_inspection.id,
        job_id=existing_job.id,
        job_status=existing_job.status,
        processing_version=existing_job.processing_version,
        prompt_profile=existing_job.prompt_profile,
        saved_filename=existing_file.stored_filename,
        original_filename=existing_file.original_filename,
        uploaded_at=existing_job.created_at or existing_file.created_at or datetime.now(timezone.utc),
        zone_id=existing_inspection.zone_id,
        zone_name=existing_zone.name if existing_zone is not None else None,
        notes=existing_inspection.notes,
        image_dimensions=ImageDimensionsResponse(width=image_width, height=image_height),
        idempotent_replay=True,
    )


# --------------------------------------------------
# IMAGE UPLOAD AND ASYNCHRONOUS JOB CREATION ENDPOINT
# --------------------------------------------------

@app.post(
    "/api/v1/images/upload",
    response_model=UploadAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_construction_image(
    project_id: Annotated[str, Form()],
    file: UploadFile = File(...),
    zone_id: Annotated[str | None, Form()] = None,
    notes: Annotated[str | None, Form()] = None,
    prompt_profile: Annotated[str | None, Form()] = None,
    idempotency_key: Annotated[str | None, Form()] = None,
    idempotency_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        project_uuid = UUID(project_id)
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Invalid project ID.") from error

    normalized_zone_id = zone_id.strip() or None if zone_id is not None else None
    zone_uuid: UUID | None = None
    if normalized_zone_id is not None:
        try:
            zone_uuid = UUID(normalized_zone_id)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="Invalid zone ID.") from error

    normalized_notes = notes.strip() or None if notes is not None else None
    resolved_idempotency_key = _resolve_idempotency_key(idempotency_header, idempotency_key)

    project = await get_project_by_id(db, project_uuid, current_user.id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")

    await require_project_role(
        db,
        project.id,
        current_user.id,
        PROJECT_WRITE_ROLES,
        forbidden_detail="Viewers cannot upload construction images.",
    )

    zone: ConstructionZone | None = None
    if zone_uuid is not None:
        zone_result = await db.execute(
            select(ConstructionZone).where(
                ConstructionZone.id == zone_uuid,
                ConstructionZone.project_id == project.id,
            )
        )
        zone = zone_result.scalar_one_or_none()
        if zone is None:
            raise HTTPException(status_code=404, detail="Construction zone not found.")

    # Check declared content type (treated as untrusted metadata; verified against decoded bytes below).
    if file.content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=415,
            detail="Only JPEG, PNG and WEBP images are supported.",
        )

    if not upload_admission.try_acquire():
        raise HTTPException(
            status_code=429,
            detail="Server is busy processing other uploads. Please try again shortly.",
        )

    decode_entered = threading.Event()
    decode_done = threading.Event()

    try:
        image_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
        await file.close()

        if not image_bytes:
            raise HTTPException(
                status_code=400,
                detail="Uploaded file is empty.",
            )

        if len(image_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Image exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit.",
            )

        def _decode_in_thread():
            decode_entered.set()
            try:
                return validate_and_decode_image(image_bytes, file.content_type)
            finally:
                decode_done.set()

        decode_future = asyncio.ensure_future(asyncio.to_thread(_decode_in_thread))
        while True:
            try:
                image_format, image_width, image_height, latitude, longitude = await asyncio.shield(
                    decode_future
                )
                break
            except asyncio.CancelledError:
                if not decode_entered.is_set() and decode_future.cancelled():
                    raise
                while not decode_done.is_set():
                    try:
                        await asyncio.shield(decode_future)
                        break
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                raise

        uploaded_sha256 = hashlib.sha256(image_bytes).hexdigest()
        resolved_profile, _ = resolve_prompt_profile(prompt_profile)
        processing_version = DEFAULT_PROCESSING_VERSION

        if resolved_idempotency_key is not None:
            existing_bundle = await get_upload_bundle_by_idempotency_key(
                db,
                project_id=project.id,
                idempotency_key=resolved_idempotency_key,
            )
            if existing_bundle is not None:
                return await _build_idempotent_replay_or_conflict(
                    existing_bundle,
                    project_id=project.id,
                    uploaded_bytes_len=len(image_bytes),
                    uploaded_sha256=uploaded_sha256,
                    image_width=image_width,
                    image_height=image_height,
                    resolved_profile=resolved_profile,
                    processing_version=processing_version,
                    zone_uuid=zone.id if zone is not None else None,
                    normalized_notes=normalized_notes,
                )

        storage_uuid = str(uuid4())
        extension = ALLOWED_FORMATS[image_format]
        saved_filename = f"{storage_uuid}{extension}"
        saved_path = UPLOAD_DIR / saved_filename

        source_created = False
        commit_attempted = False
        committed = False
        project_file_id: UUID | None = None

        try:
            # Exclusive creation ensures cleanup can never remove an older upload.
            with saved_path.open("xb") as saved_file:
                source_created = True
                saved_file.write(image_bytes)

            now_utc = datetime.now(timezone.utc)

            project_file = ProjectFile(
                project_id=project.id,
                uploaded_by=current_user.id,
                original_filename=(file.filename or saved_filename)[:255],
                stored_filename=saved_filename,
                file_type=ProjectFileType.SITE_IMAGE,
                file_format=image_format.lower(),
                mime_type=file.content_type or "application/octet-stream",
                storage_path=str(saved_path),
                file_size=len(image_bytes),
                latitude=latitude,
                longitude=longitude,
            )
            db.add(project_file)
            await db.flush()
            project_file_id = project_file.id

            inspection = Inspection(
                project_id=project.id,
                image_id=project_file.id,
                zone_id=zone.id if zone is not None else None,
                notes=normalized_notes,
            )
            db.add(inspection)
            await db.flush()

            inference_job = InferenceJob(
                project_id=project.id,
                image_id=project_file.id,
                status=InferenceJobStatus.QUEUED,
                prompt_profile=resolved_profile,
                processing_version=processing_version,
                idempotency_key=resolved_idempotency_key,
                attempts=0,
                max_attempts=3,
            )
            db.add(inference_job)
            await db.flush()

            response_payload = UploadAcceptedResponse(
                status="accepted",
                project_id=project.id,
                image_id=project_file.id,
                inspection_id=inspection.id,
                job_id=inference_job.id,
                job_status=inference_job.status,
                processing_version=inference_job.processing_version,
                prompt_profile=inference_job.prompt_profile,
                saved_filename=saved_filename,
                original_filename=project_file.original_filename,
                uploaded_at=getattr(inference_job, "created_at", None) or now_utc,
                zone_id=inspection.zone_id,
                zone_name=zone.name if zone is not None else None,
                notes=inspection.notes,
                image_dimensions=ImageDimensionsResponse(width=image_width, height=image_height),
                idempotent_replay=False,
            )

            # Validate strict JSON serializability before committing.
            json.dumps(response_payload.model_dump(mode="json"), allow_nan=False)

            commit_attempted = True
            await db.commit()
            committed = True
            return response_payload

        except IntegrityError as error:
            try:
                await db.rollback()
            except Exception:
                logger.exception(
                    "Database rollback failed after IntegrityError for project_id=%s",
                    project.id,
                )
            cleanup_upload_artifacts(saved_path, source_created=source_created)

            if (
                resolved_idempotency_key is not None
                and _is_idempotency_unique_violation(error)
            ):
                winning_bundle = await get_upload_bundle_by_idempotency_key(
                    db,
                    project_id=project.id,
                    idempotency_key=resolved_idempotency_key,
                )
                if winning_bundle is not None:
                    return await _build_idempotent_replay_or_conflict(
                        winning_bundle,
                        project_id=project.id,
                        uploaded_bytes_len=len(image_bytes),
                        uploaded_sha256=uploaded_sha256,
                        image_width=image_width,
                        image_height=image_height,
                        resolved_profile=resolved_profile,
                        processing_version=processing_version,
                        zone_uuid=zone.id if zone is not None else None,
                        normalized_notes=normalized_notes,
                    )

            logger.exception(
                "Upload integrity failure for project_id=%s storage_uuid=%s",
                project.id,
                storage_uuid,
            )
            raise HTTPException(
                status_code=500,
                detail="Image upload failed. Please try again.",
            ) from error

        except BaseException as error:
            if not committed:
                try:
                    await db.rollback()
                except Exception:
                    logger.exception(
                        "Database rollback failed after upload error for project_id=%s storage_uuid=%s",
                        project.id,
                        storage_uuid,
                    )

                should_cleanup = True
                if commit_attempted and not isinstance(error, (IntegrityError, DataError)):
                    commit_outcome = await verify_upload_committed(project_file_id)
                    if commit_outcome is False:
                        should_cleanup = True
                    elif commit_outcome is True:
                        should_cleanup = False
                        logger.warning(
                            "Upload commit succeeded despite exception; preserving artifact "
                            "for project_id=%s project_file_id=%s",
                            project.id,
                            project_file_id,
                        )
                    else:
                        should_cleanup = False
                        logger.error(
                            "Ambiguous upload commit outcome; preserving artifact for reconciliation "
                            "for project_id=%s project_file_id=%s",
                            project.id,
                            project_file_id,
                        )

                if should_cleanup:
                    cleanup_upload_artifacts(saved_path, source_created=source_created)

            if isinstance(error, HTTPException):
                raise
            if not isinstance(error, Exception):
                raise

            logger.exception(
                "Image upload enqueue failed for project_id=%s storage_uuid=%s",
                project.id,
                storage_uuid,
            )
            raise HTTPException(
                status_code=500,
                detail="Image upload failed. Please try again.",
            ) from error
    finally:
        if not decode_entered.is_set() or decode_done.is_set():
            upload_admission.release()
