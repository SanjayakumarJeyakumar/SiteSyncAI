import uuid
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum as SQLAlchemyEnum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.base import Base


class InferenceJobStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


ALLOWED_JOB_TRANSITIONS: dict[InferenceJobStatus, frozenset[InferenceJobStatus]] = {
    InferenceJobStatus.QUEUED: frozenset({InferenceJobStatus.PROCESSING}),
    InferenceJobStatus.PROCESSING: frozenset(
        {
            InferenceJobStatus.SUCCEEDED,
            InferenceJobStatus.QUEUED,  # recoverable retry when attempts < max_attempts
            InferenceJobStatus.FAILED,  # permanent failure or attempts exhausted
        }
    ),
    InferenceJobStatus.SUCCEEDED: frozenset(),
    InferenceJobStatus.FAILED: frozenset(),
}


def validate_job_transition(
    current_status: InferenceJobStatus | str,
    next_status: InferenceJobStatus | str,
    *,
    attempts: int | None = None,
    max_attempts: int | None = None,
) -> InferenceJobStatus:
    """Validate an inference job state transition and return the target status.

    Raises ValueError on unknown status values, forbidden transitions, or retry
    transitions when ``attempts >= max_attempts``.
    """
    try:
        current = InferenceJobStatus(current_status)
    except ValueError as error:
        raise ValueError(f"Invalid current job status: {current_status!r}") from error

    try:
        target = InferenceJobStatus(next_status)
    except ValueError as error:
        raise ValueError(f"Invalid target job status: {next_status!r}") from error

    if target not in ALLOWED_JOB_TRANSITIONS[current]:
        raise ValueError(
            f"Invalid inference job transition: {current.value!r} -> {target.value!r}"
        )

    if (
        current is InferenceJobStatus.PROCESSING
        and target is InferenceJobStatus.QUEUED
        and attempts is not None
        and max_attempts is not None
        and attempts >= max_attempts
    ):
        raise ValueError(
            f"Cannot retry inference job: attempts ({attempts}) reached max_attempts ({max_attempts})."
        )

    return target


class InferenceJob(Base):
    __tablename__ = "inference_jobs"

    __table_args__ = (
        CheckConstraint(
            "attempts >= 0",
            name="ck_inference_jobs_attempts_non_negative",
        ),
        CheckConstraint(
            "max_attempts >= 1",
            name="ck_inference_jobs_max_attempts_positive",
        ),
        CheckConstraint(
            "attempts <= max_attempts",
            name="ck_inference_jobs_attempts_within_max",
        ),
        UniqueConstraint(
            "project_id",
            "idempotency_key",
            name="uq_inference_jobs_project_id_idempotency_key",
        ),
        Index(
            "ix_inference_jobs_claim_queue",
            "status",
            "created_at",
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            "ix_inference_jobs_stale_lease",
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

    image_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("project_files.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    status: Mapped[InferenceJobStatus] = mapped_column(
        SQLAlchemyEnum(
            InferenceJobStatus,
            name="inference_job_status",
            values_callable=lambda enum: [member.value for member in enum],
        ),
        default=InferenceJobStatus.QUEUED,
        server_default=InferenceJobStatus.QUEUED.value,
        nullable=False,
        index=True,
    )

    prompt_profile: Mapped[str] = mapped_column(
        String(64),
        default="general",
        server_default="general",
        nullable=False,
    )

    processing_version: Mapped[str] = mapped_column(
        String(64),
        default="pipeline_v1",
        server_default="pipeline_v1",
        nullable=False,
    )

    idempotency_key: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
    )

    attempts: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    max_attempts: Mapped[int] = mapped_column(
        Integer,
        default=3,
        server_default="3",
        nullable=False,
    )

    worker_id: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
    )

    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    error_code: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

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

    def transition_to(
        self,
        next_status: InferenceJobStatus | str,
        *,
        worker_id: str | None = None,
        lease_expires_at: datetime | None = None,
        heartbeat_at: datetime | None = None,
        error_code: str | None = None,
        at: datetime | None = None,
    ) -> InferenceJobStatus:
        """Apply a validated state transition and update lifecycle metadata in place.

        All validation runs before any field on ``self`` is mutated so rejected
        transitions never leave the job object partially updated.
        """
        target = validate_job_transition(
            self.status,
            next_status,
            attempts=self.attempts,
            max_attempts=self.max_attempts,
        )

        if at is not None:
            if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
                raise ValueError("at timestamp must be timezone-aware.")
            now = at
        else:
            now = datetime.now(timezone.utc)

        if heartbeat_at is not None:
            if (
                not isinstance(heartbeat_at, datetime)
                or heartbeat_at.tzinfo is None
                or heartbeat_at.utcoffset() is None
            ):
                raise ValueError("heartbeat_at timestamp must be timezone-aware.")

        normalized_worker_id: str | None = None
        if target is InferenceJobStatus.PROCESSING:
            if self.attempts >= self.max_attempts:
                raise ValueError(
                    f"Cannot start processing: attempts ({self.attempts}) reached "
                    f"max_attempts ({self.max_attempts})."
                )
            if not isinstance(worker_id, str) or not worker_id.strip():
                raise ValueError("worker_id must be a non-empty string when entering processing.")
            if (
                not isinstance(lease_expires_at, datetime)
                or lease_expires_at.tzinfo is None
                or lease_expires_at.utcoffset() is None
            ):
                raise ValueError(
                    "lease_expires_at must be a timezone-aware datetime when entering processing."
                )
            normalized_worker_id = worker_id.strip()

        # Commit mutations only after all validation checks pass.
        self.status = target

        if target is InferenceJobStatus.PROCESSING:
            self.attempts += 1
            self.worker_id = normalized_worker_id
            self.lease_expires_at = lease_expires_at
            self.heartbeat_at = heartbeat_at or now
            if self.started_at is None:
                self.started_at = now
            self.error_code = None
        elif target is InferenceJobStatus.QUEUED:
            self.worker_id = None
            self.lease_expires_at = None
            self.heartbeat_at = None
            if error_code is not None:
                self.error_code = error_code
        elif target is InferenceJobStatus.SUCCEEDED:
            self.lease_expires_at = None
            self.completed_at = now
            self.error_code = None
        elif target is InferenceJobStatus.FAILED:
            self.lease_expires_at = None
            self.completed_at = now
            if error_code is not None:
                self.error_code = error_code

        return target
