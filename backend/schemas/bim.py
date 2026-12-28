from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from backend.models.bim import BIMProcessingJobStatus


class BIMModelResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    project_id: UUID
    name: str
    description: str | None = None
    created_by: UUID | None = None
    created_at: datetime
    updated_at: datetime


class BIMModelVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    bim_model_id: UUID
    version_number: int
    ifc_schema: str | None = None
    sha256: str
    is_active: bool
    element_count: int
    storey_count: int
    geometry_status: str
    has_geometry: bool = False
    metadata_json: dict[str, Any] | None = None
    created_at: datetime
    processed_at: datetime | None = None


class BIMProcessingJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    project_id: UUID
    bim_model_version_id: UUID
    status: BIMProcessingJobStatus
    attempts: int
    max_attempts: int
    error_code: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime


class BIMUploadResponse(BaseModel):
    model_id: UUID
    version_id: UUID
    job_id: UUID
    version_number: int
    sha256: str
    status: BIMProcessingJobStatus


class BIMStoreyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    bim_model_version_id: UUID
    global_id: str
    name: str | None = None
    elevation: float | None = None
    sort_order: int


class BIMElementSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    bim_model_version_id: UUID
    storey_id: UUID | None = None
    global_id: str
    ifc_class: str
    name: str | None = None
    tag: str | None = None
    has_geometry: bool


class BIMElementDetailResponse(BIMElementSummaryResponse):
    bbox_json: dict[str, Any] | None = None
    properties_json: dict[str, Any] | None = None
    quantities_json: dict[str, Any] | None = None
    created_at: datetime


class PaginatedBIMElementsResponse(BaseModel):
    items: list[BIMElementSummaryResponse]
    total: int
    limit: int
    offset: int
