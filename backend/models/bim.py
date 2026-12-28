import uuid
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum as SQLAlchemyEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.base import Base


class BIMProcessingJobStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


ALLOWED_BIM_JOB_TRANSITIONS: dict[BIMProcessingJobStatus, frozenset[BIMProcessingJobStatus]] = {
    BIMProcessingJobStatus.QUEUED: frozenset({BIMProcessingJobStatus.PROCESSING}),
    BIMProcessingJobStatus.PROCESSING: frozenset(
        {
            BIMProcessingJobStatus.SUCCEEDED,
            BIMProcessingJobStatus.QUEUED,
            BIMProcessingJobStatus.FAILED,
        }
    ),
    BIMProcessingJobStatus.SUCCEEDED: frozenset(),
    BIMProcessingJobStatus.FAILED: frozenset(),
}


def validate_bim_job_transition(
    current_status: BIMProcessingJobStatus | str,
    next_status: BIMProcessingJobStatus | str,
    *,
    attempts: int | None = None,
    max_attempts: int | None = None,
) -> BIMProcessingJobStatus:
    """Validate a BIM processing job state transition and return the target status."""
    try:
        current = BIMProcessingJobStatus(current_status)
    except ValueError as error:
        raise ValueError(f"Invalid current BIM job status: {current_status!r}") from error

    try:
        target = BIMProcessingJobStatus(next_status)
    except ValueError as error:
        raise ValueError(f"Invalid target BIM job status: {next_status!r}") from error

    if target not in ALLOWED_BIM_JOB_TRANSITIONS[current]:
        raise ValueError(
            f"Invalid BIM job transition: {current.value!r} -> {target.value!r}"
        )

    if (
        current is BIMProcessingJobStatus.PROCESSING
        and target is BIMProcessingJobStatus.QUEUED
        and attempts is not None
        and max_attempts is not None
        and attempts >= max_attempts
    ):
        raise ValueError(
            f"Cannot retry BIM job: attempts ({attempts}) reached max_attempts ({max_attempts})."
        )

    return target


class BIMModel(Base):
    __tablename__ = "bim_models"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    versions: Mapped[list["BIMModelVersion"]] = relationship(
        back_populates="bim_model",
        cascade="all, delete-orphan",
    )


class BIMModelVersion(Base):
    __tablename__ = "bim_model_versions"
    __table_args__ = (
        UniqueConstraint(
            "bim_model_id",
            "version_number",
            name="uq_bim_model_versions_model_version_number",
        ),
        CheckConstraint(
            "version_number >= 1",
            name="ck_bim_model_versions_version_number_positive",
        ),
        CheckConstraint(
            "element_count >= 0",
            name="ck_bim_model_versions_element_count_non_negative",
        ),
        CheckConstraint(
            "storey_count >= 0",
            name="ck_bim_model_versions_storey_count_non_negative",
        ),
        Index(
            "uq_bim_model_versions_active_per_model",
            "bim_model_id",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    bim_model_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bim_models.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    project_file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("project_files.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    ifc_schema: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    element_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    storey_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    geometry_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="pending",
        server_default="pending",
    )
    metadata_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    bim_model: Mapped["BIMModel"] = relationship(back_populates="versions")
    processing_jobs: Mapped[list["BIMProcessingJob"]] = relationship(
        back_populates="bim_model_version",
        cascade="all, delete-orphan",
    )
    storeys: Mapped[list["BIMStorey"]] = relationship(
        back_populates="bim_model_version",
        cascade="all, delete-orphan",
    )
    elements: Mapped[list["BIMElement"]] = relationship(
        back_populates="bim_model_version",
        cascade="all, delete-orphan",
    )


class BIMProcessingJob(Base):
    __tablename__ = "bim_processing_jobs"
    __table_args__ = (
        CheckConstraint(
            "attempts >= 0",
            name="ck_bim_processing_jobs_attempts_non_negative",
        ),
        CheckConstraint(
            "max_attempts >= 1",
            name="ck_bim_processing_jobs_max_attempts_positive",
        ),
        CheckConstraint(
            "attempts <= max_attempts",
            name="ck_bim_processing_jobs_attempts_within_max",
        ),
        Index(
            "ix_bim_processing_jobs_claim_queue",
            "status",
            "created_at",
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            "ix_bim_processing_jobs_stale_lease",
            "status",
            "lease_expires_at",
            postgresql_where=text("status = 'processing'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    bim_model_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bim_model_versions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status: Mapped[BIMProcessingJobStatus] = mapped_column(
        SQLAlchemyEnum(
            BIMProcessingJobStatus,
            name="bim_processing_job_status",
            values_callable=lambda enum: [member.value for member in enum],
        ),
        nullable=False,
        default=BIMProcessingJobStatus.QUEUED,
        server_default=BIMProcessingJobStatus.QUEUED.value,
        index=True,
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3,
        server_default="3",
    )
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    bim_model_version: Mapped["BIMModelVersion"] = relationship(
        back_populates="processing_jobs"
    )

    def transition_to(
        self,
        next_status: BIMProcessingJobStatus | str,
        *,
        worker_id: str | None = None,
        lease_expires_at: datetime | None = None,
        error_code: str | None = None,
        at: datetime | None = None,
    ) -> BIMProcessingJobStatus:
        """Apply a validated state transition in place."""
        timestamp = at if at is not None else datetime.now(timezone.utc)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        target = validate_bim_job_transition(
            self.status,
            next_status,
            attempts=self.attempts,
            max_attempts=self.max_attempts,
        )

        if target is BIMProcessingJobStatus.PROCESSING:
            if self.attempts >= self.max_attempts:
                raise ValueError(
                    f"Cannot start BIM job: attempts ({self.attempts}) reached max_attempts ({self.max_attempts})."
                )
            if not worker_id or not worker_id.strip():
                raise ValueError("worker_id is required when transitioning to 'processing'.")
            if lease_expires_at is None or lease_expires_at.tzinfo is None:
                raise ValueError(
                    "Timezone-aware lease_expires_at is required when transitioning to 'processing'."
                )
            self.attempts += 1
            self.worker_id = worker_id.strip()
            self.lease_expires_at = lease_expires_at
            self.heartbeat_at = timestamp
            if self.started_at is None:
                self.started_at = timestamp
        elif target is BIMProcessingJobStatus.QUEUED:
            self.worker_id = None
            self.lease_expires_at = None
            self.heartbeat_at = None
            self.error_code = error_code
        elif target is BIMProcessingJobStatus.SUCCEEDED:
            self.lease_expires_at = None
            self.completed_at = timestamp
            self.error_code = None
        elif target is BIMProcessingJobStatus.FAILED:
            self.lease_expires_at = None
            self.completed_at = timestamp
            self.error_code = error_code

        self.status = target
        self.updated_at = timestamp
        return target


class BIMStorey(Base):
    __tablename__ = "bim_storeys"
    __table_args__ = (
        UniqueConstraint(
            "bim_model_version_id",
            "global_id",
            name="uq_bim_storeys_version_global_id",
        ),
        CheckConstraint(
            "length(btrim(global_id)) > 0",
            name="ck_bim_storeys_global_id_non_empty",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    bim_model_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bim_model_versions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    global_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    elevation: Mapped[float | None] = mapped_column(Float, nullable=True)
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    bim_model_version: Mapped["BIMModelVersion"] = relationship(
        back_populates="storeys"
    )
    elements: Mapped[list["BIMElement"]] = relationship(
        back_populates="storey",
    )


class BIMElement(Base):
    __tablename__ = "bim_elements"
    __table_args__ = (
        UniqueConstraint(
            "bim_model_version_id",
            "global_id",
            name="uq_bim_elements_version_global_id",
        ),
        CheckConstraint(
            "length(btrim(global_id)) > 0",
            name="ck_bim_elements_global_id_non_empty",
        ),
        Index(
            "ix_bim_elements_version_ifc_class",
            "bim_model_version_id",
            "ifc_class",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    bim_model_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bim_model_versions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    storey_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bim_storeys.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    global_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    ifc_class: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tag: Mapped[str | None] = mapped_column(String(128), nullable=True)
    has_geometry: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    bbox_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    properties_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    quantities_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    bim_model_version: Mapped["BIMModelVersion"] = relationship(
        back_populates="elements"
    )
    storey: Mapped["BIMStorey | None"] = relationship(back_populates="elements")
