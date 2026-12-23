"""Standalone detection coordinate restoration and cross-tile duplicate analysis.

Phase C Step 3 utility. Does NOT modify production services, run model
inference, or touch the database/storage.

Verified repository coordinate contracts:
- ``other_scripts/image_tiling.py``:
  ``Tile(tile_id, x, y, width, height)`` anchors tiles in original-image pixels.
- ``backend/services/grounding_dino_service.py``:
  Internally converts GroundingDINO normalized ``(cx, cy, w, h)`` predictions to
  absolute pixel corner boxes ``{"x1", "y1", "x2", "y2"}`` with ``confidence``
  and ``object_id`` (int), after per-class ``torchvision.ops.nms(iou=0.50)``.
- ``backend/services/construction_vision_pipeline.py``:
  Stores ``results.json`` entries with ``bounding_box`` (absolute pixel
  ``{"x1", "y1", "x2", "y2"}``), ``detection_confidence``, and string
  ``object_id`` (e.g. ``"object_001"``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Literal

from other_scripts.image_tiling import Tile

CoordinateFormat = Literal["xyxy_abs", "xyxy_norm", "cxcywh_norm"]
BoundingBox = dict[str, float]


@dataclass(frozen=True)
class GlobalDetection:
    """A tile detection restored into original-image pixel coordinates."""

    detection_id: str
    source_tile_id: str
    source_object_id: str | int | None
    label: str
    normalized_label: str
    confidence: float
    box: BoundingBox
    tile_box: BoundingBox
    tile_origin: tuple[int, int]
    tile_size: tuple[int, int]
    coordinate_format: CoordinateFormat
    was_clipped: bool = False
    touches_tile_boundary: bool = False
    touches_image_boundary: bool = False

    @property
    def area(self) -> float:
        return box_area(self.box)


@dataclass(frozen=True)
class MergedDetection:
    """A single output detection produced by a duplicate-matching strategy."""

    merged_id: str
    strategy: str
    label: str
    normalized_label: str
    confidence: float
    box: BoundingBox
    source_tile_ids: tuple[str, ...]
    source_detection_ids: tuple[str, ...]
    member_confidences: tuple[float, ...]
    merged_from_count: int
    merge_reason: str
    members: tuple[GlobalDetection, ...] = field(default_factory=tuple, repr=False)


def _is_finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def normalize_label(label: str) -> str:
    """Normalize a detection label for case- and whitespace-insensitive matching."""
    return " ".join(label.strip().lower().split())


def box_area(box: BoundingBox) -> float:
    """Return the pixel area of an ``{x1, y1, x2, y2}`` box."""
    return max(0.0, float(box["x2"]) - float(box["x1"])) * max(
        0.0, float(box["y2"]) - float(box["y1"])
    )


def compute_intersection_area(box_a: BoundingBox, box_b: BoundingBox) -> float:
    """Return the intersection area of two ``{x1, y1, x2, y2}`` boxes."""
    ix1 = max(float(box_a["x1"]), float(box_b["x1"]))
    iy1 = max(float(box_a["y1"]), float(box_b["y1"]))
    ix2 = min(float(box_a["x2"]), float(box_b["x2"]))
    iy2 = min(float(box_a["y2"]), float(box_b["y2"]))
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    return (ix2 - ix1) * (iy2 - iy1)


def compute_iou(box_a: BoundingBox, box_b: BoundingBox) -> float:
    """Return Intersection over Union (IoU) in ``[0.0, 1.0]``."""
    inter = compute_intersection_area(box_a, box_b)
    if inter <= 0.0:
        return 0.0
    area_a = box_area(box_a)
    area_b = box_area(box_b)
    union = area_a + area_b - inter
    if union <= 0.0:
        return 0.0
    return inter / union


def compute_io_min(box_a: BoundingBox, box_b: BoundingBox) -> float:
    """Return containment ratio: ``intersection / min(area_a, area_b)``."""
    inter = compute_intersection_area(box_a, box_b)
    if inter <= 0.0:
        return 0.0
    smaller = min(box_area(box_a), box_area(box_b))
    if smaller <= 0.0:
        return 0.0
    return inter / smaller


def compute_center(box: BoundingBox) -> tuple[float, float]:
    """Return the ``(cx, cy)`` center of a bounding box."""
    return (
        (float(box["x1"]) + float(box["x2"])) / 2.0,
        (float(box["y1"]) + float(box["y2"])) / 2.0,
    )


def _extract_raw_box(detection: dict[str, Any]) -> dict[str, Any] | list[Any] | tuple[Any, ...]:
    if "box" in detection:
        return detection["box"]
    if "bounding_box" in detection:
        return detection["bounding_box"]
    raise ValueError("Detection must contain a 'box' or 'bounding_box' field.")


def _extract_confidence(detection: dict[str, Any]) -> float:
    if "confidence" in detection and detection["confidence"] is not None:
        value = detection["confidence"]
    elif "detection_confidence" in detection and detection["detection_confidence"] is not None:
        value = detection["detection_confidence"]
    else:
        raise ValueError("Detection must contain a 'confidence' or 'detection_confidence' field.")

    if not _is_finite_number(value):
        raise ValueError(f"Confidence must be a finite number, got {value!r}")
    conf = float(value)
    if not (0.0 <= conf <= 1.0):
        raise ValueError(f"Confidence must be in [0.0, 1.0], got {conf!r}")
    return conf


def _extract_label(detection: dict[str, Any]) -> str:
    label = detection.get("label")
    if not isinstance(label, str) or not label.strip():
        raise ValueError(f"Detection label must be a non-empty string, got {label!r}")
    return label.strip()


def _parse_raw_box_to_tile_xyxy(
    raw_box: dict[str, Any] | list[Any] | tuple[Any, ...],
    tile_width: int,
    tile_height: int,
    coordinate_format: CoordinateFormat,
) -> BoundingBox:
    """Convert a supported box representation into tile-relative pixel xyxy."""
    if coordinate_format not in ("xyxy_abs", "xyxy_norm", "cxcywh_norm"):
        raise ValueError(f"Unsupported coordinate_format: {coordinate_format!r}")

    if coordinate_format in ("xyxy_abs", "xyxy_norm"):
        if isinstance(raw_box, dict):
            missing = [k for k in ("x1", "y1", "x2", "y2") if k not in raw_box]
            if missing:
                raise ValueError(f"Bounding box missing keys: {missing}")
            vals = (raw_box["x1"], raw_box["y1"], raw_box["x2"], raw_box["y2"])
        elif isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
            vals = tuple(raw_box)
        else:
            raise ValueError(f"Invalid xyxy box structure: {raw_box!r}")

        if not all(_is_finite_number(v) for v in vals):
            raise ValueError(f"Bounding box coordinates must be finite numbers: {vals!r}")
        x1, y1, x2, y2 = (float(v) for v in vals)

        if coordinate_format == "xyxy_norm":
            if not (0.0 <= x1 <= 1.0 and 0.0 <= x2 <= 1.0 and 0.0 <= y1 <= 1.0 and 0.0 <= y2 <= 1.0):
                raise ValueError(f"Normalized xyxy coordinates must be in [0, 1]: {vals!r}")
            x1 *= tile_width
            x2 *= tile_width
            y1 *= tile_height
            y2 *= tile_height
    else:
        if isinstance(raw_box, dict):
            missing = [k for k in ("cx", "cy", "w", "h") if k not in raw_box]
            if missing:
                raise ValueError(f"cxcywh box missing keys: {missing}")
            vals = (raw_box["cx"], raw_box["cy"], raw_box["w"], raw_box["h"])
        elif isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
            vals = tuple(raw_box)
        else:
            raise ValueError(f"Invalid cxcywh_norm box structure: {raw_box!r}")

        if not all(_is_finite_number(v) for v in vals):
            raise ValueError(f"cxcywh_norm coordinates must be finite numbers: {vals!r}")
        cx, cy, w, h = (float(v) for v in vals)
        if w <= 0.0 or h <= 0.0:
            raise ValueError(f"cxcywh_norm width and height must be positive: {(w, h)!r}")
        if not (0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0 and w <= 1.0 and h <= 1.0):
            raise ValueError(f"cxcywh_norm values must be in [0, 1]: {vals!r}")

        x1 = (cx - w / 2.0) * tile_width
        y1 = (cy - h / 2.0) * tile_height
        x2 = (cx + w / 2.0) * tile_width
        y2 = (cy + h / 2.0) * tile_height

    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"Bounding box is degenerate or inverted: {(x1, y1, x2, y2)!r}")

    return {
        "x1": round(x1, 2),
        "y1": round(y1, 2),
        "x2": round(x2, 2),
        "y2": round(y2, 2),
    }


def _touches_edge(
    box: BoundingBox,
    width: int,
    height: int,
    tolerance_px: float = 2.0,
) -> bool:
    """Return True if a box lies within ``tolerance_px`` of any rectangle edge."""
    return (
        box["x1"] <= tolerance_px
        or box["y1"] <= tolerance_px
        or box["x2"] >= float(width) - tolerance_px
        or box["y2"] >= float(height) - tolerance_px
    )


def _touches_internal_tile_boundary(
    tile_box: BoundingBox,
    tile: Tile,
    image_width: int,
    image_height: int,
    tolerance_px: float = 2.0,
) -> bool:
    """Return True if a tile-relative box touches an edge that borders another tile."""
    touches_left = tile.x > 0 and tile_box["x1"] <= tolerance_px
    touches_top = tile.y > 0 and tile_box["y1"] <= tolerance_px
    touches_right = tile.x2 < image_width and tile_box["x2"] >= float(tile.width) - tolerance_px
    touches_bottom = tile.y2 < image_height and tile_box["y2"] >= float(tile.height) - tolerance_px
    return touches_left or touches_top or touches_right or touches_bottom


def restore_detection(
    detection: dict[str, Any],
    tile: Tile,
    image_width: int,
    image_height: int,
    coordinate_format: CoordinateFormat = "xyxy_abs",
    detection_id: str | None = None,
    edge_tolerance_px: float = 2.0,
) -> GlobalDetection:
    """Transform one tile-relative detection into original-image pixel coordinates."""
    if not isinstance(tile, Tile):
        raise TypeError(f"Expected Tile instance, got {type(tile).__name__}")
    if image_width <= 0 or image_height <= 0:
        raise ValueError(f"Invalid image dimensions: {(image_width, image_height)!r}")
    if tile.width <= 0 or tile.height <= 0:
        raise ValueError(f"Invalid tile dimensions: {(tile.width, tile.height)!r}")
    if tile.x < 0 or tile.y < 0 or tile.x2 > image_width or tile.y2 > image_height:
        raise ValueError(
            f"Tile {tile.tile_id} bounds {tile.box} exceed image {(image_width, image_height)}"
        )

    label = _extract_label(detection)
    confidence = _extract_confidence(detection)
    raw_box = _extract_raw_box(detection)
    tile_box = _parse_raw_box_to_tile_xyxy(
        raw_box,
        tile_width=tile.width,
        tile_height=tile.height,
        coordinate_format=coordinate_format,
    )

    # Restore into original-image coordinates and clip to image boundaries.
    raw_gx1 = tile_box["x1"] + tile.x
    raw_gy1 = tile_box["y1"] + tile.y
    raw_gx2 = tile_box["x2"] + tile.x
    raw_gy2 = tile_box["y2"] + tile.y

    gx1 = float(max(0.0, min(raw_gx1, float(image_width))))
    gy1 = float(max(0.0, min(raw_gy1, float(image_height))))
    gx2 = float(max(0.0, min(raw_gx2, float(image_width))))
    gy2 = float(max(0.0, min(raw_gy2, float(image_height))))

    was_clipped = (
        gx1 != raw_gx1 or gy1 != raw_gy1 or gx2 != raw_gx2 or gy2 != raw_gy2
    )

    if gx2 <= gx1 or gy2 <= gy1:
        raise ValueError(
            f"Restored bounding box is degenerate after clipping: {(gx1, gy1, gx2, gy2)!r}"
        )

    global_box: BoundingBox = {
        "x1": round(gx1, 2),
        "y1": round(gy1, 2),
        "x2": round(gx2, 2),
        "y2": round(gy2, 2),
    }

    source_object_id = detection.get("object_id")
    resolved_id = (
        detection_id
        if detection_id is not None
        else f"{tile.tile_id}:{source_object_id if source_object_id is not None else 'det'}"
    )

    return GlobalDetection(
        detection_id=resolved_id,
        source_tile_id=tile.tile_id,
        source_object_id=source_object_id,
        label=label,
        normalized_label=normalize_label(label),
        confidence=confidence,
        box=global_box,
        tile_box=tile_box,
        tile_origin=(tile.x, tile.y),
        tile_size=(tile.width, tile.height),
        coordinate_format=coordinate_format,
        was_clipped=was_clipped,
        touches_tile_boundary=_touches_internal_tile_boundary(
            tile_box,
            tile=tile,
            image_width=image_width,
            image_height=image_height,
            tolerance_px=edge_tolerance_px,
        ),
        touches_image_boundary=_touches_edge(
            global_box,
            width=image_width,
            height=image_height,
            tolerance_px=edge_tolerance_px,
        ),
    )


def restore_tile_detections(
    detections: list[dict[str, Any]],
    tile: Tile,
    image_width: int,
    image_height: int,
    coordinate_format: CoordinateFormat = "xyxy_abs",
    skip_invalid: bool = False,
) -> tuple[list[GlobalDetection], list[str]]:
    """Restore all detections from one tile.

    Returns ``(restored_detections, error_messages)``.
    Raises on the first invalid detection unless ``skip_invalid=True``.
    """
    restored: list[GlobalDetection] = []
    errors: list[str] = []

    for idx, det in enumerate(detections, start=1):
        det_id = f"{tile.tile_id}:{det.get('object_id', idx)}"
        try:
            restored.append(
                restore_detection(
                    det,
                    tile=tile,
                    image_width=image_width,
                    image_height=image_height,
                    coordinate_format=coordinate_format,
                    detection_id=det_id,
                )
            )
        except (ValueError, TypeError) as exc:
            if not skip_invalid:
                raise
            errors.append(f"{det_id}: {exc}")

    return restored, errors


def _build_merged_detection(
    members: list[GlobalDetection],
    strategy: str,
    merged_index: int,
    merge_reason: str,
) -> MergedDetection:
    # Representative is the highest-confidence member (deterministic tie-break by area, then id).
    representative = max(
        members,
        key=lambda d: (d.confidence, d.area, d.detection_id),
    )
    source_tile_ids = tuple(dict.fromkeys(d.source_tile_id for d in members))
    source_detection_ids = tuple(d.detection_id for d in members)
    member_confidences = tuple(round(d.confidence, 4) for d in members)

    return MergedDetection(
        merged_id=f"merged_{merged_index:03d}",
        strategy=strategy,
        label=representative.label,
        normalized_label=representative.normalized_label,
        confidence=representative.confidence,
        box=dict(representative.box),
        source_tile_ids=source_tile_ids,
        source_detection_ids=source_detection_ids,
        member_confidences=member_confidences,
        merged_from_count=len(members),
        merge_reason=merge_reason,
        members=tuple(members),
    )


def _greedy_cluster(
    detections: list[GlobalDetection],
    strategy: str,
    should_merge_fn,
) -> list[MergedDetection]:
    """Order detections by confidence (desc) and greedily attach matches to the anchor."""
    ordered = sorted(
        detections,
        key=lambda d: (-d.confidence, -d.area, d.detection_id),
    )
    clusters: list[tuple[list[GlobalDetection], str]] = []

    for det in ordered:
        matched = False
        for idx, (members, reason) in enumerate(clusters):
            anchor = members[0]
            decision = should_merge_fn(anchor, det, members)
            if decision is not None:
                members.append(det)
                if reason == "single":
                    clusters[idx] = (members, decision)
                matched = True
                break
        if not matched:
            clusters.append(([det], "single"))

    return [
        _build_merged_detection(members, strategy=strategy, merged_index=i, merge_reason=reason)
        for i, (members, reason) in enumerate(clusters, start=1)
    ]


def match_iou_only(
    detections: list[GlobalDetection],
    iou_threshold: float = 0.50,
) -> list[MergedDetection]:
    """Strategy 1: Class-agnostic greedy IoU matching."""
    def _should_merge(anchor: GlobalDetection, candidate: GlobalDetection, _members):
        if compute_iou(anchor.box, candidate.box) >= iou_threshold:
            return f"iou>={iou_threshold:.2f} (class-agnostic)"
        return None

    return _greedy_cluster(detections, strategy="iou_only", should_merge_fn=_should_merge)


def match_class_aware_iou(
    detections: list[GlobalDetection],
    iou_threshold: float = 0.50,
) -> list[MergedDetection]:
    """Strategy 2: Class-aware greedy IoU matching."""
    def _should_merge(anchor: GlobalDetection, candidate: GlobalDetection, _members):
        if anchor.normalized_label != candidate.normalized_label:
            return None
        if compute_iou(anchor.box, candidate.box) >= iou_threshold:
            return f"same-class iou>={iou_threshold:.2f}"
        return None

    return _greedy_cluster(detections, strategy="class_aware_iou", should_merge_fn=_should_merge)


def match_confidence_nms(
    detections: list[GlobalDetection],
    iou_threshold: float = 0.50,
    min_confidence: float = 0.0,
) -> list[MergedDetection]:
    """Strategy 3: Standard confidence-first class-aware NMS.

    Filters detections below ``min_confidence``, then keeps the highest-confidence
    anchor and suppresses overlapping same-class detections (retaining provenance
    only for analysis).
    """
    filtered = [d for d in detections if d.confidence >= min_confidence]

    def _should_merge(anchor: GlobalDetection, candidate: GlobalDetection, _members):
        if anchor.normalized_label != candidate.normalized_label:
            return None
        if compute_iou(anchor.box, candidate.box) >= iou_threshold:
            return f"nms suppressed (iou>={iou_threshold:.2f})"
        return None

    return _greedy_cluster(filtered, strategy="confidence_nms", should_merge_fn=_should_merge)


def match_conservative(
    detections: list[GlobalDetection],
    iou_threshold: float = 0.50,
    containment_threshold: float = 0.85,
) -> list[MergedDetection]:
    """Strategy 4: Conservative cross-tile duplicate matching.

    Rules:
    1. Never merge different normalized labels.
    2. Never merge two detections originating from the same tile (per-tile NMS
       already ran, so same-tile overlap usually represents distinct nearby objects).
    3. Merge cross-tile pairs when:
       - ``IoU >= iou_threshold`` (strong mutual box overlap), OR
       - ``IoMin >= containment_threshold`` AND the smaller box touches an
         internal tile boundary (likely a truncated edge fragment of the same object).
    4. Otherwise preserve both detections independently.
    """
    def _should_merge(anchor: GlobalDetection, candidate: GlobalDetection, members):
        if anchor.normalized_label != candidate.normalized_label:
            return None

        member_tiles = {m.source_tile_id for m in members}
        if candidate.source_tile_id in member_tiles:
            return None

        iou = compute_iou(anchor.box, candidate.box)
        if iou >= iou_threshold:
            return f"cross-tile same-class iou>={iou_threshold:.2f}"

        io_min = compute_io_min(anchor.box, candidate.box)
        if io_min >= containment_threshold:
            smaller = anchor if anchor.area <= candidate.area else candidate
            if smaller.touches_tile_boundary:
                return f"cross-tile truncated fragment io_min>={containment_threshold:.2f}"

        return None

    return _greedy_cluster(detections, strategy="conservative", should_merge_fn=_should_merge)


def run_all_strategies(
    detections: list[GlobalDetection],
    iou_threshold: float = 0.50,
    containment_threshold: float = 0.85,
) -> dict[str, list[MergedDetection]]:
    """Run all four duplicate-matching strategies on the same restored detections."""
    return {
        "iou_only": match_iou_only(detections, iou_threshold=iou_threshold),
        "class_aware_iou": match_class_aware_iou(detections, iou_threshold=iou_threshold),
        "confidence_nms": match_confidence_nms(detections, iou_threshold=iou_threshold),
        "conservative": match_conservative(
            detections,
            iou_threshold=iou_threshold,
            containment_threshold=containment_threshold,
        ),
    }


def evaluate_clusters_against_truth(
    merged: list[MergedDetection],
    detection_to_gt: dict[str, str],
) -> dict[str, Any]:
    """Measure false merges and missed duplicates against synthetic ground truth.

    ``detection_to_gt`` maps each ``detection_id`` to a ground-truth object ID.
    - **false_merge**: one merged output combines detections from >=2 distinct GT IDs.
    - **missed_duplicate**: one GT ID appears in >=2 separate merged outputs.
    """
    false_merges = 0
    false_merge_details: list[dict[str, Any]] = []
    gt_to_merged_ids: dict[str, list[str]] = {}

    for m in merged:
        gt_ids = sorted({detection_to_gt[d_id] for d_id in m.source_detection_ids if d_id in detection_to_gt})
        if len(gt_ids) > 1:
            false_merges += 1
            false_merge_details.append({
                "merged_id": m.merged_id,
                "gt_ids": gt_ids,
                "source_detection_ids": list(m.source_detection_ids),
            })
        for gt_id in gt_ids:
            gt_to_merged_ids.setdefault(gt_id, []).append(m.merged_id)

    missed_duplicate_details: list[dict[str, Any]] = []
    missed_duplicates = 0
    for gt_id, merged_ids in sorted(gt_to_merged_ids.items()):
        if len(merged_ids) > 1:
            missed_duplicates += len(merged_ids) - 1
            missed_duplicate_details.append({
                "gt_id": gt_id,
                "merged_ids": merged_ids,
            })

    return {
        "expected_objects": len(set(detection_to_gt.values())),
        "output_count": len(merged),
        "false_merges": false_merges,
        "missed_duplicates": missed_duplicates,
        "false_merge_details": false_merge_details,
        "missed_duplicate_details": missed_duplicate_details,
    }
