
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


# --------------------------------------------------
# PROJECT CREATION REQUEST
# --------------------------------------------------

class ProjectCreate(BaseModel):
    project_name: str = Field(
        min_length=1,
        max_length=255,
    )

    description: str | None = None

    location: str | None = Field(
        default=None,
        max_length=500,
    )

    @field_validator("project_name")
    @classmethod
    def validate_project_name(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Project name cannot be empty.")

        return value


# --------------------------------------------------
# PROJECT UPDATE REQUEST
# --------------------------------------------------

class ProjectUpdate(BaseModel):
    project_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
    )

    description: str | None = None

    location: str | None = Field(
        default=None,
        max_length=500,
    )

    @field_validator("project_name")
    @classmethod
    def validate_project_name(
        cls,
        value: str | None,
    ) -> str | None:
        if value is None:
            return value

        value = value.strip()

        if not value:
            raise ValueError("Project name cannot be empty.")

        return value


# --------------------------------------------------
# PROJECT RESPONSE
# --------------------------------------------------

class ProjectResponse(BaseModel):
    id: uuid.UUID
    project_name: str
    description: str | None
    location: str | None
    owner_id: uuid.UUID
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
