"""Pure Decimal quantity-based construction progress calculation & unit normalization.

Framework- and database-independent module. Never uses binary floating-point
arithmetic for quantity or percentage calculations.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
import math
from typing import Any, Mapping, Sequence

from backend.models.progress import ProgressUnit, QuantitySource

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")

QTY_QUANT = Decimal("0.000001")       # Numeric(18, 6)
FACTOR_QUANT = Decimal("0.000000001")   # Numeric(18, 9)
FRACTION_QUANT = Decimal("0.00001")     # Numeric(6, 5)
PCT_QUANT = Decimal("0.0001")           # Numeric(7, 4)

APPROVED_WEIGHT_TARGET = Decimal("100.0000")
DEFAULT_WEIGHT_TOLERANCE = Decimal("0.001")

QUANTITY_TYPES_META_KEY = "__quantity_types__"

_IFC_QUANTITY_TYPE_TO_DIMENSION: dict[str, QuantityDimension] = {}


class ProgressDomainError(Exception):
    """Base error for construction progress domain validation and lifecycle rules."""


class ProgressNotFoundError(ProgressDomainError):
    """Raised when a requested progress entity or parent BIM resource does not exist."""


class ProgressConflictError(ProgressDomainError):
    """Raised on uniqueness, duplicate mapping, or concurrent-state conflicts."""


class ProgressValidationError(ProgressDomainError):
    """Raised when quantities, units, weights, or ownership inputs are invalid."""


class BaselineLockedError(ProgressConflictError):
    """Raised when attempting to modify an approved or superseded progress baseline."""


class QuantityDimension(str, Enum):
    LENGTH = "length"
    AREA = "area"
    VOLUME = "volume"
    COUNT = "count"


_IFC_QUANTITY_TYPE_TO_DIMENSION.update(
    {
        "IfcQuantityLength": QuantityDimension.LENGTH,
        "IfcQuantityArea": QuantityDimension.AREA,
        "IfcQuantityVolume": QuantityDimension.VOLUME,
        "IfcQuantityCount": QuantityDimension.COUNT,
    }
)


CANONICAL_UNIT_BY_DIMENSION: dict[QuantityDimension, ProgressUnit] = {
    QuantityDimension.LENGTH: ProgressUnit.M,
    QuantityDimension.AREA: ProgressUnit.M2,
    QuantityDimension.VOLUME: ProgressUnit.M3,
    QuantityDimension.COUNT: ProgressUnit.COUNT,
}

# Explicit supported source units -> (dimension, Decimal factor to canonical SI unit)
_UNIT_CONVERSIONS: dict[str, tuple[QuantityDimension, Decimal]] = {
    # Length -> m
    "m": (QuantityDimension.LENGTH, Decimal("1")),
    "metre": (QuantityDimension.LENGTH, Decimal("1")),
    "meter": (QuantityDimension.LENGTH, Decimal("1")),
    "cm": (QuantityDimension.LENGTH, Decimal("0.01")),
    "centimetre": (QuantityDimension.LENGTH, Decimal("0.01")),
    "centimeter": (QuantityDimension.LENGTH, Decimal("0.01")),
    "mm": (QuantityDimension.LENGTH, Decimal("0.001")),
    "millimetre": (QuantityDimension.LENGTH, Decimal("0.001")),
    "millimeter": (QuantityDimension.LENGTH, Decimal("0.001")),
    "ft": (QuantityDimension.LENGTH, Decimal("0.3048")),
    "foot": (QuantityDimension.LENGTH, Decimal("0.3048")),
    "in": (QuantityDimension.LENGTH, Decimal("0.0254")),
    "inch": (QuantityDimension.LENGTH, Decimal("0.0254")),
    # Area -> m2
    "m2": (QuantityDimension.AREA, Decimal("1")),
    "m²": (QuantityDimension.AREA, Decimal("1")),
    "square_metre": (QuantityDimension.AREA, Decimal("1")),
    "square_meter": (QuantityDimension.AREA, Decimal("1")),
    "cm2": (QuantityDimension.AREA, Decimal("0.0001")),
    "mm2": (QuantityDimension.AREA, Decimal("0.000001")),
    "ft2": (QuantityDimension.AREA, Decimal("0.09290304")),
    # Volume -> m3
    "m3": (QuantityDimension.VOLUME, Decimal("1")),
    "m³": (QuantityDimension.VOLUME, Decimal("1")),
    "cubic_metre": (QuantityDimension.VOLUME, Decimal("1")),
    "cubic_meter": (QuantityDimension.VOLUME, Decimal("1")),
    "cm3": (QuantityDimension.VOLUME, Decimal("0.000001")),
    "mm3": (QuantityDimension.VOLUME, Decimal("0.000000001")),
    "ft3": (QuantityDimension.VOLUME, Decimal("0.028316846592")),
    # Count -> count
    "count": (QuantityDimension.COUNT, Decimal("1")),
    "ea": (QuantityDimension.COUNT, Decimal("1")),
    "each": (QuantityDimension.COUNT, Decimal("1")),
    "unit": (QuantityDimension.COUNT, Decimal("1")),
    "units": (QuantityDimension.COUNT, Decimal("1")),
}

_IFC_PREFIX_SYMBOL: dict[str | None, str] = {
    None: "",
    "MILLI": "m",
    "CENTI": "c",
    "DECI": "d",
    "KILO": "k",
}

_IFC_BASE_BY_UNIT_TYPE: dict[str, tuple[QuantityDimension, str]] = {
    "LENGTHUNIT": (QuantityDimension.LENGTH, "m"),
    "AREAUNIT": (QuantityDimension.AREA, "m2"),
    "VOLUMEUNIT": (QuantityDimension.VOLUME, "m3"),
}

_PROPERTY_DIMENSION_HINTS: dict[str, QuantityDimension] = {
    "length": QuantityDimension.LENGTH,
    "width": QuantityDimension.LENGTH,
    "height": QuantityDimension.LENGTH,
    "depth": QuantityDimension.LENGTH,
    "perimeter": QuantityDimension.LENGTH,
    "grossarea": QuantityDimension.AREA,
    "netarea": QuantityDimension.AREA,
    "grosssidearea": QuantityDimension.AREA,
    "netsidearea": QuantityDimension.AREA,
    "grossfootprintarea": QuantityDimension.AREA,
    "netfootprintarea": QuantityDimension.AREA,
    "grosssurfacearea": QuantityDimension.AREA,
    "netsurfacearea": QuantityDimension.AREA,
    "grossvolume": QuantityDimension.VOLUME,
    "netvolume": QuantityDimension.VOLUME,
}


def to_decimal(value: Decimal | int | str | float, *, field_name: str = "value") -> Decimal:
    """Convert a numeric value to ``Decimal`` safely (rejects NaN/Inf/bool)."""
    if isinstance(value, bool):
        raise ProgressValidationError(f"{field_name} cannot be a boolean.")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ProgressValidationError(f"{field_name} must be finite, got {value!r}.")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ProgressValidationError(f"{field_name} cannot be blank.")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ProgressValidationError(f"Invalid decimal for {field_name}: {value!r}.") from exc
    else:
        raise ProgressValidationError(f"Unsupported type for {field_name}: {type(value).__name__}.")

    if not dec.is_finite():
        raise ProgressValidationError(f"{field_name} must be finite, got {dec!r}.")
    return dec


def _q(value: Decimal, quant: Decimal) -> Decimal:
    return value.quantize(quant, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class UnitDefinition:
    dimension: QuantityDimension
    source_unit: str
    conversion_factor: Decimal
    canonical_unit: ProgressUnit


@dataclass(frozen=True)
class ProjectDimensionUnits:
    """Unit definitions extracted from an IFC model's ``IfcUnitAssignment``."""

    length: UnitDefinition | None = None
    area: UnitDefinition | None = None
    volume: UnitDefinition | None = None

    def for_dimension(self, dimension: QuantityDimension) -> UnitDefinition | None:
        if dimension is QuantityDimension.LENGTH:
            return self.length
        if dimension is QuantityDimension.AREA:
            return self.area
        if dimension is QuantityDimension.VOLUME:
            return self.volume
        if dimension is QuantityDimension.COUNT:
            return UnitDefinition(
                dimension=QuantityDimension.COUNT,
                source_unit="count",
                conversion_factor=ONE,
                canonical_unit=ProgressUnit.COUNT,
            )
        return None


def _ifc_unit_symbol(unit_entity: Any, unit_type: str) -> str | None:
    if unit_entity is None:
        return None
    base = _IFC_BASE_BY_UNIT_TYPE.get(unit_type)
    if base is None:
        return None
    _, base_sym = base
    try:
        if unit_entity.is_a("IfcSIUnit"):
            prefix = getattr(unit_entity, "Prefix", None)
            if prefix not in _IFC_PREFIX_SYMBOL:
                return None
            return f"{_IFC_PREFIX_SYMBOL[prefix]}{base_sym}"
        name = getattr(unit_entity, "Name", None)
        if isinstance(name, str) and name.strip():
            return name.strip().lower().replace(" ", "_")
    except Exception:
        return None
    return None


def extract_ifc_dimension_units(model: Any) -> ProjectDimensionUnits:
    """Inspect an IfcOpenShell model's ``IfcUnitAssignment`` per physical dimension.

    Does not guess missing dimensions; returns ``None`` for any dimension lacking
    an unambiguous unit assignment or scale factor.
    """
    import ifcopenshell.util.unit as ifc_unit_util

    assignments = list(model.by_type("IfcUnitAssignment")) if hasattr(model, "by_type") else []
    unit_by_type: dict[str, Any] = {}
    for assignment in assignments:
        for unit in getattr(assignment, "Units", None) or ():
            ut = getattr(unit, "UnitType", None)
            if ut in _IFC_BASE_BY_UNIT_TYPE and ut not in unit_by_type:
                unit_by_type[ut] = unit

    def _build(unit_type: str) -> UnitDefinition | None:
        unit_entity = unit_by_type.get(unit_type)
        if unit_entity is None:
            return None
        dimension, _ = _IFC_BASE_BY_UNIT_TYPE[unit_type]
        canonical = CANONICAL_UNIT_BY_DIMENSION[dimension]
        try:
            raw_scale = ifc_unit_util.calculate_unit_scale(model, unit_type)
        except Exception:
            return None
        if raw_scale is None:
            return None
        factor = to_decimal(raw_scale, field_name=f"{unit_type}_scale")
        if factor <= ZERO:
            return None
        symbol = _ifc_unit_symbol(unit_entity, unit_type)
        if symbol is None:
            return None
        return UnitDefinition(
            dimension=dimension,
            source_unit=symbol,
            conversion_factor=factor,
            canonical_unit=canonical,
        )

    return ProjectDimensionUnits(
        length=_build("LENGTHUNIT"),
        area=_build("AREAUNIT"),
        volume=_build("VOLUMEUNIT"),
    )


def infer_dimension_from_property_name(property_name: str) -> QuantityDimension | None:
    """Infer physical dimension from standard IFC Qto property names."""
    leaf = property_name.rsplit(".", 1)[-1].strip().lower()
    return _PROPERTY_DIMENSION_HINTS.get(leaf)


@dataclass(frozen=True)
class NormalizedQuantityResult:
    source_quantity: Decimal | None
    source_unit: str | None
    conversion_factor: Decimal | None
    baseline_quantity: Decimal | None
    unit: ProgressUnit
    quantity_source: QuantitySource
    source_property_name: str | None


def normalize_quantity_value(
    raw_value: Decimal | int | str | float | None,
    *,
    source_unit: str,
    target_unit: ProgressUnit,
    quantity_source: QuantitySource,
    source_property_name: str | None = None,
    conversion_factor_override: Decimal | int | str | float | None = None,
) -> NormalizedQuantityResult:
    """Normalize a single quantity into ``target_unit`` with full provenance."""
    if quantity_source is QuantitySource.MISSING:
        if raw_value is not None:
            raise ProgressValidationError("Missing quantity_source must have raw_value=None.")
        return NormalizedQuantityResult(
            source_quantity=None,
            source_unit=None,
            conversion_factor=None,
            baseline_quantity=None,
            unit=target_unit,
            quantity_source=QuantitySource.MISSING,
            source_property_name=source_property_name,
        )

    if raw_value is None:
        raise ProgressValidationError(
            f"Quantity source {quantity_source.value!r} requires a non-null quantity value."
        )

    norm_unit_key = source_unit.strip().lower()
    unit_info = _UNIT_CONVERSIONS.get(norm_unit_key)
    if conversion_factor_override is not None:
        factor = to_decimal(conversion_factor_override, field_name="conversion_factor")
        if factor <= ZERO:
            raise ProgressValidationError("conversion_factor must be > 0.")
        if unit_info is not None:
            expected_canonical = CANONICAL_UNIT_BY_DIMENSION[unit_info[0]]
            if expected_canonical is not target_unit:
                raise ProgressValidationError(
                    f"Source unit {source_unit!r} belongs to {expected_canonical.value!r}, "
                    f"cannot convert to {target_unit.value!r}."
                )
    else:
        if unit_info is None:
            raise ProgressValidationError(f"Unsupported or ambiguous source unit: {source_unit!r}.")
        dimension, factor = unit_info
        expected_canonical = CANONICAL_UNIT_BY_DIMENSION[dimension]
        if expected_canonical is not target_unit:
            raise ProgressValidationError(
                f"Incompatible units: cannot convert {source_unit!r} ({expected_canonical.value}) "
                f"to target unit {target_unit.value!r}."
            )

    source_qty = to_decimal(raw_value, field_name="source_quantity")
    if source_qty < ZERO:
        raise ProgressValidationError("source_quantity cannot be negative.")

    if target_unit is ProgressUnit.COUNT and source_qty != source_qty.to_integral_value():
        raise ProgressValidationError("count quantities must be whole numbers.")

    normalized_qty = _q(source_qty * factor, QTY_QUANT)
    return NormalizedQuantityResult(
        source_quantity=_q(source_qty, QTY_QUANT),
        source_unit=source_unit.strip()[:16],
        conversion_factor=_q(factor, FACTOR_QUANT),
        baseline_quantity=normalized_qty,
        unit=target_unit,
        quantity_source=quantity_source,
        source_property_name=source_property_name,
    )


def _extract_explicit_quantity_meta(
    quantities_json: Mapping[str, Any],
    set_name: str,
    prop_name: str,
) -> tuple[str | None, str | None]:
    meta_root = quantities_json.get(QUANTITY_TYPES_META_KEY)
    if not isinstance(meta_root, Mapping):
        return None, None
    set_meta = meta_root.get(set_name)
    if not isinstance(set_meta, Mapping):
        return None, None
    prop_meta = set_meta.get(prop_name)
    if not isinstance(prop_meta, Mapping):
        return None, None
    ifc_type = prop_meta.get("ifc_type")
    unit = prop_meta.get("unit")
    return (
        ifc_type.strip() if isinstance(ifc_type, str) and ifc_type.strip() else None,
        unit.strip() if isinstance(unit, str) and unit.strip() else None,
    )


def normalize_ifc_element_quantity(
    quantities_json: Mapping[str, Any] | None,
    *,
    property_path: str,
    dimension_units: ProjectDimensionUnits,
    target_unit: ProgressUnit,
    quantity_source: QuantitySource,
    allow_name_inference_fallback: bool = True,
) -> NormalizedQuantityResult:
    """Extract and normalize a property like ``Qto_WallBaseQuantities.Length`` from ``quantities_json``.

    Prefers explicit IFC quantity entity type metadata under
    ``quantities_json["__quantity_types__"]``. Falls back to property-name inference
    only when explicit metadata is absent (for backward compatibility with older
    stored BIM records) and ``allow_name_inference_fallback=True``.
    """
    if not quantities_json:
        return NormalizedQuantityResult(
            source_quantity=None,
            source_unit=None,
            conversion_factor=None,
            baseline_quantity=None,
            unit=target_unit,
            quantity_source=QuantitySource.MISSING,
            source_property_name=property_path,
        )

    parts = [p.strip() for p in property_path.split(".") if p.strip()]
    if len(parts) != 2:
        raise ProgressValidationError(
            f"property_path must be '<SetName>.<PropertyName>', got {property_path!r}."
        )
    set_name, prop_name = parts
    qto_set = quantities_json.get(set_name)
    if not isinstance(qto_set, Mapping) or prop_name not in qto_set or qto_set[prop_name] is None:
        return NormalizedQuantityResult(
            source_quantity=None,
            source_unit=None,
            conversion_factor=None,
            baseline_quantity=None,
            unit=target_unit,
            quantity_source=QuantitySource.MISSING,
            source_property_name=property_path,
        )

    explicit_ifc_type, explicit_unit = _extract_explicit_quantity_meta(
        quantities_json, set_name, prop_name
    )
    if explicit_ifc_type is not None:
        dimension = _IFC_QUANTITY_TYPE_TO_DIMENSION.get(explicit_ifc_type)
        if dimension is None:
            raise ProgressValidationError(
                f"Unsupported or ambiguous IFC quantity entity type {explicit_ifc_type!r} "
                f"for property {property_path!r}."
            )
    elif allow_name_inference_fallback:
        dimension = infer_dimension_from_property_name(property_path)
        if dimension is None:
            raise ProgressValidationError(
                f"Cannot determine physical dimension for IFC property {property_path!r}."
            )
    else:
        raise ProgressValidationError(
            f"Missing explicit IFC quantity type metadata for property {property_path!r}."
        )

    expected_canonical = CANONICAL_UNIT_BY_DIMENSION[dimension]
    if expected_canonical is not target_unit:
        raise ProgressValidationError(
            f"IFC property {property_path!r} ({dimension.value} -> {expected_canonical.value}) "
            f"does not match work package unit {target_unit.value!r}."
        )

    if explicit_unit is not None:
        return normalize_quantity_value(
            qto_set[prop_name],
            source_unit=explicit_unit,
            target_unit=target_unit,
            quantity_source=quantity_source,
            source_property_name=property_path,
        )

    unit_def = dimension_units.for_dimension(dimension)
    if unit_def is None:
        raise ProgressValidationError(
            f"Missing IFC unit definition for dimension {dimension.value!r} "
            f"(required for {property_path!r})."
        )

    return normalize_quantity_value(
        qto_set[prop_name],
        source_unit=unit_def.source_unit,
        target_unit=target_unit,
        quantity_source=quantity_source,
        source_property_name=property_path,
        conversion_factor_override=unit_def.conversion_factor,
    )


def normalize_manual_quantity(
    raw_value: Decimal | int | str | float,
    *,
    source_unit: str,
    target_unit: ProgressUnit,
    source_property_name: str | None = "manual_boq",
) -> NormalizedQuantityResult:
    """Normalize an explicit manual BOQ or count entry."""
    qty_source = QuantitySource.COUNT if target_unit is ProgressUnit.COUNT else QuantitySource.MANUAL_BOQ
    return normalize_quantity_value(
        raw_value,
        source_unit=source_unit,
        target_unit=target_unit,
        quantity_source=qty_source,
        source_property_name=source_property_name,
    )


# ---------------------------------------------------------------------------
# Pure Progress Calculation Data Structures & Functions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ElementProgressInput:
    element_id: str
    baseline_quantity: Decimal | None
    verified_completion_fraction: Decimal | None
    has_accepted_measurement: bool


@dataclass(frozen=True)
class ElementCalculationResult:
    element_id: str
    baseline_quantity: Decimal | None
    verified_completed_quantity: Decimal | None
    verified_completion_fraction: Decimal | None
    is_measurable: bool
    is_verified: bool


def calculate_element_progress(item: ElementProgressInput) -> ElementCalculationResult:
    """Calculate verified completed quantity for one work-package element."""
    if item.baseline_quantity is None:
        return ElementCalculationResult(
            element_id=item.element_id,
            baseline_quantity=None,
            verified_completed_quantity=None,
            verified_completion_fraction=None,
            is_measurable=False,
            is_verified=False,
        )

    base_qty = to_decimal(item.baseline_quantity, field_name="baseline_quantity")
    if base_qty < ZERO:
        raise ProgressValidationError(f"Negative baseline_quantity for element {item.element_id}.")

    if base_qty == ZERO:
        return ElementCalculationResult(
            element_id=item.element_id,
            baseline_quantity=ZERO,
            verified_completed_quantity=None,
            verified_completion_fraction=None,
            is_measurable=False,
            is_verified=False,
        )

    if not item.has_accepted_measurement:
        return ElementCalculationResult(
            element_id=item.element_id,
            baseline_quantity=_q(base_qty, QTY_QUANT),
            verified_completed_quantity=None,
            verified_completion_fraction=None,
            is_measurable=True,
            is_verified=False,
        )

    if item.verified_completion_fraction is None:
        raise ProgressValidationError(
            f"Element {item.element_id} marked has_accepted_measurement=True but fraction is None."
        )

    fraction = to_decimal(item.verified_completion_fraction, field_name="verified_completion_fraction")
    if fraction < ZERO or fraction > ONE:
        raise ProgressValidationError(
            f"Completion fraction for element {item.element_id} must be in [0, 1], got {fraction}."
        )

    completed_qty = _q(base_qty * fraction, QTY_QUANT)
    return ElementCalculationResult(
        element_id=item.element_id,
        baseline_quantity=_q(base_qty, QTY_QUANT),
        verified_completed_quantity=completed_qty,
        verified_completion_fraction=_q(fraction, FRACTION_QUANT),
        is_measurable=True,
        is_verified=True,
    )


@dataclass(frozen=True)
class WorkPackageCalculationInput:
    work_package_id: str
    unit: ProgressUnit
    weight: Decimal
    is_active: bool
    is_included_in_rollup: bool
    elements: Sequence[ElementProgressInput]


@dataclass(frozen=True)
class WorkPackageCalculationResult:
    work_package_id: str
    unit: ProgressUnit
    weight: Decimal
    total_baseline_quantity: Decimal
    measured_quantity: Decimal
    verified_completed_quantity: Decimal
    unverified_quantity: Decimal
    remaining_quantity_within_measured_scope: Decimal
    actual_pct: Decimal | None
    coverage_pct: Decimal | None
    has_measurable_quantity: bool
    missing_quantity_count: int
    element_count: int
    verified_element_count: int
    reason: str | None = None


def calculate_work_package_progress(pkg: WorkPackageCalculationInput) -> WorkPackageCalculationResult:
    """Calculate homogeneous-unit progress metrics for one work package."""
    weight = to_decimal(pkg.weight, field_name="weight")
    if weight < ZERO or weight > HUNDRED:
        raise ProgressValidationError(f"Work package {pkg.work_package_id} weight must be in [0, 100].")

    total_baseline = ZERO
    measured_qty = ZERO
    verified_completed = ZERO
    missing_count = 0
    verified_count = 0

    for el_input in pkg.elements:
        el_res = calculate_element_progress(el_input)
        if not el_res.is_measurable or el_res.baseline_quantity is None:
            missing_count += 1
            continue
        total_baseline += el_res.baseline_quantity
        if el_res.is_verified and el_res.verified_completed_quantity is not None:
            measured_qty += el_res.baseline_quantity
            verified_completed += el_res.verified_completed_quantity
            verified_count += 1

    total_baseline = _q(total_baseline, QTY_QUANT)
    measured_qty = _q(measured_qty, QTY_QUANT)
    verified_completed = _q(verified_completed, QTY_QUANT)
    unverified_qty = _q(total_baseline - measured_qty, QTY_QUANT)
    remaining_measured = _q(measured_qty - verified_completed, QTY_QUANT)

    if total_baseline == ZERO:
        reason = (
            "Work package has no elements."
            if not pkg.elements
            else "Work package has no measurable baseline quantity."
        )
        return WorkPackageCalculationResult(
            work_package_id=pkg.work_package_id,
            unit=pkg.unit,
            weight=_q(weight, PCT_QUANT),
            total_baseline_quantity=ZERO,
            measured_quantity=ZERO,
            verified_completed_quantity=ZERO,
            unverified_quantity=ZERO,
            remaining_quantity_within_measured_scope=ZERO,
            actual_pct=None,
            coverage_pct=None,
            has_measurable_quantity=False,
            missing_quantity_count=missing_count,
            element_count=len(pkg.elements),
            verified_element_count=0,
            reason=reason,
        )

    actual_pct = _q((verified_completed / total_baseline) * HUNDRED, PCT_QUANT)
    coverage_pct = _q((measured_qty / total_baseline) * HUNDRED, PCT_QUANT)

    return WorkPackageCalculationResult(
        work_package_id=pkg.work_package_id,
        unit=pkg.unit,
        weight=_q(weight, PCT_QUANT),
        total_baseline_quantity=total_baseline,
        measured_quantity=measured_qty,
        verified_completed_quantity=verified_completed,
        unverified_quantity=unverified_qty,
        remaining_quantity_within_measured_scope=remaining_measured,
        actual_pct=actual_pct,
        coverage_pct=coverage_pct,
        has_measurable_quantity=True,
        missing_quantity_count=missing_count,
        element_count=len(pkg.elements),
        verified_element_count=verified_count,
        reason=None,
    )


def validate_weight_total(
    weights: Sequence[Decimal],
    *,
    target: Decimal = APPROVED_WEIGHT_TARGET,
    tolerance: Decimal = DEFAULT_WEIGHT_TOLERANCE,
) -> Decimal:
    """Validate that included active package weights total ``target`` within ``tolerance``."""
    total = ZERO
    for raw in weights:
        w = to_decimal(raw, field_name="weight")
        if w < ZERO or w > HUNDRED:
            raise ProgressValidationError(f"Work-package weight must be in [0, 100], got {w}.")
        total += w
    total = _q(total, PCT_QUANT)
    if abs(total - target) > tolerance:
        raise ProgressValidationError(
            f"Included active work-package weights must total {target} (±{tolerance}), got {total}."
        )
    return total


@dataclass(frozen=True)
class UnitQuantityBreakdown:
    unit: ProgressUnit
    total_baseline_quantity: Decimal
    measured_quantity: Decimal
    verified_completed_quantity: Decimal
    unverified_quantity: Decimal
    remaining_quantity_within_measured_scope: Decimal


@dataclass(frozen=True)
class ScopeCalculationResult:
    baseline_id: str
    baseline_scope: str
    actual_pct: Decimal | None
    coverage_pct: Decimal | None
    planned_pct: Decimal | None  # Always None until schedule data exists.
    total_weight: Decimal
    measurable_weight: Decimal
    unmeasurable_weight: Decimal
    measurable_weight_pct: Decimal | None
    unit_breakdowns: dict[ProgressUnit, UnitQuantityBreakdown]
    packages: tuple[WorkPackageCalculationResult, ...]
    has_measurable_packages: bool
    has_measurable_quantity: bool
    unmeasurable_package_count: int
    unmeasurable_package_ids: tuple[str, ...]
    actual_pct_scope: str = "measurable_packages_only"
    reason: str | None = None


def calculate_scope_progress(
    *,
    baseline_id: str,
    baseline_scope: str,
    packages: Sequence[WorkPackageCalculationInput],
    require_valid_weight_total: bool = True,
    weight_tolerance: Decimal = DEFAULT_WEIGHT_TOLERANCE,
) -> ScopeCalculationResult:
    """Aggregate mixed-unit work packages via approved percentage-point weights.

    - ``actual_pct`` is explicitly progress **among measurable packages only**
      (``SUM(measurable_w * actual_pct_p) / measurable_weight``). Unmeasurable
      packages are never treated as zero physical progress.
    - ``coverage_pct`` accounts for the **entire approved rollup weight**
      (``SUM(w_p * coverage_pct_p) / total_weight``). Unmeasurable packages
      contribute zero coverage.
    - Physical quantities are never added across incompatible units; per-unit
      totals are returned separately in ``unit_breakdowns``.
    """
    pkg_results: list[WorkPackageCalculationResult] = []
    included_active: list[tuple[WorkPackageCalculationInput, WorkPackageCalculationResult]] = []
    unit_acc: dict[ProgressUnit, list[Decimal]] = {}

    for pkg in packages:
        res = calculate_work_package_progress(pkg)
        pkg_results.append(res)
        if pkg.is_active and pkg.is_included_in_rollup:
            included_active.append((pkg, res))
            if pkg.unit not in unit_acc:
                unit_acc[pkg.unit] = [ZERO, ZERO, ZERO, ZERO, ZERO]
            acc = unit_acc[pkg.unit]
            acc[0] += res.total_baseline_quantity
            acc[1] += res.measured_quantity
            acc[2] += res.verified_completed_quantity
            acc[3] += res.unverified_quantity
            acc[4] += res.remaining_quantity_within_measured_scope

    unit_breakdowns = {
        u: UnitQuantityBreakdown(
            unit=u,
            total_baseline_quantity=_q(vals[0], QTY_QUANT),
            measured_quantity=_q(vals[1], QTY_QUANT),
            verified_completed_quantity=_q(vals[2], QTY_QUANT),
            unverified_quantity=_q(vals[3], QTY_QUANT),
            remaining_quantity_within_measured_scope=_q(vals[4], QTY_QUANT),
        )
        for u, vals in unit_acc.items()
    }

    total_weight = _q(sum((res.weight for _, res in included_active), ZERO), PCT_QUANT)
    if not included_active:
        return ScopeCalculationResult(
            baseline_id=baseline_id,
            baseline_scope=baseline_scope,
            actual_pct=None,
            coverage_pct=None,
            planned_pct=None,
            total_weight=ZERO,
            measurable_weight=ZERO,
            unmeasurable_weight=ZERO,
            measurable_weight_pct=None,
            unit_breakdowns=unit_breakdowns,
            packages=tuple(pkg_results),
            has_measurable_packages=False,
            has_measurable_quantity=False,
            unmeasurable_package_count=0,
            unmeasurable_package_ids=(),
            actual_pct_scope="none",
            reason="Baseline has no active work packages included in rollup.",
        )

    if require_valid_weight_total:
        validate_weight_total([res.weight for _, res in included_active], tolerance=weight_tolerance)

    measurable = [
        res for _, res in included_active
        if res.has_measurable_quantity and res.actual_pct is not None and res.coverage_pct is not None
    ]
    unmeasurable = [
        res for _, res in included_active
        if not res.has_measurable_quantity
    ]
    measurable_weight = _q(sum((res.weight for res in measurable), ZERO), PCT_QUANT)
    unmeasurable_weight = _q(sum((res.weight for res in unmeasurable), ZERO), PCT_QUANT)
    measurable_weight_pct = (
        _q((measurable_weight / total_weight) * HUNDRED, PCT_QUANT)
        if total_weight > ZERO
        else None
    )
    unmeasurable_ids = tuple(res.work_package_id for res in unmeasurable)

    # Coverage always accounts for the entire approved rollup weight (unmeasurable => 0 coverage).
    weighted_coverage_all = sum(
        (res.weight * (res.coverage_pct or ZERO) for _, res in included_active),
        ZERO,
    )
    coverage_pct = (
        _q(weighted_coverage_all / total_weight, PCT_QUANT)
        if total_weight > ZERO
        else None
    )

    if not measurable or measurable_weight == ZERO:
        reason = (
            "No included active work packages have measurable baseline quantities."
            if not measurable
            else "Measurable work packages have zero total weight."
        )
        return ScopeCalculationResult(
            baseline_id=baseline_id,
            baseline_scope=baseline_scope,
            actual_pct=None,
            coverage_pct=coverage_pct,
            planned_pct=None,
            total_weight=total_weight,
            measurable_weight=measurable_weight,
            unmeasurable_weight=unmeasurable_weight,
            measurable_weight_pct=measurable_weight_pct,
            unit_breakdowns=unit_breakdowns,
            packages=tuple(pkg_results),
            has_measurable_packages=False,
            has_measurable_quantity=False,
            unmeasurable_package_count=len(unmeasurable),
            unmeasurable_package_ids=unmeasurable_ids,
            actual_pct_scope="none",
            reason=reason,
        )

    weighted_actual_measurable = sum(
        (res.weight * (res.actual_pct or ZERO) for res in measurable),
        ZERO,
    )
    return ScopeCalculationResult(
        baseline_id=baseline_id,
        baseline_scope=baseline_scope,
        actual_pct=_q(weighted_actual_measurable / measurable_weight, PCT_QUANT),
        coverage_pct=coverage_pct,
        planned_pct=None,
        total_weight=total_weight,
        measurable_weight=measurable_weight,
        unmeasurable_weight=unmeasurable_weight,
        measurable_weight_pct=measurable_weight_pct,
        unit_breakdowns=unit_breakdowns,
        packages=tuple(pkg_results),
        has_measurable_packages=True,
        has_measurable_quantity=True,
        unmeasurable_package_count=len(unmeasurable),
        unmeasurable_package_ids=unmeasurable_ids,
        actual_pct_scope="measurable_packages_only",
        reason=(
            f"{len(unmeasurable)} included active work package(s) are unmeasurable; "
            "actual_pct reflects measurable packages only."
            if unmeasurable
            else None
        ),
    )
