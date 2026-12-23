import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, field_validator


class InspectionCreate(BaseModel):
    image_id: uuid.UUID
    zone_id: uuid.UUID | None = None
    notes: str | None = None

    @field_validator("notes")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class InspectionResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    image_id: uuid.UUID
    zone_id: uuid.UUID | None
    zone_name: str | None
    notes: str | None
    inspected_at: datetime
    original_filename: str
    file_size: int
    latitude: float | None
    longitude: float | None

    model_config = ConfigDict(from_attributes=True)
