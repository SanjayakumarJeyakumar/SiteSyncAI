import hashlib
import logging
from pathlib import Path
from typing import Sequence

import cv2
import numpy as np
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

DEFAULT_OVERLAY_ALPHA = 0.45
OVERLAY_FILENAME = "segmented_overlay.jpg"

# High-contrast BGR palette for deterministic per-object mask coloring.
OBJECT_COLOR_PALETTE_BGR: tuple[tuple[int, int, int], ...] = (
    (255, 180, 0),    # Sky / cyan-orange accent
    (60, 200, 60),    # Green
    (0, 215, 255),    # Amber / yellow
    (235, 90, 235),   # Magenta
    (90, 120, 255),   # Coral red
    (255, 220, 90),   # Light cyan
    (180, 105, 255),  # Pink
    (70, 255, 180),   # Mint
    (255, 120, 80),   # Blue
    (0, 140, 255),    # Orange
    (200, 255, 120),  # Aqua-lime
    (140, 70, 220),   # Berry
)


def color_for_object_id(object_id: str) -> tuple[int, int, int]:
    """Return a deterministic, high-contrast BGR color for an object ID."""
    digest = hashlib.sha256(str(object_id).encode("utf-8")).digest()
    index = int.from_bytes(digest[:4], byteorder="big") % len(OBJECT_COLOR_PALETTE_BGR)
    return OBJECT_COLOR_PALETTE_BGR[index]


def bgr_to_hex(color_bgr: tuple[int, int, int]) -> str:
    b, g, r = color_bgr
    return f"#{r:02x}{g:02x}{b:02x}"


def _resolve_mask_path(obj: dict, masks_dir: Path | None) -> Path | None:
    object_id = obj.get("object_id")
    if masks_dir is not None and object_id:
        candidate = (masks_dir / f"{object_id}_mask.png").resolve()
        try:
            candidate.relative_to(masks_dir.resolve())
            return candidate
        except ValueError:
            logger.warning("Rejected unsafe mask path for object_id=%s", object_id)
            return None

    raw_mask_path = obj.get("mask_path")
    if not raw_mask_path:
        return None
    return Path(raw_mask_path)


def generate_segmentation_overlay(
    output_path: Path | str,
    objects: Sequence[dict],
    *,
    original_image_path: Path | str | None = None,
    original_image: Image.Image | None = None,
    masks_dir: Path | str | None = None,
    alpha: float = DEFAULT_OVERLAY_ALPHA,
    contour_thickness: int = 2,
) -> dict:
    """Blend saved binary SAM 2.1 masks onto an image without rerunning inference.

    Provide either ``original_image`` (already EXIF-oriented RGB PIL Image) or
    ``original_image_path`` (loaded and EXIF-transposed once). The source image
    file is never modified.
    """
    if not (0.0 <= alpha <= 1.0):
        raise ValueError("alpha must be between 0.0 and 1.0")

    if original_image is not None:
        rgb_image = np.array(original_image.convert("RGB"), copy=True)
    elif original_image_path is not None:
        source_path = Path(original_image_path)
        if not source_path.is_file():
            raise FileNotFoundError(source_path)
        with Image.open(source_path) as raw:
            oriented = ImageOps.exif_transpose(raw).convert("RGB")
            rgb_image = np.array(oriented, copy=True)
    else:
        raise ValueError("Either original_image or original_image_path is required.")

    result = cv2.cvtColor(rgb_image, cv2.COLOR_RGB2BGR)
    height, width = result.shape[:2]
    resolved_masks_dir = Path(masks_dir).resolve() if masks_dir is not None else None

    # Sort deterministically by object_id so overlapping masks always composite
    # in the same order regardless of caller list ordering.
    sorted_objects = sorted(
        (item for item in objects if isinstance(item, dict)),
        key=lambda item: str(item.get("object_id") or ""),
    )

    rendered_count = 0
    skipped_count = 0
    object_colors: dict[str, str] = {}

    for item in sorted_objects:
        object_id = str(item.get("object_id") or "").strip()
        if not object_id:
            logger.warning("Skipping overlay object with missing object_id.")
            skipped_count += 1
            continue

        mask_path = _resolve_mask_path(item, resolved_masks_dir)
        if mask_path is None or not mask_path.is_file():
            logger.warning("Skipping missing mask file for object_id=%s", object_id)
            skipped_count += 1
            continue

        mask = cv2.imread(str(mask_path), cv2.IMREAD_GRAYSCALE)
        if mask is None:
            logger.warning("Skipping unreadable or malformed mask for object_id=%s", object_id)
            skipped_count += 1
            continue

        if mask.shape != (height, width):
            logger.warning(
                "Skipping mask with dimension mismatch for object_id=%s: %s vs %s",
                object_id,
                mask.shape,
                (height, width),
            )
            skipped_count += 1
            continue

        binary_mask = mask > 127
        if not np.any(binary_mask):
            logger.warning("Skipping empty mask for object_id=%s", object_id)
            skipped_count += 1
            continue

        color_bgr = color_for_object_id(object_id)
        color_arr = np.array(color_bgr, dtype=np.float32)

        result[binary_mask] = np.clip(
            result[binary_mask].astype(np.float32) * (1.0 - alpha)
            + color_arr * alpha,
            0,
            255,
        ).astype(np.uint8)

        contours, _ = cv2.findContours(
            binary_mask.astype(np.uint8),
            cv2.RETR_EXTERNAL,
            cv2.CHAIN_APPROX_SIMPLE,
        )
        cv2.drawContours(result, contours, -1, color_bgr, contour_thickness)

        object_colors[object_id] = bgr_to_hex(color_bgr)
        rendered_count += 1

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    write_params = []
    if out_path.suffix.lower() in {".jpg", ".jpeg"}:
        write_params = [int(cv2.IMWRITE_JPEG_QUALITY), 92]

    written = cv2.imwrite(str(out_path), result, write_params)
    if not written:
        raise OSError(f"Failed to write segmentation overlay: {out_path.name}")

    logger.info(
        "Generated segmentation overlay: rendered=%d skipped=%d alpha=%.2f",
        rendered_count,
        skipped_count,
        alpha,
    )

    return {
        "rendered_count": rendered_count,
        "skipped_count": skipped_count,
        "alpha": alpha,
        "object_colors": object_colors,
    }
