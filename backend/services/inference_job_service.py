"""Database operations for durable PostgreSQL-backed inference jobs.

All queries keep transactions short and never hold a transaction open while GPU
inference is running. Every worker-owned operation fences on ``job_id``,
``status='processing'``, ``worker_id``, ``attempts``, and database-time lease
validity via SQL ``func.now()``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Awaitable, Callable
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.construction_zone import ConstructionZone
from backend.models.inference_job import InferenceJob, InferenceJobStatus
from backend.models.inspection import Inspection
from backend.models.project_file import ProjectFile

logger = logging.getLogger(__name__)


async def get_database_now(session: AsyncSession) -> datetime:
    """Return the database server's current UTC-aware timestamp."""
    result = await session.execute(select(func.now()))
    db_now = result.scalar_one()
    if db_now.tzinfo is None:
        return db_now.replace(tzinfo=timezone.utc)
    return db_now


async def get_inference_job(
    session: AsyncSession,
    job_id: UUID,
) -> InferenceJob | None:
    """Load one InferenceJob row by primary key in a short read transaction."""
    result = await session.execute(
        select(InferenceJob).where(InferenceJob.id == job_id)
    )
    return result.scalar_one_or_none()


async def get_project_inference_job(
    session: AsyncSession,
    project_id: UUID,
    job_id: UUID,
) -> tuple[InferenceJob, ProjectFile] | None:
    """Load one InferenceJob scoped strictly to ``project_id`` alongside its ProjectFile."""
    result = await session.execute(
        select(InferenceJob, ProjectFile)
        .join(ProjectFile, ProjectFile.id == InferenceJob.image_id)
        .where(
            InferenceJob.id == job_id,
            InferenceJob.project_id == project_id,
            ProjectFile.project_id == project_id,
        )
    )
    row = result.one_or_none()
    if row is None:
        return None
    return row[0], row[1]


async def get_upload_bundle_by_idempotency_key(
    session: AsyncSession,
    *,
    project_id: UUID,
    idempotency_key: str,
) -> tuple[InferenceJob, ProjectFile, Inspection, ConstructionZone | None] | None:
    """Look up an existing queued/completed upload bundle for project-scoped idempotency."""
    result = await session.execute(
        select(InferenceJob, ProjectFile, Inspection, ConstructionZone)
        .join(ProjectFile, ProjectFile.id == InferenceJob.image_id)
        .join(Inspection, Inspection.image_id == ProjectFile.id)
        .outerjoin(
            ConstructionZone,
            ConstructionZone.id == Inspection.zone_id,
        )
        .where(
            InferenceJob.project_id == project_id,
            InferenceJob.idempotency_key == idempotency_key,
            ProjectFile.project_id == project_id,
            Inspection.project_id == project_id,
        )
    )
    row = result.one_or_none()
    if row is None:
        return None
    return row[0], row[1], row[2], row[3]


async def recover_stale_jobs(
    session: AsyncSession,
    *,
    limit: int = 50,
) -> dict[str, int]:
    """Requeue or fail abandoned processing jobs whose DB lease has expired.

    Uses ``func.now()`` directly in SQL and ``FOR UPDATE SKIP LOCKED`` so
    recovery never contends with another worker or claim operation.
    """
    stmt = (
        select(InferenceJob)
        .where(
            InferenceJob.status == InferenceJobStatus.PROCESSING,
            InferenceJob.lease_expires_at.is_not(None),
            InferenceJob.lease_expires_at < func.now(),
        )
        .order_by(InferenceJob.lease_expires_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await session.execute(stmt)
    stale_jobs = list(result.scalars().all())

    if not stale_jobs:
        await session.rollback()
        return {"requeued": 0, "failed": 0}

    db_now = await get_database_now(session)
    requeued = 0
    failed = 0

    for job in stale_jobs:
        if job.attempts < job.max_attempts:
            job.transition_to(
                InferenceJobStatus.QUEUED,
                error_code="LEASE_EXPIRED",
                at=db_now,
            )
            requeued += 1
        else:
            job.transition_to(
                InferenceJobStatus.FAILED,
                error_code="LEASE_EXPIRED_MAX_ATTEMPTS",
                at=db_now,
            )
            failed += 1

    await session.commit()
    logger.warning(
        "Recovered stale inference jobs: requeued=%d failed=%d",
        requeued,
        failed,
    )
    return {"requeued": requeued, "failed": failed}


async def claim_next_job(
    session: AsyncSession,
    *,
    worker_id: str,
    lease_seconds: int,
) -> InferenceJob | None:
    """Atomically lock and claim the oldest eligible queued job.

    Uses PostgreSQL ``FOR UPDATE SKIP LOCKED`` and commits immediately so no
    database transaction stays open during GPU inference.
    """
    if lease_seconds < 1:
        raise ValueError(f"lease_seconds must be >= 1, got {lease_seconds!r}")

    stmt = (
        select(InferenceJob)
        .where(
            InferenceJob.status == InferenceJobStatus.QUEUED,
            InferenceJob.attempts < InferenceJob.max_attempts,
        )
        .order_by(InferenceJob.created_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None

    db_now = await get_database_now(session)
    lease_expires_at = db_now + timedelta(seconds=lease_seconds)
    job.transition_to(
        InferenceJobStatus.PROCESSING,
        worker_id=worker_id,
        lease_expires_at=lease_expires_at,
        heartbeat_at=db_now,
        at=db_now,
    )
    await session.commit()
    return job


async def renew_job_lease(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    claimed_attempts: int,
    lease_seconds: int,
) -> datetime | None:
    """Atomically extend an unexpired lease using DB ``func.now()``.

    Requires an active, non-null, unexpired lease and matching ``job_id``,
    ``status='processing'``, ``worker_id``, and ``attempts``.
    Returns the updated ``lease_expires_at`` on success, or ``None`` otherwise.
    """
    if lease_seconds < 1:
        raise ValueError(f"lease_seconds must be >= 1, got {lease_seconds!r}")

    new_lease_expr = func.now() + timedelta(seconds=lease_seconds)
    stmt = (
        update(InferenceJob)
        .where(
            InferenceJob.id == job_id,
            InferenceJob.status == InferenceJobStatus.PROCESSING,
            InferenceJob.worker_id == worker_id,
            InferenceJob.attempts == claimed_attempts,
            InferenceJob.lease_expires_at.is_not(None),
            InferenceJob.lease_expires_at > func.now(),
        )
        .values(
            heartbeat_at=func.now(),
            lease_expires_at=new_lease_expr,
            updated_at=func.now(),
        )
        .returning(InferenceJob.lease_expires_at)
    )
    result = await session.execute(stmt)
    updated_lease = result.scalar_one_or_none()
    if updated_lease is None:
        await session.rollback()
        return None

    if updated_lease.tzinfo is None:
        updated_lease = updated_lease.replace(tzinfo=timezone.utc)

    await session.commit()
    return updated_lease


async def load_job_image(
    session: AsyncSession,
    image_id: UUID,
) -> ProjectFile | None:
    """Load the associated ProjectFile in a short read transaction."""
    result = await session.execute(
        select(ProjectFile).where(ProjectFile.id == image_id)
    )
    return result.scalar_one_or_none()


async def mark_job_failed_or_retry(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    claimed_attempts: int,
    error_code: str,
    retryable: bool,
) -> InferenceJobStatus | None:
    """Conditionally transition a worker-owned job to QUEUED (retry) or FAILED.

    Fences on ``job_id``, ``status='processing'``, ``worker_id``, and
    ``attempts``. Returns the resulting status, or ``None`` if ownership lost.
    """
    stmt = (
        select(InferenceJob)
        .where(
            InferenceJob.id == job_id,
            InferenceJob.status == InferenceJobStatus.PROCESSING,
            InferenceJob.worker_id == worker_id,
            InferenceJob.attempts == claimed_attempts,
        )
        .with_for_update()
    )
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None

    db_now = await get_database_now(session)
    if retryable and job.attempts < job.max_attempts:
        target = InferenceJobStatus.QUEUED
    else:
        target = InferenceJobStatus.FAILED

    job.transition_to(target, error_code=error_code, at=db_now)
    await session.commit()
    return target


async def finalize_job_succeeded(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    claimed_attempts: int,
    publish_artifacts_fn: Callable[[], Callable[[], None] | None],
    verify_committed_fn: Callable[[], Awaitable[bool | None]] | None = None,
) -> bool:
    """Verify unexpired ownership using SQL ``func.now()``, publish, and commit SUCCEEDED.

    If ``publish_artifacts_fn()`` returns a rollback callable and the database
    commit subsequently fails:
    - When ``verify_committed_fn`` is provided, it is called to check the
      authoritative DB state on a fresh session:
      - ``True``: commit actually succeeded; retain promoted artifacts and return ``True``.
      - ``False``: commit did not succeed; invoke ``rollback_artifacts()`` and re-raise.
      - ``None`` (verification unavailable): preserve promoted artifacts and metadata
        for later startup reconciliation and re-raise.
    - When ``verify_committed_fn`` is ``None``, ``rollback_artifacts()`` is invoked
      best-effort and the exception is re-raised (legacy behavior).
    """
    stmt = (
        select(InferenceJob)
        .where(
            InferenceJob.id == job_id,
            InferenceJob.status == InferenceJobStatus.PROCESSING,
            InferenceJob.worker_id == worker_id,
            InferenceJob.attempts == claimed_attempts,
            InferenceJob.lease_expires_at.is_not(None),
            InferenceJob.lease_expires_at > func.now(),
        )
        .with_for_update()
    )
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        await session.rollback()
        logger.warning(
            "Refusing to finalize job_id=%s attempt=%d worker=%s: lease expired or ownership lost",
            job_id,
            claimed_attempts,
            worker_id,
        )
        return False

    db_now = await get_database_now(session)
    rollback_artifacts = publish_artifacts_fn()
    job.transition_to(InferenceJobStatus.SUCCEEDED, at=db_now)

    try:
        await session.commit()
    except Exception:
        try:
            await session.rollback()
        except Exception:
            logger.exception("Rollback failed after commit error for job_id=%s", job_id)

        if verify_committed_fn is not None:
            try:
                confirmed = await verify_committed_fn()
            except Exception:
                logger.exception(
                    "Unable to verify commit outcome after commit error for job_id=%s",
                    job_id,
                )
                confirmed = None

            if confirmed is True:
                logger.warning(
                    "Commit acknowledgement failed for job_id=%s attempt=%d worker=%s, "
                    "but fresh DB query confirmed SUCCEEDED; retaining promoted artifacts",
                    job_id,
                    claimed_attempts,
                    worker_id,
                )
                return True

            if confirmed is None:
                logger.error(
                    "Commit outcome unknown for job_id=%s attempt=%d worker=%s; "
                    "preserving promoted artifacts and metadata for reconciliation",
                    job_id,
                    claimed_attempts,
                    worker_id,
                )
                raise

        if rollback_artifacts is not None:
            try:
                rollback_artifacts()
            except Exception:
                logger.exception(
                    "Failed to restore previous artifacts after commit error for job_id=%s",
                    job_id,
                )
        raise

    return True
