import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum as SQLAlchemyEnum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.base import Base


class ProgressBaselineStatus(str, Enum):
    DRAFT = "draft"
    APPROVED = "approved"
    SUPERSEDED = "superseded"


class ProgressUnit(str, Enum):
    M3 = "m3"
    M2 = "m2"
    M = "m"
    COUNT = "count"


class QuantitySource(str, Enum):
    QTO_NET_VOLUME = "qto_net_volume"
    QTO_NET_AREA = "qto_net_area"
    QTO_NET_SIDE_AREA = "qto_net_side_area"
    QTO_LENGTH = "qto_length"
    COUNT = "count"
    MANUAL_BOQ = "manual_boq"
    MISSING = "missing"


class ElementOperationalStatus(str, Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    UNVERIFIED = "unverified"


class EvidenceOutcome(str, Enum):
    UNOBSERVED = "unobserved"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    BLOCKED = "blocked"
    VERIFIED_ZERO = "verified_zero"
    VERIFIED_PARTIAL = "verified_partial"
    VERIFIED_COMPLETE = "verified_complete"


class ReviewDecision(str, Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class VerificationMethod(str, Enum):
    MANUAL_FIELD = "manual_field"
    MANUAL_PHOTO = "manual_photo"
    CV_ASSISTED = "cv_assisted"
    HYBRID = "hybrid"


def _pg_enum(enum_cls: type[Enum], name: str) -> SQLAlchemyEnum:
    return SQLAlchemyEnum(
        enum_cls,
        name=name,
        values_callable=lambda e: [member.value for member in e],
    )


class ProgressBaseline(Base):
    __tablename__ = "progress_baselines"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "project_id",
            "bim_model_version_id",
            name="uq_progress_baselines_id_project_version",
        ),
        UniqueConstraint(
            "id",
            "project_id",
            name="uq_progress_baselines_id_project",
        ),
        UniqueConstraint(
            "project_id",
            "bim_model_id",
            "baseline_scope",
            "revision_number",
            name="uq_progress_baselines_scope_revision",
        ),
        CheckConstraint(
            "revision_number >= 1",
            name="ck_progress_baselines_revision_positive",
        ),
        CheckConstraint(
            "length(btrim(baseline_scope)) > 0",
            name="ck_progress_baselines_scope_non_empty",
        ),
        ForeignKeyConstraint(
            ["bim_model_id", "project_id"],
            ["bim_models.id", "bim_models.project_id"],
            name="fk_progress_baselines_model_project",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["bim_model_version_id", "bim_model_id"],
            ["bim_model_versions.id", "bim_model_versions.bim_model_id"],
            name="fk_progress_baselines_version_model",
            ondelete="RESTRICT",
        ),
        Index(
            "uq_progress_baselines_active_approved",
            "project_id",
            "bim_model_id",
            "baseline_scope",
            unique=True,
            postgresql_where=text("status = 'approved'"),
        ),
        Index(
            "ix_progress_baselines_lookup",
            "project_id",
            "bim_model_id",
            "baseline_scope",
            "status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    bim_model_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    bim_model_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    baseline_scope: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="default",
        server_default="default",
    )
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[ProgressBaselineStatus] = mapped_column(
        _pg_enum(ProgressBaselineStatus, "progress_baseline_status"),
        nullable=False,
        default=ProgressBaselineStatus.DRAFT,
        server_default=ProgressBaselineStatus.DRAFT.value,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    work_packages: Mapped[list["WorkPackage"]] = relationship(back_populates="baseline")


class WorkPackage(Base):
    __tablename__ = "work_packages"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "bim_model_version_id",
            "unit",
            name="uq_work_packages_id_version_unit",
        ),
        UniqueConstraint(
            "id",
            "unit",
            name="uq_work_packages_id_unit",
        ),
        UniqueConstraint(
            "id",
            "baseline_id",
            name="uq_work_packages_id_baseline",
        ),
        UniqueConstraint(
            "baseline_id",
            "code",
            name="uq_work_packages_baseline_code",
        ),
        CheckConstraint(
            "weight >= 0 AND weight <= 100",
            name="ck_work_packages_weight_range",
        ),
        ForeignKeyConstraint(
            ["baseline_id", "project_id", "bim_model_version_id"],
            [
                "progress_baselines.id",
                "progress_baselines.project_id",
                "progress_baselines.bim_model_version_id",
            ],
            name="fk_work_packages_baseline_project_version",
            ondelete="RESTRICT",
        ),
        Index("ix_work_packages_baseline_active", "baseline_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    baseline_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    bim_model_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    zone_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("construction_zones.id", ondelete="SET NULL"),
        nullable=True,
    )
    code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    unit: Mapped[ProgressUnit] = mapped_column(_pg_enum(ProgressUnit, "progress_unit"), nullable=False)
    weight: Mapped[Decimal] = mapped_column(Numeric(7, 4), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    is_included_in_rollup: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    baseline: Mapped["ProgressBaseline"] = relationship(back_populates="work_packages")
    elements: Mapped[list["WorkPackageElement"]] = relationship(back_populates="work_package")


class WorkPackageElement(Base):
    __tablename__ = "work_package_elements"
    __table_args__ = (
        UniqueConstraint(
            "work_package_id",
            "bim_element_id",
            name="uq_work_package_elements_package_element",
        ),
        CheckConstraint(
            "conversion_factor IS NULL OR conversion_factor > 0",
            name="ck_work_package_elements_conversion_positive",
        ),
        CheckConstraint(
            "baseline_quantity IS NULL OR baseline_quantity >= 0",
            name="ck_work_package_elements_baseline_qty_non_negative",
        ),
        CheckConstraint(
            "source_quantity IS NULL OR source_quantity >= 0",
            name="ck_work_package_elements_source_qty_non_negative",
        ),
        CheckConstraint(
            "quantity_source <> 'missing' OR (source_quantity IS NULL AND baseline_quantity IS NULL)",
            name="ck_work_package_elements_missing_null_qty",
        ),
        CheckConstraint(
            "quantity_source = 'missing' OR baseline_quantity IS NOT NULL",
            name="ck_work_package_elements_non_missing_requires_qty",
        ),
        ForeignKeyConstraint(
            ["work_package_id", "bim_model_version_id", "unit"],
            ["work_packages.id", "work_packages.bim_model_version_id", "work_packages.unit"],
            name="fk_wpe_package_version_unit",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["bim_element_id", "bim_model_version_id"],
            ["bim_elements.id", "bim_elements.bim_model_version_id"],
            name="fk_wpe_element_version",
            ondelete="RESTRICT",
        ),
        Index("ix_wpe_package_version", "work_package_id", "bim_model_version_id"),
        Index("ix_wpe_bim_element_id", "bim_element_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    work_package_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    bim_model_version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    bim_element_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    source_unit: Mapped[str | None] = mapped_column(String(16), nullable=True)
    conversion_factor: Mapped[Decimal | None] = mapped_column(Numeric(18, 9), nullable=True)
    baseline_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    unit: Mapped[ProgressUnit] = mapped_column(_pg_enum(ProgressUnit, "progress_unit"), nullable=False)
    quantity_source: Mapped[QuantitySource] = mapped_column(
        _pg_enum(QuantitySource, "progress_quantity_source"),
        nullable=False,
    )
    source_property_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    work_package: Mapped["WorkPackage"] = relationship(back_populates="elements")
    progress: Mapped["ElementProgress | None"] = relationship(back_populates="work_package_element", uselist=False)
    evidence_items: Mapped[list["ProgressEvidence"]] = relationship(back_populates="work_package_element")


class ElementProgress(Base):
    __tablename__ = "element_progress"
    __table_args__ = (
        CheckConstraint(
            "last_verified_completion_fraction IS NULL OR (last_verified_completion_fraction >= 0 AND last_verified_completion_fraction <= 1)",
            name="ck_element_progress_fraction_range",
        ),
        CheckConstraint(
            "last_verified_completed_quantity IS NULL OR last_verified_completed_quantity >= 0",
            name="ck_element_progress_completed_qty_non_negative",
        ),
        ForeignKeyConstraint(
            ["last_accepted_evidence_id", "work_package_element_id"],
            ["progress_evidence.id", "progress_evidence.work_package_element_id"],
            name="fk_element_progress_last_accepted_same_wpe",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["last_measurement_evidence_id", "work_package_element_id"],
            ["progress_evidence.id", "progress_evidence.work_package_element_id"],
            name="fk_element_progress_last_measurement_same_wpe",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    work_package_element_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("work_package_elements.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    operational_status: Mapped[ElementOperationalStatus] = mapped_column(
        _pg_enum(ElementOperationalStatus, "element_operational_status"),
        nullable=False,
        default=ElementOperationalStatus.UNVERIFIED,
        server_default=ElementOperationalStatus.UNVERIFIED.value,
    )
    last_verified_completion_fraction: Mapped[Decimal | None] = mapped_column(Numeric(6, 5), nullable=True)
    last_verified_completed_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    last_accepted_evidence_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    last_measurement_evidence_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    work_package_element: Mapped["WorkPackageElement"] = relationship(back_populates="progress")


class ProgressEvidence(Base):
    __tablename__ = "progress_evidence"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "work_package_element_id",
            name="uq_progress_evidence_id_wpe",
        ),
        UniqueConstraint(
            "work_package_element_id",
            "dedupe_key",
            name="uq_progress_evidence_wpe_dedupe_key",
        ),
        CheckConstraint(
            "observed_fraction IS NULL OR (observed_fraction >= 0 AND observed_fraction <= 1)",
            name="ck_progress_evidence_fraction_range",
        ),
        CheckConstraint(
            "cv_confidence IS NULL OR (cv_confidence >= 0 AND cv_confidence <= 1)",
            name="ck_progress_evidence_cv_confidence_range",
        ),
        CheckConstraint(
            "supersedes_evidence_id IS NULL OR supersedes_evidence_id <> id",
            name="ck_progress_evidence_no_self_supersede",
        ),
        CheckConstraint(
            "observed_status <> 'verified_zero' OR observed_fraction = 0",
            name="ck_progress_evidence_verified_zero_fraction",
        ),
        CheckConstraint(
            "observed_status <> 'verified_complete' OR observed_fraction = 1",
            name="ck_progress_evidence_verified_complete_fraction",
        ),
        CheckConstraint(
            "observed_status <> 'verified_partial' OR (observed_fraction > 0 AND observed_fraction < 1)",
            name="ck_progress_evidence_verified_partial_fraction",
        ),
        CheckConstraint(
            "observed_status NOT IN ('blocked', 'insufficient_evidence', 'unobserved') OR observed_fraction IS NULL",
            name="ck_progress_evidence_non_measurement_null_fraction",
        ),
        ForeignKeyConstraint(
            ["supersedes_evidence_id", "work_package_element_id"],
            ["progress_evidence.id", "progress_evidence.work_package_element_id"],
            name="fk_progress_evidence_supersedes_same_wpe",
            ondelete="RESTRICT",
        ),
        Index("ix_progress_evidence_wpe_observed", "work_package_element_id", "observed_at"),
        Index("ix_progress_evidence_inspection_id", "inspection_id"),
        Index("ix_progress_evidence_project_file_id", "project_file_id"),
        Index("ix_progress_evidence_inference_job_id", "inference_job_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    work_package_element_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("work_package_elements.id", ondelete="RESTRICT"),
        nullable=False,
    )
    inspection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inspections.id", ondelete="RESTRICT"),
        nullable=True,
    )
    project_file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("project_files.id", ondelete="RESTRICT"),
        nullable=True,
    )
    inference_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inference_jobs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    cv_object_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cv_label: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cv_confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), nullable=True)
    observed_status: Mapped[EvidenceOutcome] = mapped_column(
        _pg_enum(EvidenceOutcome, "progress_evidence_outcome"),
        nullable=False,
    )
    observed_fraction: Mapped[Decimal | None] = mapped_column(Numeric(6, 5), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    supersedes_evidence_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    work_package_element: Mapped["WorkPackageElement"] = relationship(back_populates="evidence_items")
    reviews: Mapped[list["ProgressEvidenceReview"]] = relationship(back_populates="evidence")


class ProgressEvidenceReview(Base):
    __tablename__ = "progress_evidence_reviews"
    __table_args__ = (
        UniqueConstraint(
            "evidence_id",
            "review_seq",
            name="uq_progress_evidence_reviews_evidence_seq",
        ),
        CheckConstraint(
            "review_seq >= 1",
            name="ck_progress_evidence_reviews_seq_positive",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    evidence_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("progress_evidence.id", ondelete="RESTRICT"),
        nullable=False,
    )
    review_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    decision: Mapped[ReviewDecision] = mapped_column(
        _pg_enum(ReviewDecision, "progress_review_decision"),
        nullable=False,
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_method: Mapped[VerificationMethod] = mapped_column(
        _pg_enum(VerificationMethod, "progress_verification_method"),
        nullable=False,
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    evidence: Mapped["ProgressEvidence"] = relationship(back_populates="reviews")


class ProgressSnapshot(Base):
    __tablename__ = "progress_snapshots"
    __table_args__ = (
        CheckConstraint(
            "actual_pct >= 0 AND actual_pct <= 100",
            name="ck_progress_snapshots_actual_pct_range",
        ),
        CheckConstraint(
            "coverage_pct >= 0 AND coverage_pct <= 100",
            name="ck_progress_snapshots_coverage_pct_range",
        ),
        CheckConstraint(
            "baseline_quantity IS NULL OR baseline_quantity >= 0",
            name="ck_progress_snapshots_baseline_qty_non_negative",
        ),
        CheckConstraint(
            "verified_quantity IS NULL OR verified_quantity >= 0",
            name="ck_progress_snapshots_verified_qty_non_negative",
        ),
        CheckConstraint(
            "unverified_quantity IS NULL OR unverified_quantity >= 0",
            name="ck_progress_snapshots_unverified_qty_non_negative",
        ),
        ForeignKeyConstraint(
            ["baseline_id", "project_id"],
            ["progress_baselines.id", "progress_baselines.project_id"],
            name="fk_progress_snapshots_baseline_project",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["work_package_id", "baseline_id"],
            ["work_packages.id", "work_packages.baseline_id"],
            name="fk_progress_snapshots_package_baseline",
            ondelete="RESTRICT",
        ),
        Index(
            "uq_progress_snapshots_baseline_date",
            "baseline_id",
            "snapshot_date",
            unique=True,
            postgresql_where=text("work_package_id IS NULL"),
        ),
        Index(
            "uq_progress_snapshots_package_date",
            "baseline_id",
            "work_package_id",
            "snapshot_date",
            unique=True,
            postgresql_where=text("work_package_id IS NOT NULL"),
        ),
        Index(
            "ix_progress_snapshots_project_baseline_time",
            "project_id",
            "baseline_id",
            "snapshot_date",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    baseline_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )
    work_package_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False)
    actual_pct: Mapped[Decimal] = mapped_column(Numeric(7, 4), nullable=False)
    coverage_pct: Mapped[Decimal] = mapped_column(Numeric(7, 4), nullable=False)
    baseline_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    verified_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    unverified_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6), nullable=True)
    calculation_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
