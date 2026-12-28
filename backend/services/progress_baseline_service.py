"""Async PostgreSQL service for managing construction progress baselines.

Enforces project/model/version ownership, draft-only mutability, transactional
approval with row locking, weight-total validation, and atomic superseding of
previously approved baselines for the same scope.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.bim import BIMModel, BIMModelVersion
from backend.models.progress import (
    ProgressBaseline,
    ProgressBaselineStatus,
    WorkPackage,
    WorkPackageElement,
)
from backend.services.progress_calculation_service import (
    DEFAULT_WEIGHT_TOLERANCE,
    BaselineLockedError,
    ProgressConflictError,
    ProgressNotFoundError,
    ProgressValidationError,
    validate_weight_total,
)


async def _get_db_now(session: AsyncSession) -> datetime:
    db_now = (await session.execute(select(func.now()))).scalar_one()
    return db_now if db_now.tzinfo is not None else db_now.replace(tzinfo=timezone.utc)


def ensure_baseline_draft(baseline: ProgressBaseline) -> None:
    """Raise ``BaselineLockedError`` if ``baseline`` is approved or superseded."""
    if baseline.status is not ProgressBaselineStatus.DRAFT:
        raise BaselineLockedError(
            f"Baseline {baseline.id} is {baseline.status.value!r} and cannot be modified."
        )


async def create_draft_baseline(
    session: AsyncSession,
    *,
    project_id: UUID,
    bim_model_id: UUID,
    bim_model_version_id: UUID,
    name: str,
    created_by: UUID,
    baseline_scope: str = "default",
    description: str | None = None,
) -> ProgressBaseline:
    """Create a new draft progress baseline after validating project/model/version ownership."""
    clean_scope = baseline_scope.strip()
    if not clean_scope:
        raise ProgressValidationError("baseline_scope cannot be blank.")
    if len(clean_scope) > 64:
        raise ProgressValidationError("baseline_scope cannot exceed 64 characters.")

    clean_name = name.strip()
    if not clean_name:
        raise ProgressValidationError("Baseline name cannot be blank.")
    if len(clean_name) > 255:
        raise ProgressValidationError("Baseline name cannot exceed 255 characters.")

    model = (
        await session.execute(
            select(BIMModel).where(
                BIMModel.id == bim_model_id,
                BIMModel.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if model is None:
        raise ProgressNotFoundError("BIM model not found in this project.")

    version = (
        await session.execute(
            select(BIMModelVersion).where(
                BIMModelVersion.id == bim_model_version_id,
                BIMModelVersion.bim_model_id == bim_model_id,
            )
        )
    ).scalar_one_or_none()
    if version is None:
        raise ProgressNotFoundError("BIM model version not found for this model.")

    max_rev = (
        await session.execute(
            select(func.coalesce(func.max(ProgressBaseline.revision_number), 0)).where(
                ProgressBaseline.project_id == project_id,
                ProgressBaseline.bim_model_id == bim_model_id,
                ProgressBaseline.baseline_scope == clean_scope,
            )
        )
    ).scalar_one()

    baseline = ProgressBaseline(
        project_id=project_id,
        bim_model_id=bim_model_id,
        bim_model_version_id=bim_model_version_id,
        baseline_scope=clean_scope,
        revision_number=int(max_rev) + 1,
        name=clean_name,
        description=description.strip() if description and description.strip() else None,
        status=ProgressBaselineStatus.DRAFT,
        created_by=created_by,
    )
    session.add(baseline)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ProgressConflictError("Could not create baseline revision due to a conflict.") from exc
    await session.refresh(baseline)
    return baseline


async def get_baseline(
    session: AsyncSession,
    *,
    baseline_id: UUID,
    project_id: UUID | None = None,
) -> ProgressBaseline | None:
    """Fetch a single baseline, optionally scoped to ``project_id``."""
    stmt = select(ProgressBaseline).where(ProgressBaseline.id == baseline_id)
    if project_id is not None:
        stmt = stmt.where(ProgressBaseline.project_id == project_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_project_baselines(
    session: AsyncSession,
    *,
    project_id: UUID,
    baseline_scope: str | None = None,
    status: ProgressBaselineStatus | None = None,
) -> list[ProgressBaseline]:
    """List baselines for a project ordered deterministically."""
    stmt = select(ProgressBaseline).where(ProgressBaseline.project_id == project_id)
    if baseline_scope is not None:
        stmt = stmt.where(ProgressBaseline.baseline_scope == baseline_scope.strip())
    if status is not None:
        stmt = stmt.where(ProgressBaseline.status == status)
    stmt = stmt.order_by(
        ProgressBaseline.baseline_scope.asc(),
        ProgressBaseline.revision_number.desc(),
        ProgressBaseline.id.asc(),
    )
    return list((await session.execute(stmt)).scalars().all())


async def approve_baseline(
    session: AsyncSession,
    *,
    baseline_id: UUID,
    project_id: UUID,
    approved_by: UUID,
    weight_tolerance: Decimal = DEFAULT_WEIGHT_TOLERANCE,
) -> ProgressBaseline:
    """Atomically approve a draft baseline and supersede any prior approved revision.

    Locks all baseline rows for the same ``(project_id, bim_model_id, baseline_scope)``
    in deterministic ``id`` order via ``FOR UPDATE`` to prevent concurrent approval races.
    """
    target_ref = (
        await session.execute(
            select(
                ProgressBaseline.id,
                ProgressBaseline.project_id,
                ProgressBaseline.bim_model_id,
                ProgressBaseline.baseline_scope,
            ).where(
                ProgressBaseline.id == baseline_id,
                ProgressBaseline.project_id == project_id,
            )
        )
    ).one_or_none()
    if target_ref is None:
        await session.rollback()
        raise ProgressNotFoundError("Progress baseline not found in this project.")

    # Lock all baselines in this scope in deterministic UUID order (prevents deadlocks).
    scope_rows = list(
        (
            await session.execute(
                select(ProgressBaseline)
                .where(
                    ProgressBaseline.project_id == target_ref.project_id,
                    ProgressBaseline.bim_model_id == target_ref.bim_model_id,
                    ProgressBaseline.baseline_scope == target_ref.baseline_scope,
                )
                .order_by(ProgressBaseline.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )

    baseline = next((b for b in scope_rows if b.id == baseline_id), None)
    if baseline is None:
        await session.rollback()
        raise ProgressNotFoundError("Progress baseline not found in this project.")
    if baseline.status is not ProgressBaselineStatus.DRAFT:
        await session.rollback()
        raise BaselineLockedError(
            f"Baseline {baseline.id} cannot be approved from status {baseline.status.value!r}."
        )

    # Lock and load active work packages belonging to this baseline.
    packages = list(
        (
            await session.execute(
                select(WorkPackage)
                .where(
                    WorkPackage.baseline_id == baseline.id,
                    WorkPackage.is_active.is_(True),
                    WorkPackage.is_included_in_rollup.is_(True),
                )
                .order_by(WorkPackage.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not packages:
        await session.rollback()
        raise ProgressValidationError(
            "Cannot approve a baseline with no active work packages included in rollup."
        )

    # Reject approval if any included active package has zero mapped elements.
    wp_ids = [wp.id for wp in packages]
    count_rows = (
        await session.execute(
            select(
                WorkPackageElement.work_package_id,
                func.count(WorkPackageElement.id),
            )
            .where(WorkPackageElement.work_package_id.in_(wp_ids))
            .group_by(WorkPackageElement.work_package_id)
        )
    ).all()
    counts_by_wp = {wp_id: int(cnt) for wp_id, cnt in count_rows}
    empty_packages = [wp for wp in packages if counts_by_wp.get(wp.id, 0) == 0]
    if empty_packages:
        labels = ", ".join(
            f"{wp.code or wp.name} ({wp.id})" for wp in empty_packages
        )
        await session.rollback()
        raise ProgressValidationError(
            f"Cannot approve baseline: included active work package(s) have zero mapped elements: {labels}."
        )

    try:
        validate_weight_total([wp.weight for wp in packages], tolerance=weight_tolerance)
    except ProgressValidationError:
        await session.rollback()
        raise

    db_now = await _get_db_now(session)

    # Supersede previously approved baseline(s) first so the partial unique index stays satisfied.
    for other in scope_rows:
        if other.id != baseline.id and other.status is ProgressBaselineStatus.APPROVED:
            other.status = ProgressBaselineStatus.SUPERSEDED
            other.archived_at = db_now
            other.updated_at = db_now
    await session.flush()

    baseline.status = ProgressBaselineStatus.APPROVED
    baseline.approved_by = approved_by
    baseline.approved_at = db_now
    baseline.updated_at = db_now

    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ProgressConflictError("Concurrent baseline approval conflict.") from exc
    await session.refresh(baseline)
    return baseline
