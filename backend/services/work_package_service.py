"""Async PostgreSQL service for work packages, element mappings, and quantity imports.

All mutations require the parent ``ProgressBaseline`` to remain in ``draft`` status.
Includes batched, N+1-free loaders that feed pure calculation functions in
``progress_calculation_service``.
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Mapping
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.bim import BIMElement
from backend.models.construction_zone import ConstructionZone
from backend.models.progress import (
    ElementProgress,
    ProgressBaseline,
    ProgressUnit,
    QuantitySource,
    WorkPackage,
    WorkPackageElement,
)
from backend.services.progress_baseline_service import ensure_baseline_draft
from backend.services.progress_calculation_service import (
    HUNDRED,
    PCT_QUANT,
    ZERO,
    ElementProgressInput,
    ProjectDimensionUnits,
    ScopeCalculationResult,
    WorkPackageCalculationInput,
    WorkPackageCalculationResult,
    calculate_scope_progress,
    calculate_work_package_progress,
    normalize_ifc_element_quantity,
    normalize_manual_quantity,
    to_decimal,
)
from backend.services.progress_calculation_service import (
    ProgressConflictError,
    ProgressNotFoundError,
    ProgressValidationError,
)


def _validate_weight(weight: Decimal | int | str | float) -> Decimal:
    dec = to_decimal(weight, field_name="weight")
    if dec < ZERO or dec > HUNDRED:
        raise ProgressValidationError(f"Work-package weight must be in [0, 100], got {dec}.")
    return dec.quantize(PCT_QUANT)


async def _lock_draft_baseline_for_write(
    session: AsyncSession,
    *,
    baseline_id: UUID,
    project_id: UUID,
) -> ProgressBaseline:
    baseline = (
        await session.execute(
            select(ProgressBaseline)
            .where(
                ProgressBaseline.id == baseline_id,
                ProgressBaseline.project_id == project_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if baseline is None:
        raise ProgressNotFoundError("Progress baseline not found in this project.")
    ensure_baseline_draft(baseline)
    return baseline


async def create_work_package(
    session: AsyncSession,
    *,
    baseline_id: UUID,
    project_id: UUID,
    name: str,
    unit: ProgressUnit,
    weight: Decimal | int | str | float,
    code: str | None = None,
    description: str | None = None,
    zone_id: UUID | None = None,
    is_active: bool = True,
    is_included_in_rollup: bool = True,
) -> WorkPackage:
    """Create a work package under a draft baseline."""
    clean_name = name.strip()
    if not clean_name:
        raise ProgressValidationError("Work-package name cannot be blank.")
    if len(clean_name) > 255:
        raise ProgressValidationError("Work-package name cannot exceed 255 characters.")
    clean_code = code.strip() if code and code.strip() else None
    if clean_code is not None and len(clean_code) > 64:
        raise ProgressValidationError("Work-package code cannot exceed 64 characters.")
    validated_weight = _validate_weight(weight)

    baseline = await _lock_draft_baseline_for_write(
        session,
        baseline_id=baseline_id,
        project_id=project_id,
    )

    if zone_id is not None:
        zone = (
            await session.execute(
                select(ConstructionZone.id).where(
                    ConstructionZone.id == zone_id,
                    ConstructionZone.project_id == project_id,
                )
            )
        ).scalar_one_or_none()
        if zone is None:
            raise ProgressNotFoundError("Construction zone not found in this project.")

    wp = WorkPackage(
        baseline_id=baseline.id,
        project_id=baseline.project_id,
        bim_model_version_id=baseline.bim_model_version_id,
        zone_id=zone_id,
        code=clean_code,
        name=clean_name,
        description=description.strip() if description and description.strip() else None,
        unit=unit,
        weight=validated_weight,
        is_active=is_active,
        is_included_in_rollup=is_included_in_rollup,
    )
    session.add(wp)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ProgressConflictError("Work-package code already exists in this baseline.") from exc
    await session.refresh(wp)
    return wp


async def update_work_package(
    session: AsyncSession,
    *,
    work_package_id: UUID,
    project_id: UUID,
    name: str | None = None,
    description: str | None = None,
    weight: Decimal | int | str | float | None = None,
    zone_id: UUID | None = None,
    clear_zone: bool = False,
    is_active: bool | None = None,
    is_included_in_rollup: bool | None = None,
) -> WorkPackage:
    """Update mutable metadata on a work package whose baseline is still ``draft``."""
    wp = (
        await session.execute(
            select(WorkPackage).where(
                WorkPackage.id == work_package_id,
                WorkPackage.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if wp is None:
        raise ProgressNotFoundError("Work package not found in this project.")

    await _lock_draft_baseline_for_write(
        session,
        baseline_id=wp.baseline_id,
        project_id=project_id,
    )

    if name is not None:
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 255:
            raise ProgressValidationError("Work-package name must be 1..255 characters.")
        wp.name = clean_name
    if description is not None:
        wp.description = description.strip() or None
    if weight is not None:
        wp.weight = _validate_weight(weight)
    if clear_zone:
        wp.zone_id = None
    elif zone_id is not None:
        zone = (
            await session.execute(
                select(ConstructionZone.id).where(
                    ConstructionZone.id == zone_id,
                    ConstructionZone.project_id == project_id,
                )
            )
        ).scalar_one_or_none()
        if zone is None:
            raise ProgressNotFoundError("Construction zone not found in this project.")
        wp.zone_id = zone_id
    if is_active is not None:
        wp.is_active = is_active
    if is_included_in_rollup is not None:
        wp.is_included_in_rollup = is_included_in_rollup

    await session.commit()
    await session.refresh(wp)
    return wp


async def get_work_package(
    session: AsyncSession,
    *,
    work_package_id: UUID,
    project_id: UUID | None = None,
) -> WorkPackage | None:
    stmt = select(WorkPackage).where(WorkPackage.id == work_package_id)
    if project_id is not None:
        stmt = stmt.where(WorkPackage.project_id == project_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_work_packages(
    session: AsyncSession,
    *,
    baseline_id: UUID,
    project_id: UUID,
) -> list[WorkPackage]:
    stmt = (
        select(WorkPackage)
        .where(
            WorkPackage.baseline_id == baseline_id,
            WorkPackage.project_id == project_id,
        )
        .order_by(WorkPackage.code.asc().nulls_last(), WorkPackage.name.asc(), WorkPackage.id.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def map_bim_element_to_work_package(
    session: AsyncSession,
    *,
    work_package_id: UUID,
    project_id: UUID,
    bim_element_id: UUID,
    source_quantity: Decimal | None = None,
    source_unit: str | None = None,
    conversion_factor: Decimal | None = None,
    baseline_quantity: Decimal | None = None,
    quantity_source: QuantitySource = QuantitySource.MISSING,
    source_property_name: str | None = None,
) -> WorkPackageElement:
    """Map one BIM element into a work package under a draft baseline."""
    wp = (
        await session.execute(
            select(WorkPackage).where(
                WorkPackage.id == work_package_id,
                WorkPackage.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if wp is None:
        raise ProgressNotFoundError("Work package not found in this project.")

    await _lock_draft_baseline_for_write(
        session,
        baseline_id=wp.baseline_id,
        project_id=project_id,
    )

    element = (
        await session.execute(
            select(BIMElement).where(
                BIMElement.id == bim_element_id,
                BIMElement.bim_model_version_id == wp.bim_model_version_id,
            )
        )
    ).scalar_one_or_none()
    if element is None:
        raise ProgressNotFoundError("BIM element not found in the baseline's BIM model version.")

    if quantity_source is QuantitySource.MISSING:
        if source_quantity is not None or baseline_quantity is not None:
            raise ProgressValidationError("Missing quantity_source requires null quantities.")
    elif baseline_quantity is None:
        raise ProgressValidationError("Non-missing quantity_source requires baseline_quantity.")

    wpe = WorkPackageElement(
        work_package_id=wp.id,
        bim_model_version_id=wp.bim_model_version_id,
        bim_element_id=element.id,
        source_quantity=source_quantity,
        source_unit=source_unit,
        conversion_factor=conversion_factor,
        baseline_quantity=baseline_quantity,
        unit=wp.unit,
        quantity_source=quantity_source,
        source_property_name=source_property_name,
    )
    session.add(wpe)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ProgressConflictError("BIM element is already mapped to this work package.") from exc
    await session.refresh(wpe)
    return wpe


async def import_ifc_quantity_to_work_package(
    session: AsyncSession,
    *,
    work_package_id: UUID,
    project_id: UUID,
    bim_element_id: UUID,
    property_path: str,
    dimension_units: ProjectDimensionUnits,
    quantity_source: QuantitySource,
    quantities_override: Mapping[str, Any] | None = None,
) -> WorkPackageElement:
    """Import and normalize a single IFC quantity from ``BIMElement.quantities_json``."""
    wp = (
        await session.execute(
            select(WorkPackage).where(
                WorkPackage.id == work_package_id,
                WorkPackage.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if wp is None:
        raise ProgressNotFoundError("Work package not found in this project.")

    element = (
        await session.execute(
            select(BIMElement).where(
                BIMElement.id == bim_element_id,
                BIMElement.bim_model_version_id == wp.bim_model_version_id,
            )
        )
    ).scalar_one_or_none()
    if element is None:
        raise ProgressNotFoundError("BIM element not found in the baseline's BIM model version.")

    qtos = quantities_override if quantities_override is not None else element.quantities_json
    normalized = normalize_ifc_element_quantity(
        qtos,
        property_path=property_path,
        dimension_units=dimension_units,
        target_unit=wp.unit,
        quantity_source=quantity_source,
    )
    return await map_bim_element_to_work_package(
        session,
        work_package_id=wp.id,
        project_id=project_id,
        bim_element_id=element.id,
        source_quantity=normalized.source_quantity,
        source_unit=normalized.source_unit,
        conversion_factor=normalized.conversion_factor,
        baseline_quantity=normalized.baseline_quantity,
        quantity_source=normalized.quantity_source,
        source_property_name=normalized.source_property_name,
    )


async def set_manual_boq_quantity(
    session: AsyncSession,
    *,
    work_package_id: UUID,
    project_id: UUID,
    bim_element_id: UUID,
    raw_value: Decimal | int | str | float,
    source_unit: str,
    source_property_name: str | None = "manual_boq",
) -> WorkPackageElement:
    """Map a BIM element with an explicit manual BOQ or count quantity (draft baseline only)."""
    wp = (
        await session.execute(
            select(WorkPackage).where(
                WorkPackage.id == work_package_id,
                WorkPackage.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if wp is None:
        raise ProgressNotFoundError("Work package not found in this project.")

    normalized = normalize_manual_quantity(
        raw_value,
        source_unit=source_unit,
        target_unit=wp.unit,
        source_property_name=source_property_name,
    )
    return await map_bim_element_to_work_package(
        session,
        work_package_id=wp.id,
        project_id=project_id,
        bim_element_id=bim_element_id,
        source_quantity=normalized.source_quantity,
        source_unit=normalized.source_unit,
        conversion_factor=normalized.conversion_factor,
        baseline_quantity=normalized.baseline_quantity,
        quantity_source=normalized.quantity_source,
        source_property_name=normalized.source_property_name,
    )


# ---------------------------------------------------------------------------
# Batched Progress Loaders (zero N+1 queries)
# ---------------------------------------------------------------------------


async def load_work_package_progress(
    session: AsyncSession,
    *,
    work_package_id: UUID,
    project_id: UUID,
) -> WorkPackageCalculationResult:
    """Load one work package and its elements in 2 queries and calculate progress."""
    wp = await get_work_package(session, work_package_id=work_package_id, project_id=project_id)
    if wp is None:
        raise ProgressNotFoundError("Work package not found in this project.")

    rows = (
        await session.execute(
            select(WorkPackageElement, ElementProgress)
            .outerjoin(
                ElementProgress,
                ElementProgress.work_package_element_id == WorkPackageElement.id,
            )
            .where(WorkPackageElement.work_package_id == wp.id)
            .order_by(WorkPackageElement.id.asc())
        )
    ).all()

    el_inputs = [
        ElementProgressInput(
            element_id=str(wpe.id),
            baseline_quantity=wpe.baseline_quantity,
            verified_completion_fraction=(
                ep.last_verified_completion_fraction if ep is not None else None
            ),
            has_accepted_measurement=(
                ep is not None and ep.last_measurement_evidence_id is not None
            ),
        )
        for wpe, ep in rows
    ]
    return calculate_work_package_progress(
        WorkPackageCalculationInput(
            work_package_id=str(wp.id),
            unit=wp.unit,
            weight=wp.weight,
            is_active=wp.is_active,
            is_included_in_rollup=wp.is_included_in_rollup,
            elements=el_inputs,
        )
    )


async def load_scope_progress(
    session: AsyncSession,
    *,
    baseline_id: UUID,
    project_id: UUID,
    require_valid_weight_total: bool = True,
) -> ScopeCalculationResult:
    """Load an entire baseline scope in 3 batched queries (zero N+1)."""
    baseline = (
        await session.execute(
            select(ProgressBaseline).where(
                ProgressBaseline.id == baseline_id,
                ProgressBaseline.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if baseline is None:
        raise ProgressNotFoundError("Progress baseline not found in this project.")

    packages = list(
        (
            await session.execute(
                select(WorkPackage)
                .where(WorkPackage.baseline_id == baseline.id)
                .order_by(WorkPackage.id.asc())
            )
        )
        .scalars()
        .all()
    )

    elements_by_wp: dict[UUID, list[ElementProgressInput]] = defaultdict(list)
    if packages:
        wp_ids = [wp.id for wp in packages]
        el_rows = (
            await session.execute(
                select(WorkPackageElement, ElementProgress)
                .outerjoin(
                    ElementProgress,
                    ElementProgress.work_package_element_id == WorkPackageElement.id,
                )
                .where(WorkPackageElement.work_package_id.in_(wp_ids))
                .order_by(WorkPackageElement.id.asc())
            )
        ).all()
        for wpe, ep in el_rows:
            elements_by_wp[wpe.work_package_id].append(
                ElementProgressInput(
                    element_id=str(wpe.id),
                    baseline_quantity=wpe.baseline_quantity,
                    verified_completion_fraction=(
                        ep.last_verified_completion_fraction if ep is not None else None
                    ),
                    has_accepted_measurement=(
                        ep is not None and ep.last_measurement_evidence_id is not None
                    ),
                )
            )

    pkg_inputs = [
        WorkPackageCalculationInput(
            work_package_id=str(wp.id),
            unit=wp.unit,
            weight=wp.weight,
            is_active=wp.is_active,
            is_included_in_rollup=wp.is_included_in_rollup,
            elements=elements_by_wp.get(wp.id, []),
        )
        for wp in packages
    ]
    return calculate_scope_progress(
        baseline_id=str(baseline.id),
        baseline_scope=baseline.baseline_scope,
        packages=pkg_inputs,
        require_valid_weight_total=require_valid_weight_total,
    )
