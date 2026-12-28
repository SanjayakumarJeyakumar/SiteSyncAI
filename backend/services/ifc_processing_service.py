"""Framework-independent IFC metadata extraction service powered by IfcOpenShell.

Extracts project metadata, units, spatial hierarchy, building storeys, elements,
property sets (Psets), quantity sets (Qto), and geometry-availability flags into
typed dataclasses that map cleanly onto ``BIMModelVersion``, ``BIMStorey``, and
``BIMElement`` without depending on FastAPI, SQLAlchemy, or GPU libraries.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import logging
import math
from pathlib import Path
import time
from typing import Any

import ifcopenshell
import ifcopenshell.util.element as ifc_element_util
import ifcopenshell.util.unit as ifc_unit_util

logger = logging.getLogger(__name__)


class IFCProcessingError(ValueError):
    """Raised when an IFC file cannot be opened or fails basic validation."""


@dataclass(frozen=True)
class ExtractedStorey:
    global_id: str
    name: str | None
    elevation: float | None
    sort_order: int


@dataclass(frozen=True)
class ExtractedElement:
    global_id: str
    ifc_class: str
    name: str | None
    tag: str | None
    storey_global_id: str | None
    has_geometry: bool
    bbox_json: dict[str, Any] | None = None
    properties_json: dict[str, Any] | None = None
    quantities_json: dict[str, Any] | None = None


@dataclass(frozen=True)
class IFCProjectMetadata:
    schema: str
    project_global_id: str | None
    project_name: str | None
    description: str | None
    phase: str | None
    length_unit_scale: float | None
    site_names: tuple[str, ...]
    building_names: tuple[str, ...]


@dataclass(frozen=True)
class ExtractedModelMetadata:
    project: IFCProjectMetadata
    storeys: tuple[ExtractedStorey, ...]
    elements: tuple[ExtractedElement, ...]
    element_count: int
    storey_count: int
    elements_with_geometry: int
    class_counts: dict[str, int]
    warnings: tuple[str, ...] = field(default_factory=tuple)
    parse_duration_ms: float = 0.0
    duplicate_global_ids: tuple[str, ...] = field(default_factory=tuple)


def _normalize_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _is_valid_global_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _json_safe(value: Any) -> Any:
    """Convert extracted IFC property/quantity values into strict JSON-safe types."""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return None
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return str(value)


# Column max lengths matching backend/models/bim.py (never silently truncated).
MAX_GLOBAL_ID_LENGTH = 64
MAX_IFC_CLASS_LENGTH = 100
MAX_NAME_LENGTH = 255
MAX_TAG_LENGTH = 128


def _validate_length(
    value: str | None,
    *,
    field_name: str,
    max_length: int,
    entity_label: str,
    warnings: list[str],
) -> bool:
    if value is not None and len(value) > max_length:
        warnings.append(
            f"Rejected {entity_label}: {field_name} length {len(value)} exceeds limit {max_length} "
            f"(original={value!r})"
        )
        return False
    return True


def _resolve_storey_global_id(
    entity: Any,
    storey_gids: set[str],
) -> str | None:
    """Resolve an element's containing IfcBuildingStorey by walking parent containers.

    Supports elements nested inside IfcSpace / IfcSpatialZone and uses a visited-set
    cycle guard so malformed cyclic relationships terminate cleanly.
    """
    visited: set[int] = set()
    current = entity
    while current is not None:
        obj_id = id(current)
        if obj_id in visited:
            return None
        visited.add(obj_id)

        try:
            if current is not entity and current.is_a("IfcBuildingStorey"):
                gid = _normalize_optional_str(getattr(current, "GlobalId", None))
                return gid if gid in storey_gids else None
        except Exception:
            return None

        next_parent = None
        try:
            next_parent = ifc_element_util.get_container(current)
        except Exception:
            next_parent = None

        if next_parent is None or id(next_parent) == obj_id:
            try:
                decomposes = getattr(current, "Decomposes", None) or ()
                for rel in decomposes:
                    candidate = getattr(rel, "RelatingObject", None)
                    if candidate is not None and id(candidate) not in visited:
                        next_parent = candidate
                        break
            except Exception:
                next_parent = None

        if next_parent is None or id(next_parent) in visited:
            return None
        current = next_parent
    return None


QUANTITY_TYPES_META_KEY = "__quantity_types__"


def _extract_quantity_type_metadata(entity: Any) -> dict[str, dict[str, dict[str, str | None]]]:
    """Read exact IFC quantity entity types (e.g. IfcQuantityLength) from IsDefinedBy.

    Never invents types or units; returns only metadata explicitly present on the
    ``IfcElementQuantity`` relationships.
    """
    meta: dict[str, dict[str, dict[str, str | None]]] = {}
    is_defined_by = getattr(entity, "IsDefinedBy", None) or ()
    for rel in is_defined_by:
        try:
            prop_def = getattr(rel, "RelatingPropertyDefinition", None)
            if prop_def is None or not prop_def.is_a("IfcElementQuantity"):
                continue
            set_name = _normalize_optional_str(getattr(prop_def, "Name", None))
            if not set_name:
                continue
            quantities = getattr(prop_def, "Quantities", None) or ()
            set_meta: dict[str, dict[str, str | None]] = {}
            for q in quantities:
                q_name = _normalize_optional_str(getattr(q, "Name", None))
                if not q_name:
                    continue
                q_type = str(q.is_a())
                raw_unit = getattr(q, "Unit", None)
                unit_name: str | None = None
                if raw_unit is not None:
                    unit_name = _normalize_optional_str(getattr(raw_unit, "Name", None))
                set_meta[q_name] = {
                    "ifc_type": q_type,
                    "unit": unit_name,
                }
            if set_meta:
                meta[set_name] = set_meta
        except Exception:
            continue
    return meta


def _extract_psets_and_qtos(
    entity: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """Extract Psets and Qto dicts in a single get_psets() pass without inventing values.

    Preserves exact IFC quantity entity types under ``quantities_json["__quantity_types__"]``
    while keeping all existing ``quantities_json[<set_name>][<prop_name>]`` numeric entries
    unchanged for backward compatibility.
    """
    try:
        all_sets = ifc_element_util.get_psets(entity) or {}
    except Exception as exc:
        return None, None, f"Failed to extract psets/qtos for {entity.is_a()}: {exc}"

    psets: dict[str, Any] = {}
    qtos: dict[str, Any] = {}
    for set_name, entries in all_sets.items():
        if not isinstance(entries, dict):
            continue
        cleaned = {
            str(k): _json_safe(v)
            for k, v in entries.items()
            if k != "id"
        }
        if not cleaned:
            continue
        name_str = str(set_name)
        if name_str.startswith("Qto_") or name_str.startswith("BaseQuantities"):
            qtos[name_str] = cleaned
        else:
            psets[name_str] = cleaned

    if qtos:
        qty_meta = _extract_quantity_type_metadata(entity)
        # Keep only metadata for sets actually present in qtos.
        filtered_meta = {
            set_name: props
            for set_name, props in qty_meta.items()
            if set_name in qtos and props
        }
        if filtered_meta:
            qtos[QUANTITY_TYPES_META_KEY] = filtered_meta

    return (psets or None), (qtos or None), None


def _extract_storeys(
    model: Any,
    warnings: list[str],
) -> tuple[tuple[ExtractedStorey, ...], set[str]]:
    raw_storeys: list[tuple[str, str | None, float | None]] = []
    seen: set[str] = set()

    for storey in model.by_type("IfcBuildingStorey"):
        gid = getattr(storey, "GlobalId", None)
        if not _is_valid_global_id(gid):
            warnings.append("Skipped IfcBuildingStorey with missing or blank GlobalId.")
            continue
        gid = gid.strip()
        name = _normalize_optional_str(getattr(storey, "Name", None))
        if not _validate_length(
            gid,
            field_name="global_id",
            max_length=MAX_GLOBAL_ID_LENGTH,
            entity_label="IfcBuildingStorey",
            warnings=warnings,
        ) or not _validate_length(
            name,
            field_name="name",
            max_length=MAX_NAME_LENGTH,
            entity_label=f"IfcBuildingStorey({gid})",
            warnings=warnings,
        ):
            continue
        if gid in seen:
            warnings.append(f"Duplicate IfcBuildingStorey GlobalId skipped: {gid}")
            continue
        seen.add(gid)

        raw_elev = getattr(storey, "Elevation", None)
        elevation: float | None = None
        if isinstance(raw_elev, (int, float)) and math.isfinite(float(raw_elev)):
            elevation = float(raw_elev)

        raw_storeys.append((gid, name, elevation))

    raw_storeys.sort(key=lambda item: (item[2] is None, item[2] or 0.0, item[1] or "", item[0]))
    storeys = tuple(
        ExtractedStorey(
            global_id=gid,
            name=name,
            elevation=elevation,
            sort_order=idx,
        )
        for idx, (gid, name, elevation) in enumerate(raw_storeys)
    )
    return storeys, seen


def extract_ifc_metadata_from_model(
    model: Any,
    *,
    parse_duration_ms: float = 0.0,
) -> ExtractedModelMetadata:
    """Extract structured BIM metadata from an already-opened IfcOpenShell model."""
    warnings: list[str] = []
    duplicate_gids: list[str] = []

    schema = str(getattr(model, "schema", "") or "UNKNOWN")

    projects = list(model.by_type("IfcProject"))
    first_project = projects[0] if projects else None
    if len(projects) > 1:
        warnings.append(f"Model contains {len(projects)} IfcProject entities; using the first.")

    try:
        raw_scale = ifc_unit_util.calculate_unit_scale(model)
        length_unit_scale = (
            float(raw_scale)
            if isinstance(raw_scale, (int, float)) and math.isfinite(float(raw_scale))
            else None
        )
    except Exception as exc:
        length_unit_scale = None
        warnings.append(f"Could not determine length unit scale: {exc}")

    site_names = tuple(
        sorted(
            name
            for s in model.by_type("IfcSite")
            if (name := _normalize_optional_str(getattr(s, "Name", None))) is not None
        )
    )
    building_names = tuple(
        sorted(
            name
            for b in model.by_type("IfcBuilding")
            if (name := _normalize_optional_str(getattr(b, "Name", None))) is not None
        )
    )

    project_meta = IFCProjectMetadata(
        schema=schema,
        project_global_id=(
            _normalize_optional_str(getattr(first_project, "GlobalId", None))
            if first_project is not None
            else None
        ),
        project_name=(
            _normalize_optional_str(getattr(first_project, "Name", None))
            if first_project is not None
            else None
        ),
        description=(
            _normalize_optional_str(getattr(first_project, "Description", None))
            if first_project is not None
            else None
        ),
        phase=(
            _normalize_optional_str(getattr(first_project, "Phase", None))
            if first_project is not None
            else None
        ),
        length_unit_scale=length_unit_scale,
        site_names=site_names,
        building_names=building_names,
    )

    storeys, storey_gids = _extract_storeys(model, warnings)

    seen_element_gids: set[str] = set()
    elements: list[ExtractedElement] = []
    class_counter: Counter[str] = Counter()
    elements_with_geometry = 0

    for entity in model.by_type("IfcProduct"):
        try:
            ifc_class = str(entity.is_a())
            gid = getattr(entity, "GlobalId", None)
            if not _is_valid_global_id(gid):
                warnings.append(f"Skipped {ifc_class} with missing or blank GlobalId.")
                continue
            gid = gid.strip()
            name = _normalize_optional_str(getattr(entity, "Name", None))
            tag = _normalize_optional_str(getattr(entity, "Tag", None))
            if (
                not _validate_length(
                    gid,
                    field_name="global_id",
                    max_length=MAX_GLOBAL_ID_LENGTH,
                    entity_label=ifc_class,
                    warnings=warnings,
                )
                or not _validate_length(
                    ifc_class,
                    field_name="ifc_class",
                    max_length=MAX_IFC_CLASS_LENGTH,
                    entity_label=f"{ifc_class}({gid})",
                    warnings=warnings,
                )
                or not _validate_length(
                    name,
                    field_name="name",
                    max_length=MAX_NAME_LENGTH,
                    entity_label=f"{ifc_class}({gid})",
                    warnings=warnings,
                )
                or not _validate_length(
                    tag,
                    field_name="tag",
                    max_length=MAX_TAG_LENGTH,
                    entity_label=f"{ifc_class}({gid})",
                    warnings=warnings,
                )
            ):
                continue
            if gid in seen_element_gids:
                duplicate_gids.append(gid)
                warnings.append(f"Duplicate element GlobalId detected and skipped: {gid} ({ifc_class})")
                continue
            seen_element_gids.add(gid)

            storey_gid = _resolve_storey_global_id(entity, storey_gids)

            has_geometry = getattr(entity, "Representation", None) is not None
            if has_geometry:
                elements_with_geometry += 1

            psets, qtos, pset_warning = _extract_psets_and_qtos(entity)
            if pset_warning:
                warnings.append(pset_warning)

            elements.append(
                ExtractedElement(
                    global_id=gid,
                    ifc_class=ifc_class,
                    name=name,
                    tag=tag,
                    storey_global_id=storey_gid,
                    has_geometry=has_geometry,
                    bbox_json=None,
                    properties_json=psets,
                    quantities_json=qtos,
                )
            )
            class_counter[ifc_class] += 1
        except Exception as exc:
            warnings.append(f"Failed to extract element: {exc}")

    elements.sort(key=lambda el: (el.ifc_class, el.global_id))

    return ExtractedModelMetadata(
        project=project_meta,
        storeys=storeys,
        elements=tuple(elements),
        element_count=len(elements),
        storey_count=len(storeys),
        elements_with_geometry=elements_with_geometry,
        class_counts=dict(sorted(class_counter.items())),
        warnings=tuple(warnings),
        parse_duration_ms=round(parse_duration_ms, 2),
        duplicate_global_ids=tuple(duplicate_gids),
    )


def extract_ifc_metadata(ifc_path: str | Path) -> ExtractedModelMetadata:
    """Open an IFC file from disk and extract structured BIM metadata."""
    path = Path(ifc_path)
    if not path.is_file():
        raise IFCProcessingError(f"IFC file does not exist: {path}")

    t0 = time.perf_counter()
    try:
        model = ifcopenshell.open(str(path))
    except Exception as exc:
        raise IFCProcessingError(f"Failed to parse IFC file {path.name}: {exc}") from exc
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    return extract_ifc_metadata_from_model(model, parse_duration_ms=elapsed_ms)


_GLB_MAGIC = b"glTF"
_GLB_JSON_CHUNK_TYPE = 0x4E4F534A
_GLB_BIN_CHUNK_TYPE = 0x004E4942
_GLTF_FLOAT_COMPONENT_TYPE = 5126


@dataclass(frozen=True)
class GLBValidationResult:
    valid: bool
    file_size: int
    gltf_version: int
    node_count: int
    mesh_count: int
    node_names: tuple[str, ...]
    errors: tuple[str, ...] = field(default_factory=tuple)
    duplicate_node_names: tuple[str, ...] = field(default_factory=tuple)
    missing_identity_nodes: tuple[int, ...] = field(default_factory=tuple)
    unexpected_node_names: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class GLBExportResult:
    output_path: str
    file_size: int
    sha256: str
    schema: str
    exported_shape_count: int
    node_count: int
    mesh_count: int
    node_names: tuple[str, ...]
    unmapped_node_names: tuple[str, ...]
    geometry_status: str
    warnings: tuple[str, ...] = field(default_factory=tuple)
    export_duration_ms: float = 0.0


def validate_glb_file(
    glb_path: str | Path,
    *,
    require_geometry: bool = False,
    expected_global_ids: set[str] | None = None,
) -> GLBValidationResult:
    """Structurally validate a glTF 2.0 binary (GLB) file using stdlib struct/json.

    Checks header, JSON chunk, BIN chunk bounds, bufferView/accessor offsets,
    finite float32 POSITION vertex data, and mesh-node GlobalId identity integrity.
    """
    import json
    import struct

    path = Path(glb_path)
    if not path.is_file():
        return GLBValidationResult(False, 0, 0, 0, 0, (), ("GLB file does not exist.",))

    data = path.read_bytes()
    size = len(data)
    if size < 20:
        return GLBValidationResult(False, size, 0, 0, 0, (), ("GLB file is empty or truncated.",))

    magic, version, total_length = struct.unpack_from("<4sII", data, 0)
    if magic != _GLB_MAGIC:
        return GLBValidationResult(False, size, version, 0, 0, (), (f"Invalid GLB magic: {magic!r}.",))
    if version != 2:
        return GLBValidationResult(False, size, version, 0, 0, (), (f"Unsupported glTF version: {version}.",))
    if total_length != size:
        return GLBValidationResult(
            False,
            size,
            version,
            0,
            0,
            (),
            (f"GLB declared length {total_length} does not match actual size {size}.",),
        )

    json_chunk_len, chunk_type = struct.unpack_from("<II", data, 12)
    if chunk_type != _GLB_JSON_CHUNK_TYPE:
        return GLBValidationResult(False, size, version, 0, 0, (), ("First GLB chunk is not JSON.",))
    json_end = 20 + json_chunk_len
    if json_end > size:
        return GLBValidationResult(False, size, version, 0, 0, (), ("GLB JSON chunk exceeds file bounds.",))

    try:
        gltf = json.loads(data[20:json_end].decode("utf-8"))
    except Exception as exc:
        return GLBValidationResult(False, size, version, 0, 0, (), (f"Invalid GLB JSON chunk: {exc}",))

    if not isinstance(gltf, dict):
        return GLBValidationResult(False, size, version, 0, 0, (), ("GLB JSON root is not an object.",))

    # Locate optional BIN chunk immediately following JSON chunk.
    bin_offset = 0
    bin_len = 0
    if json_end < size:
        if json_end + 8 > size:
            return GLBValidationResult(False, size, version, 0, 0, (), ("Truncated GLB BIN chunk header.",))
        b_len, b_type = struct.unpack_from("<II", data, json_end)
        if b_type != _GLB_BIN_CHUNK_TYPE:
            return GLBValidationResult(False, size, version, 0, 0, (), (f"Unexpected second GLB chunk type: {b_type:#x}.",))
        bin_offset = json_end + 8
        bin_len = b_len
        if bin_offset + bin_len > size:
            return GLBValidationResult(False, size, version, 0, 0, (), ("GLB BIN chunk exceeds file bounds.",))

    nodes = gltf.get("nodes") or []
    meshes = gltf.get("meshes") or []
    accessors = gltf.get("accessors") or []
    buffer_views = gltf.get("bufferViews") or []
    errors: list[str] = []

    if not isinstance(nodes, list) or not isinstance(meshes, list):
        return GLBValidationResult(False, size, version, 0, 0, (), ("Invalid nodes/meshes structure.",))

    # Validate bufferView bounds against BIN chunk length.
    for bv_idx, bv in enumerate(buffer_views):
        if not isinstance(bv, dict):
            errors.append(f"bufferView {bv_idx} is not an object.")
            continue
        bv_off = bv.get("byteOffset", 0)
        bv_length = bv.get("byteLength")
        if not isinstance(bv_off, int) or bv_off < 0 or not isinstance(bv_length, int) or bv_length < 0:
            errors.append(f"bufferView {bv_idx} has invalid byteOffset/byteLength.")
            continue
        if bin_len > 0 and bv_off + bv_length > bin_len:
            errors.append(
                f"bufferView {bv_idx} range [{bv_off}, {bv_off + bv_length}) exceeds BIN chunk size {bin_len}."
            )

    seen_names: set[str] = set()
    duplicate_names: list[str] = []
    missing_identity: list[int] = []
    node_names_list: list[str] = []

    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        has_mesh = "mesh" in node
        if has_mesh:
            m_idx = node["mesh"]
            if not isinstance(m_idx, int) or m_idx < 0 or m_idx >= len(meshes):
                errors.append(f"Node {idx} references invalid mesh index {m_idx!r}.")
        raw_name = node.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            name = raw_name.strip()
            node_names_list.append(name)
            if name in seen_names:
                duplicate_names.append(name)
                errors.append(f"Duplicate GLB node name: {name!r}.")
            else:
                seen_names.add(name)
        elif has_mesh:
            missing_identity.append(idx)
            errors.append(f"Mesh-bearing node {idx} has missing or empty name.")

    position_accessor_indices: set[int] = set()
    for m_idx, mesh in enumerate(meshes):
        prims = mesh.get("primitives") if isinstance(mesh, dict) else None
        if not isinstance(prims, list):
            errors.append(f"Mesh {m_idx} missing primitives list.")
            continue
        for prim in prims:
            attrs = prim.get("attributes") if isinstance(prim, dict) else None
            if not isinstance(attrs, dict) or "POSITION" not in attrs:
                errors.append(f"Mesh {m_idx} primitive missing POSITION attribute.")
                continue
            pos_idx = attrs["POSITION"]
            if not isinstance(pos_idx, int) or pos_idx < 0 or pos_idx >= len(accessors):
                errors.append(f"Mesh {m_idx} references invalid POSITION accessor {pos_idx!r}.")
            else:
                position_accessor_indices.add(pos_idx)

    for a_idx, acc in enumerate(accessors):
        if not isinstance(acc, dict):
            continue
        bv_idx = acc.get("bufferView")
        if bv_idx is not None:
            if not isinstance(bv_idx, int) or bv_idx < 0 or bv_idx >= len(buffer_views):
                errors.append(f"Accessor {a_idx} references invalid bufferView {bv_idx!r}.")
        for bound_key in ("min", "max"):
            bounds = acc.get(bound_key)
            if isinstance(bounds, list):
                for val in bounds:
                    if isinstance(val, (int, float)) and not math.isfinite(float(val)):
                        errors.append(f"Accessor {a_idx} has non-finite {bound_key} value.")

        # Scan raw float32 VEC3 POSITION vertex bytes for NaN/Infinity.
        if (
            a_idx in position_accessor_indices
            and bin_len > 0
            and acc.get("componentType") == _GLTF_FLOAT_COMPONENT_TYPE
            and acc.get("type") == "VEC3"
            and isinstance(bv_idx, int)
            and 0 <= bv_idx < len(buffer_views)
        ):
            bv = buffer_views[bv_idx]
            bv_off = bv.get("byteOffset", 0)
            bv_length = bv.get("byteLength", 0)
            acc_off = acc.get("byteOffset", 0)
            count = acc.get("count", 0)
            stride = bv.get("byteStride") or 12
            if (
                isinstance(acc_off, int)
                and acc_off >= 0
                and isinstance(count, int)
                and count > 0
                and isinstance(stride, int)
                and stride >= 12
            ):
                needed = acc_off + (count - 1) * stride + 12
                if needed > bv_length:
                    errors.append(f"POSITION accessor {a_idx} exceeds bufferView {bv_idx} bounds.")
                else:
                    base = bin_offset + bv_off + acc_off
                    for v_i in range(count):
                        x, y, z = struct.unpack_from("<fff", data, base + v_i * stride)
                        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                            errors.append(f"POSITION accessor {a_idx} contains non-finite vertex at index {v_i}.")
                            break

    unexpected: list[str] = []
    if expected_global_ids is not None:
        unexpected = [name for name in node_names_list if name not in expected_global_ids]
        if unexpected:
            errors.append(f"{len(unexpected)} unexpected GLB node names not in expected GlobalIds.")

    if require_geometry and len(meshes) == 0:
        errors.append("GLB contains zero meshes.")

    return GLBValidationResult(
        valid=len(errors) == 0,
        file_size=size,
        gltf_version=version,
        node_count=len(nodes),
        mesh_count=len(meshes),
        node_names=tuple(node_names_list),
        errors=tuple(errors),
        duplicate_node_names=tuple(duplicate_names),
        missing_identity_nodes=tuple(missing_identity),
        unexpected_node_names=tuple(unexpected),
    )


def export_ifc_to_glb(
    ifc_path: str | Path,
    output_glb_path: str | Path,
    *,
    expected_global_ids: set[str] | None = None,
) -> GLBExportResult:
    """Export an IFC file to glTF 2.0 binary (GLB) using native IfcOpenShell serializer."""
    import hashlib
    import ifcopenshell.geom as ifc_geom

    src = Path(ifc_path)
    out = Path(output_glb_path)
    if not src.is_file():
        raise IFCProcessingError(f"IFC file does not exist: {src}")

    out.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    warnings: list[str] = []

    try:
        model = ifcopenshell.open(str(src))
    except Exception as exc:
        raise IFCProcessingError(f"Failed to open IFC file for GLB export {src.name}: {exc}") from exc

    schema = str(getattr(model, "schema", "") or "UNKNOWN")
    settings = ifc_geom.settings()
    settings.set("use-element-guids", True)

    serializer = None
    exported_shape_count = 0
    try:
        serializer = ifc_geom.serializers.glb(str(out), settings)
        serializer.setFile(model)
        serializer.writeHeader()

        iterator = ifc_geom.iterator(settings, model)
        if iterator.initialize():
            while True:
                try:
                    shape = iterator.get()
                    serializer.write(shape)
                    exported_shape_count += 1
                except Exception as elem_exc:
                    warnings.append(f"Skipped element during GLB export: {elem_exc}")
                if not iterator.next():
                    break

        serializer.finalize()
    except Exception as exc:
        raise IFCProcessingError(f"GLB export failed for {src.name}: {exc}") from exc
    finally:
        # Release C++ serializer handle immediately to avoid Windows WinError 32.
        del serializer

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if exported_shape_count == 0:
        return GLBExportResult(
            output_path=str(out),
            file_size=out.stat().st_size if out.is_file() else 0,
            sha256="",
            schema=schema,
            exported_shape_count=0,
            node_count=0,
            mesh_count=0,
            node_names=(),
            unmapped_node_names=(),
            geometry_status="none",
            warnings=tuple(warnings),
            export_duration_ms=round(elapsed_ms, 2),
        )

    validation = validate_glb_file(out, require_geometry=True)
    if not validation.valid:
        raise IFCProcessingError(f"Exported GLB failed validation: {'; '.join(validation.errors)}")

    unmapped: list[str] = []
    if expected_global_ids is not None:
        unmapped = [name for name in validation.node_names if name not in expected_global_ids]
        if unmapped:
            warnings.append(f"{len(unmapped)} GLB node names did not match extracted BIMElement GlobalIds.")

    digest = hashlib.sha256()
    with open(out, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)

    geometry_status = "partial" if warnings and unmapped else "ready"
    return GLBExportResult(
        output_path=str(out),
        file_size=validation.file_size,
        sha256=digest.hexdigest().lower(),
        schema=schema,
        exported_shape_count=exported_shape_count,
        node_count=validation.node_count,
        mesh_count=validation.mesh_count,
        node_names=validation.node_names,
        unmapped_node_names=tuple(unmapped),
        geometry_status=geometry_status,
        warnings=tuple(warnings),
        export_duration_ms=round(elapsed_ms, 2),
    )
