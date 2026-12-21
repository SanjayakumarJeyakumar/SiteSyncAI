
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4
import asyncio
from sqlalchemy import text
from backend.database.connection import engine, close_database
import torch
from fastapi import FastAPI, File, HTTPException, UploadFile
from PIL import Image, UnidentifiedImageError
from backend.api.routes.projects import router as projects_router
from backend.services.construction_vision_pipeline import (
    ConstructionVisionPipeline,
)


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[1]

UPLOAD_DIR = PROJECT_ROOT / "storage" / "uploads"
PROCESSED_DIR = PROJECT_ROOT / "storage" / "processed"

MAX_UPLOAD_SIZE = 15 * 1024 * 1024  # 15 MB

ALLOWED_FORMATS = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
}


# --------------------------------------------------
# APPLICATION LIFECYCLE
# --------------------------------------------------

pipeline = None
inference_lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pipeline

    # Verify the actual runtime event loop.
    loop = asyncio.get_running_loop()
    print("Runtime event loop:", type(loop).__name__)

    # Create storage directories.
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)

    # Verify PostgreSQL connection.
    print("Connecting to PostgreSQL...")

    async with engine.connect() as connection:
        result = await connection.execute(text("SELECT 1"))
        print("PostgreSQL connection:", result.scalar_one())

    print("PostgreSQL connected successfully.")

    # Initialize AI models.
    print("Initializing SiteSync AI...")

    pipeline = ConstructionVisionPipeline()
    pipeline.load_models()

    print("SiteSync AI is ready.")

    yield

    # Application shutdown.
    print("Shutting down SiteSync AI...")

    await close_database()

    print("PostgreSQL connection pool closed.")


# --------------------------------------------------
# FASTAPI APPLICATION
# --------------------------------------------------

app = FastAPI(
    title="SiteSync AI",
    description="AI-powered Construction Monitoring Platform",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(projects_router)
# --------------------------------------------------
# ROOT ENDPOINT
# --------------------------------------------------

@app.get("/")
def root():
    return {
        "application": "SiteSync AI",
        "message": "Construction Monitoring API is running",
    }


# --------------------------------------------------
# HEALTH ENDPOINT
# --------------------------------------------------

@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "gpu_available": torch.cuda.is_available(),
        "gpu_name": (
            torch.cuda.get_device_name(0)
            if torch.cuda.is_available()
            else None
        ),
        "models_loaded": (
            pipeline is not None and pipeline.models_loaded
        ),
    }


# --------------------------------------------------
# IMAGE UPLOAD AND PROCESSING ENDPOINT
# --------------------------------------------------

@app.post("/api/v1/images/upload")
async def upload_construction_image(
    file: UploadFile = File(...),
):
    if pipeline is None or not pipeline.models_loaded:
        raise HTTPException(
            status_code=503,
            detail="AI models are not ready.",
        )

    # Check declared content type.
    if file.content_type not in {
        "image/jpeg",
        "image/png",
        "image/webp",
    }:
        raise HTTPException(
            status_code=415,
            detail="Only JPEG, PNG and WEBP images are supported.",
        )

    image_bytes = await file.read(MAX_UPLOAD_SIZE + 1)
    await file.close()

    if not image_bytes:
        raise HTTPException(
            status_code=400,
            detail="Uploaded file is empty.",
        )

    if len(image_bytes) > MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=413,
            detail="Image exceeds the 15 MB upload limit.",
        )

    # Validate actual image content.
    try:
        from io import BytesIO

        with Image.open(BytesIO(image_bytes)) as image:
            image.verify()

        with Image.open(BytesIO(image_bytes)) as image:
            image_format = image.format

            if image_format not in ALLOWED_FORMATS:
                raise HTTPException(
                    status_code=415,
                    detail="Unsupported image format.",
                )

            image_width, image_height = image.size

            if image_width <= 0 or image_height <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid image dimensions.",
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

    # Generate unique filename.
    image_id = str(uuid4())
    extension = ALLOWED_FORMATS[image_format]

    saved_filename = f"{image_id}{extension}"
    saved_path = UPLOAD_DIR / saved_filename

    try:
        saved_path.write_bytes(image_bytes)

        output_dir = PROCESSED_DIR / image_id

        # Serialize access to the shared SAM2 predictor.
        async with inference_lock:
            result = await asyncio.to_thread(
                pipeline.process_image,
                image_path=str(saved_path),
                output_dir=str(output_dir),
            )

        return {
            "status": "success",
            "image_id": image_id,
            "original_filename": file.filename,
            "saved_filename": saved_filename,
            "image_dimensions": {
                "width": image_width,
                "height": image_height,
            },
            "detection_count": result["detection_count"],
            "segmentation_count": result["segmentation_count"],
            "objects": result["objects"],
            "files": {
                "annotated_image": str(
                    output_dir / "annotated_image.jpg"
                ),
                "results_json": str(
                    output_dir / "results.json"
                ),
            },
        }

    except HTTPException:
        raise

    except Exception as error:
        saved_path.unlink(missing_ok=True)

        raise HTTPException(
            status_code=500,
            detail=f"Image processing failed: {str(error)}",
        ) from error
