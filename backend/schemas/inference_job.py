from datetime import datetime
import uuid

from pydantic import BaseModel, ConfigDict

from backend.models.inference_job import InferenceJobStatus


class ImageDimensionsResponse(BaseModel):
    width: int
    height: int


class UploadAcceptedResponse(BaseModel):
    status: str = "accepted"
    project_id: uuid.UUID
    image_id: uuid.UUID
    inspection_id: uuid.UUID
    job_id: uuid.UUID
    job_status: InferenceJobStatus
    processing_version: str
    prompt_profile: str
    saved_filename: str
    original_filename: str
    uploaded_at: datetime
    zone_id: uuid.UUID | None = None
    zone_name: str | None = None
    notes: str | None = None
    image_dimensions: ImageDimensionsResponse
    idempotent_replay: bool = False


class InferenceJobArtifactsResponse(BaseModel):
    original_url: str
    annotated_url: str | None = None
    overlay_url: str | None = None
    analysis_url: str | None = None


class InferenceJobStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    project_id: uuid.UUID
    job_id: uuid.UUID
    image_id: uuid.UUID
    status: InferenceJobStatus
    prompt_profile: str
    processing_version: str
    attempts: int
    max_attempts: int
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error_code: str | None = None
    artifacts: InferenceJobArtifactsResponse | None = None
