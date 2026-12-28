"""SQLAlchemy models for Stage 2A Document Intelligence foundation.

Keeps ``ProjectFile`` as the single canonical uploaded-file entity (no duplicate
storage paths, MIME types, or file sizes). Uses composite foreign keys for strict
project isolation, ``ON DELETE RESTRICT`` for audit history preservation, soft
archival on ``Document``, monotonic ``generation``/``published_generation`` fencing
for stale-worker protection, and a PostgreSQL ``simple`` generated ``TSVECTOR``
column for lexical keyword search.
"""

from __future__ import annotations
import uuid
from datetime import datetime, timezone
from enum import Enum
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Enum as SQLAlchemyEnum,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from backend.database.base import Base


class DocumentCategory(str, Enum):
    BOQ = "boq"
    SPECIFICATION = "specification"
    CONTRACT = "contract"
    PURCHASE_ORDER = "purchase_order"
    DELIVERY_NOTE = "delivery_note"
    INSPECTION_REPORT = "inspection_report"
    DRAWING = "drawing"
    METHOD_STATEMENT = "method_statement"
    SAFETY = "safety"
    OTHER = "other"


class DocumentVersionStatus(str, Enum):
    PENDING = "pending"
    READY = "ready"
    PARTIAL = "partial"
    FAILED = "failed"


class DocumentProcessingJobStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class DocumentUnitType(str, Enum):
    PDF_PAGE = "pdf_page"
    IMAGE_PAGE = "image_page"
    SPREADSHEET_SHEET = "spreadsheet_sheet"
    DOCX_SECTION = "docx_section"
    OTHER = "other"


class DocumentExtractionMethod(str, Enum):
    DIGITAL_TEXT = "digital_text"
    OCR = "ocr"
    HYBRID = "hybrid"
    SPREADSHEET = "spreadsheet"
    DOCX = "docx"
    IMAGE = "image"


ALLOWED_DOCUMENT_JOB_TRANSITIONS: dict[
    DocumentProcessingJobStatus, frozenset[DocumentProcessingJobStatus]
] = {
    DocumentProcessingJobStatus.QUEUED: frozenset({DocumentProcessingJobStatus.PROCESSING}),
    DocumentProcessingJobStatus.PROCESSING: frozenset(
        {
            DocumentProcessingJobStatus.SUCCEEDED,
            DocumentProcessingJobStatus.QUEUED,
            DocumentProcessingJobStatus.FAILED,
        }
    ),
    DocumentProcessingJobStatus.SUCCEEDED: frozenset(),
    DocumentProcessingJobStatus.FAILED: frozenset(),
}


def validate_document_job_transition(
    current_status: DocumentProcessingJobStatus | str,
    next_status: DocumentProcessingJobStatus | str,
    *,
    attempts: int | None = None,
    max_attempts: int | None = None,
) -> DocumentProcessingJobStatus:
    """Validate a document processing job state transition."""
    try:
        current = DocumentProcessingJobStatus(current_status)
    except ValueError as error:
        raise ValueError(f"Invalid current document job status: {current_status!r}") from error

    try:
        target = DocumentProcessingJobStatus(next_status)
    except ValueError as error:
        raise ValueError(f"Invalid target document job status: {next_status!r}") from error

    if target not in ALLOWED_DOCUMENT_JOB_TRANSITIONS[current]:
        raise ValueError(
            f"Invalid document job transition: {current.value!r} -> {target.value!r}"
        )

    if (
        current is DocumentProcessingJobStatus.PROCESSING
        and target is DocumentProcessingJobStatus.QUEUED
        and attempts is not None
        and max_attempts is not None
        and attempts >= max_attempts
    ):
        raise ValueError(
            f"Cannot retry document job: attempts ({attempts}) reached max_attempts ({max_attempts})."
        )

    return target


def _pg_enum(enum_cls: type[Enum], name: str) -> SQLAlchemyEnum:
    return SQLAlchemyEnum(
        enum_cls,
        name=name,
        values_callable=lambda enum: [member.value for member in enum],
    )


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("id", "project_id", name="uq_documents_id_project"),
        CheckConstraint("length(btrim(title)) > 0", name="ck_documents_title_non_empty"),
        CheckConstraint(
            "is_archived = false OR archived_at IS NOT NULL",
            name="ck_documents_archived_has_timestamp",
        ),
        Index(
            "ix_documents_project_category_archived",
            "project_id",
            "category",
            "is_archived",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[DocumentCategory] = mapped_column(
        _pg_enum(DocumentCategory, "document_category"),
        nullable=False,
        default=DocumentCategory.OTHER,
        server_default=DocumentCategory.OTHER.value,
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_archived: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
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

    versions: Mapped[list["DocumentVersion"]] = relationship(back_populates="document")


class DocumentVersion(Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("id", "project_id", name="uq_document_versions_id_project"),
        UniqueConstraint(
            "id",
            "document_id",
            "project_id",
            name="uq_document_versions_id_doc_project",
        ),
        UniqueConstraint(
            "document_id",
            "version_number",
            name="uq_document_versions_doc_version_number",
        ),
        CheckConstraint("version_number >= 1", name="ck_document_versions_version_positive"),
        CheckConstraint("unit_count >= 0", name="ck_document_versions_unit_count_non_negative"),
        CheckConstraint(
            "published_generation >= 0",
            name="ck_document_versions_published_generation_non_negative",
        ),
        CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_document_versions_sha256_hex64",
        ),
        ForeignKeyConstraint(
            ["document_id", "project_id"],
            ["documents.id", "documents.project_id"],
            name="fk_document_versions_document_project",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["project_file_id", "project_id"],
            ["project_files.id", "project_files.project_id"],
            name="fk_document_versions_file_project",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["latest_job_id", "id"],
            ["document_processing_jobs.id", "document_processing_jobs.document_version_id"],
            name="fk_document_versions_latest_job_same_version",
            ondelete="RESTRICT",
            use_alter=True,
        ),
        Index(
            "uq_document_versions_active_per_doc",
            "document_id",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
        Index("ix_document_versions_project_sha256", "project_id", "sha256"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_file_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    unit_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    processing_status: Mapped[DocumentVersionStatus] = mapped_column(
        _pg_enum(DocumentVersionStatus, "document_version_status"),
        nullable=False,
        default=DocumentVersionStatus.PENDING,
        server_default=DocumentVersionStatus.PENDING.value,
    )
    published_generation: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    latest_job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    document: Mapped["Document"] = relationship(back_populates="versions")
    processing_jobs: Mapped[list["DocumentProcessingJob"]] = relationship(
        back_populates="document_version",
        foreign_keys="DocumentProcessingJob.document_version_id",
    )
    pages: Mapped[list["DocumentPage"]] = relationship(back_populates="document_version")


class DocumentProcessingJob(Base):
    __tablename__ = "document_processing_jobs"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "document_version_id",
            name="uq_document_processing_jobs_id_version",
        ),
        UniqueConstraint(
            "id",
            "document_version_id",
            "generation",
            name="uq_document_processing_jobs_id_version_generation",
        ),
        UniqueConstraint(
            "document_version_id",
            "generation",
            name="uq_document_processing_jobs_version_generation",
        ),
        UniqueConstraint(
            "project_id",
            "idempotency_key",
            name="uq_document_processing_jobs_project_idempotency",
        ),
        CheckConstraint("generation >= 1", name="ck_doc_jobs_generation_positive"),
        CheckConstraint("attempts >= 0", name="ck_doc_jobs_attempts_non_negative"),
        CheckConstraint("max_attempts >= 1", name="ck_doc_jobs_max_attempts_positive"),
        CheckConstraint("attempts <= max_attempts", name="ck_doc_jobs_attempts_within_max"),
        ForeignKeyConstraint(
            ["document_version_id", "project_id"],
            ["document_versions.id", "document_versions.project_id"],
            name="fk_document_processing_jobs_version_project",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_doc_jobs_claim_queue",
            "status",
            "created_at",
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            "ix_doc_jobs_stale_lease",
            "status",
            "lease_expires_at",
            postgresql_where=text("status = 'processing'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    document_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[DocumentProcessingJobStatus] = mapped_column(
        _pg_enum(DocumentProcessingJobStatus, "document_job_status"),
        nullable=False,
        default=DocumentProcessingJobStatus.QUEUED,
        server_default=DocumentProcessingJobStatus.QUEUED.value,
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
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    document_version: Mapped["DocumentVersion"] = relationship(
        back_populates="processing_jobs",
        foreign_keys=[document_version_id],
    )

    def transition_to(
        self,
        next_status: DocumentProcessingJobStatus | str,
        *,
        worker_id: str | None = None,
        lease_expires_at: datetime | None = None,
        error_code: str | None = None,
        at: datetime | None = None,
    ) -> DocumentProcessingJobStatus:
        """Apply a validated state transition in place."""
        timestamp = at if at is not None else datetime.now(timezone.utc)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        target = validate_document_job_transition(
            self.status,
            next_status,
            attempts=self.attempts,
            max_attempts=self.max_attempts,
        )

        if target is DocumentProcessingJobStatus.PROCESSING:
            if self.attempts >= self.max_attempts:
                raise ValueError(
                    f"Cannot start document job: attempts ({self.attempts}) reached max_attempts ({self.max_attempts})."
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
        elif target is DocumentProcessingJobStatus.QUEUED:
            self.worker_id = None
            self.lease_expires_at = None
            self.heartbeat_at = None
            self.error_code = error_code
        elif target is DocumentProcessingJobStatus.SUCCEEDED:
            self.lease_expires_at = None
            self.completed_at = timestamp
            self.error_code = None
        elif target is DocumentProcessingJobStatus.FAILED:
            self.lease_expires_at = None
            self.completed_at = timestamp
            self.error_code = error_code

        self.status = target
        self.updated_at = timestamp
        return target


class DocumentPage(Base):
    __tablename__ = "document_pages"
    __table_args__ = (
        UniqueConstraint(
            "document_version_id",
            "unit_type",
            "unit_index",
            name="uq_document_pages_version_unit",
        ),
        CheckConstraint("unit_index >= 1", name="ck_document_pages_unit_index_positive"),
        CheckConstraint(
            "extraction_confidence IS NULL OR (extraction_confidence >= 0 AND extraction_confidence <= 1)",
            name="ck_document_pages_confidence_range",
        ),
        Index("ix_document_pages_search_tsv", "search_tsv", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("document_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    unit_type: Mapped[DocumentUnitType] = mapped_column(
        _pg_enum(DocumentUnitType, "document_unit_type"),
        nullable=False,
    )
    unit_index: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    extraction_method: Mapped[DocumentExtractionMethod] = mapped_column(
        _pg_enum(DocumentExtractionMethod, "document_extraction_method"),
        nullable=False,
    )
    extraction_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    tables_json: Mapped[dict | list | None] = mapped_column(JSONB, nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    search_tsv: Mapped[str | None] = mapped_column(
        TSVECTOR,
        Computed(
            "setweight(to_tsvector('simple', coalesce(unit_label, '')), 'A') || "
            "setweight(to_tsvector('simple', coalesce(raw_text, '')), 'B')",
            persisted=True,
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    document_version: Mapped["DocumentVersion"] = relationship(back_populates="pages")
