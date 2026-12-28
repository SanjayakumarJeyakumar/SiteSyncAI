"""Database operations for durable PostgreSQL-backed BIM processing jobs.

Keeps transactions short and never holds a DB transaction open during IFC parsing.
Every worker-owned mutation fences on ``id``, ``status='processing'``, ``worker_id``,
``attempts``, and database-time lease validity via SQL ``func.now()``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.bim import (
    BIMElement,
    BIMModelVersion,
    BIMProcessingJob,
    BIMProcessingJobStatus,
    BIMStorey,
)
from backend.services.ifc_processing_service import ExtractedModelMetadata

logger = logging.getLogger(__name__)


async def get_database_now(session: AsyncSession) -> datetime:
    """Return the database server's current UTC-aware timestamp."""
    result = await session.execute(select(func.now()))
    db_now = result.scalar_one()
    if db_now.tzinfo is None:
        return db_now.replace(tzinfo=timezone.utc)
    return db_now


async def claim_next_bim_job(
    session: AsyncSession,
    *,
    worker_id: str,
    lease_seconds: int = 300,
) -> BIMProcessingJob | None:
    """Atomically claim the oldest queued BIM job using ``FOR UPDATE SKIP LOCKED``."""
    stmt = (
        select(BIMProcessingJob)
        .where(
            BIMProcessingJob.status == BIMProcessingJobStatus.QUEUED,
            BIMProcessingJob.attempts < BIMProcessingJob.max_attempts,
        )
        .order_by(BIMProcessingJob.created_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None

    db_now = await get_database_now(session)
    job.transition_to(
        BIMProcessingJobStatus.PROCESSING,
        worker_id=worker_id,
        lease_expires_at=db_now + timedelta(seconds=lease_seconds),
        at=db_now,
    )
    await session.commit()
    await session.refresh(job)
    return job


async def renew_bim_job_lease(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    claimed_attempts: int,
    lease_seconds: int = 300,
) -> datetime | None:
    """Extend a job's lease if still owned by ``worker_id`` and unexpired."""
    stmt = (
        select(BIMProcessingJob)
        .where(
            BIMProcessingJob.id == job_id,
            BIMProcessingJob.status == BIMProcessingJobStatus.PROCESSING,
            BIMProcessingJob.worker_id == worker_id,
            BIMProcessingJob.attempts == claimed_attempts,
            BIMProcessingJob.lease_expires_at.is_not(None),
            BIMProcessingJob.lease_expires_at > func.now(),
        )
        .with_for_update()
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None

    db_now = await get_database_now(session)
    new_lease = db_now + timedelta(seconds=lease_seconds)
    job.heartbeat_at = db_now
    job.lease_expires_at = new_lease
    job.updated_at = db_now
    await session.commit()
    return new_lease


async def recover_stale_bim_jobs(
    session: AsyncSession,
    *,
    limit: int = 50,
) -> dict[str, int]:
    """Requeue or permanently fail ``processing`` BIM jobs with expired leases."""
    stmt = (
        select(BIMProcessingJob)
        .where(
            BIMProcessingJob.status == BIMProcessingJobStatus.PROCESSING,
            BIMProcessingJob.lease_expires_at.is_not(None),
            BIMProcessingJob.lease_expires_at < func.now(),
        )
        .order_by(BIMProcessingJob.lease_expires_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    stale_jobs = (await session.execute(stmt)).scalars().all()
    if not stale_jobs:
        await session.rollback()
        return {"requeued": 0, "failed": 0}

    db_now = await get_database_now(session)
    requeued = 0
    failed = 0
    for job in stale_jobs:
        if job.attempts < job.max_attempts:
            job.transition_to(
                BIMProcessingJobStatus.QUEUED,
                error_code="LEASE_EXPIRED",
                at=db_now,
            )
            requeued += 1
        else:
            job.transition_to(
                BIMProcessingJobStatus.FAILED,
                error_code="LEASE_EXPIRED_MAX_ATTEMPTS",
                at=db_now,
            )
            failed += 1

    await session.commit()
    logger.info("Recovered stale BIM jobs: requeued=%d failed=%d", requeued, failed)
    return {"requeued": requeued, "failed": failed}


async def mark_bim_job_failed_or_retry(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    claimed_attempts: int,
    error_code: str,
    retryable: bool,
) -> BIMProcessingJobStatus | None:
    """Fenced failure handler that retries if allowed or marks the job FAILED."""
    stmt = (
        select(BIMProcessingJob)
        .where(
            BIMProcessingJob.id == job_id,
            BIMProcessingJob.status == BIMProcessingJobStatus.PROCESSING,
            BIMProcessingJob.worker_id == worker_id,
            BIMProcessingJob.attempts == claimed_attempts,
        )
        .with_for_update()
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None

    db_now = await get_database_now(session)
    target = (
        BIMProcessingJobStatus.QUEUED
        if retryable and job.attempts < job.max_attempts
        else BIMProcessingJobStatus.FAILED
    )
    job.transition_to(target, error_code=error_code, at=db_now)
    await session.commit()
    return target


async def persist_and_finalize_bim_job(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    claimed_attempts: int,
    extracted: ExtractedModelMetadata,
    batch_size: int = 500,
    geometry_status: str | None = None,
    geometry_metadata: dict[str, Any] | None = None,
    promote_artifacts_fn: Callable[[], None] | None = None,
) -> bool:
    """Idempotently replace version metadata and atomically commit job SUCCEEDED."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    stmt = (
        select(BIMProcessingJob)
        .where(
            BIMProcessingJob.id == job_id,
            BIMProcessingJob.status == BIMProcessingJobStatus.PROCESSING,
            BIMProcessingJob.worker_id == worker_id,
            BIMProcessingJob.attempts == claimed_attempts,
            BIMProcessingJob.lease_expires_at.is_not(None),
            BIMProcessingJob.lease_expires_at > func.now(),
        )
        .with_for_update()
    )
    job = (await session.execute(stmt)).scalar_one_or_none()
    if job is None:
        await session.rollback()
        logger.warning(
            "Refusing to finalize BIM job_id=%s attempt=%d worker=%s: lease expired or ownership lost",
            job_id,
            claimed_attempts,
            worker_id,
        )
        return False

    version = await session.get(BIMModelVersion, job.bim_model_version_id)
    if version is None:
        await session.rollback()
        raise RuntimeError(f"BIMModelVersion {job.bim_model_version_id} not found")

    db_now = await get_database_now(session)

    # Idempotent replace scoped strictly to this bim_model_version_id.
    await session.execute(
        delete(BIMElement).where(BIMElement.bim_model_version_id == version.id)
    )
    await session.execute(
        delete(BIMStorey).where(BIMStorey.bim_model_version_id == version.id)
    )
    await session.flush()

    storey_id_by_gid: dict[str, UUID] = {}
    for st in extracted.storeys:
        row = BIMStorey(
            bim_model_version_id=version.id,
            global_id=st.global_id,
            name=st.name,
            elevation=st.elevation,
            sort_order=st.sort_order,
        )
        session.add(row)
        await session.flush()
        storey_id_by_gid[st.global_id] = row.id

    elements = extracted.elements
    for start in range(0, len(elements), batch_size):
        chunk = elements[start : start + batch_size]
        session.add_all(
            [
                BIMElement(
                    bim_model_version_id=version.id,
                    storey_id=(
                        storey_id_by_gid.get(el.storey_global_id)
                        if el.storey_global_id is not None
                        else None
                    ),
                    global_id=el.global_id,
                    ifc_class=el.ifc_class,
                    name=el.name,
                    tag=el.tag,
                    has_geometry=el.has_geometry,
                    bbox_json=el.bbox_json,
                    properties_json=el.properties_json,
                    quantities_json=el.quantities_json,
                )
                for el in chunk
            ]
        )
        await session.flush()

    metadata_payload: dict[str, Any] = {
        "project_global_id": extracted.project.project_global_id,
        "project_name": extracted.project.project_name,
        "description": extracted.project.description,
        "phase": extracted.project.phase,
        "length_unit_scale": extracted.project.length_unit_scale,
        "site_names": list(extracted.project.site_names),
        "building_names": list(extracted.project.building_names),
        "elements_with_geometry": extracted.elements_with_geometry,
        "class_counts": extracted.class_counts,
        "warnings": list(extracted.warnings),
        "duplicate_global_ids": list(extracted.duplicate_global_ids),
        "parse_duration_ms": extracted.parse_duration_ms,
    }
    if geometry_metadata:
        metadata_payload.update(geometry_metadata)
    version.ifc_schema = extracted.project.schema
    version.element_count = extracted.element_count
    version.storey_count = extracted.storey_count
    if geometry_status is not None:
        version.geometry_status = geometry_status
    version.metadata_json = metadata_payload
    version.processed_at = db_now

    if promote_artifacts_fn is not None:
        promote_artifacts_fn()

    job.transition_to(BIMProcessingJobStatus.SUCCEEDED, at=db_now)
    await session.commit()
    return True
