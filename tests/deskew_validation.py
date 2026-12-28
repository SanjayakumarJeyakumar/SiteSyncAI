"""Isolated Lesson 4.1 Conditional Hough Deskewing Module (validation only).

Does NOT modify document_extraction_router.py, boq_ocr_parser.py, backend, or frontend.
Records forward and inverse 2x3 affine matrices so OCR boxes on the deskewed image
remain traceable back to the original image coordinate frame.
"""

from __future__ import annotations

import math
import time
from typing import Any

import cv2
import numpy as np

DEFAULT_DESKEW_THRESHOLD_DEG = 0.5
DEFAULT_MAX_CORRECTION_DEG = 12.0
DEFAULT_MAX_WEIGHTED_MAD_DEG = 0.45
DEFAULT_MIN_LINE_COUNT = 10


def _validate_image(img: Any) -> np.ndarray:
    if not isinstance(img, np.ndarray):
        raise TypeError(f"Expected numpy.ndarray image, got {type(img).__name__}.")
    if img.size == 0 or img.ndim not in (2, 3):
        raise ValueError(f"Invalid image shape {getattr(img, 'shape', None)}.")
    if img.ndim == 3 and img.shape[2] not in (1, 3, 4):
        raise ValueError(f"Unsupported channel count {img.shape[2]}.")
    return img


def estimate_skew_angle_hough(
    img: np.ndarray,
    *,
    max_search_deg: float = 15.0,
) -> tuple[float, dict[str, Any]]:
    """Estimate document skew angle (degrees) via length-weighted Hough line median."""
    arr = _validate_image(img)
    if arr.ndim == 3 and arr.shape[2] == 4:
        gray = cv2.cvtColor(arr, cv2.COLOR_BGRA2GRAY)
    elif arr.ndim == 3 and arr.shape[2] == 3:
        gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
    elif arr.ndim == 3 and arr.shape[2] == 1:
        gray = arr[:, :, 0]
    else:
        gray = arr

    if int(gray.std()) == 0:
        return 0.0, {
            "method": "hough_horizontal",
            "line_count": 0,
            "weighted_mad_deg": None,
            "status": "blank_or_constant",
        }

    t0 = time.perf_counter()
    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (35, 3))
    dilated = cv2.dilate(bw, kernel, iterations=1)
    lines = cv2.HoughLinesP(
        dilated,
        rho=1,
        theta=np.pi / 720.0,  # 0.25-deg angular resolution
        threshold=120,
        minLineLength=max(80, gray.shape[1] // 8),
        maxLineGap=20,
    )
    hough_s = round(time.perf_counter() - t0, 4)

    angles: list[tuple[float, float]] = []
    if lines is not None:
        for line in lines[:, 0, :]:
            x1, y1, x2, y2 = (int(v) for v in line)
            dx, dy = x2 - x1, y2 - y1
            length = math.hypot(dx, dy)
            if length < 1e-3:
                continue
            ang = math.degrees(math.atan2(dy, dx))
            if -max_search_deg <= ang <= max_search_deg:
                angles.append((ang, length))

    if not angles:
        return 0.0, {
            "method": "hough_horizontal",
            "line_count": 0,
            "weighted_mad_deg": None,
            "hough_seconds": hough_s,
            "status": "no_lines_detected",
        }

    angles.sort(key=lambda t: t[0])
    total_w = sum(w for _, w in angles)
    acc = 0.0
    med_ang = 0.0
    for ang, w in angles:
        acc += w
        if acc >= total_w / 2.0:
            med_ang = ang
            break

    # Length-weighted median absolute deviation (spread indicator for multi-orientation pages)
    devs = sorted((abs(a - med_ang), w) for a, w in angles)
    acc = 0.0
    mad = 0.0
    for d, w in devs:
        acc += w
        if acc >= total_w / 2.0:
            mad = d
            break

    return round(med_ang, 3), {
        "method": "hough_horizontal",
        "line_count": len(angles),
        "weighted_mad_deg": round(mad, 3),
        "hough_seconds": hough_s,
        "status": "ok",
    }


def apply_deskew(
    img: np.ndarray,
    *,
    threshold_deg: float = DEFAULT_DESKEW_THRESHOLD_DEG,
    max_correction_deg: float = DEFAULT_MAX_CORRECTION_DEG,
    max_weighted_mad_deg: float | None = DEFAULT_MAX_WEIGHTED_MAD_DEG,
    min_line_count: int = DEFAULT_MIN_LINE_COUNT,
    expand_canvas: bool = True,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Conditionally rotate image to correct skew; preserves full original frame if not applied."""
    arr = _validate_image(img)
    est_angle, meta = estimate_skew_angle_hough(arr)
    h, w = arr.shape[:2]

    info: dict[str, Any] = {
        **meta,
        "estimated_angle_deg": est_angle,
        "threshold_deg": threshold_deg,
        "max_correction_deg": max_correction_deg,
        "max_weighted_mad_deg": max_weighted_mad_deg,
        "min_line_count": min_line_count,
        "original_shape": [h, w],
        "output_shape": [h, w],
        "applied": False,
        "reason": None,
        "expand_canvas": expand_canvas,
        "transform_matrix_2x3": None,
        "inverse_matrix_2x3": None,
    }

    if abs(est_angle) < threshold_deg:
        info["reason"] = "below_threshold"
        return arr, info

    if meta.get("line_count", 0) < min_line_count:
        info["reason"] = "insufficient_line_support"
        return arr, info

    if abs(est_angle) > max_correction_deg:
        info["reason"] = "exceeds_max_correction"
        return arr, info

    weighted_mad = meta.get("weighted_mad_deg")
    if (
        max_weighted_mad_deg is not None
        and weighted_mad is not None
        and weighted_mad > max_weighted_mad_deg
    ):
        info["reason"] = "high_angle_spread"
        return arr, info

    center = (w / 2.0, h / 2.0)
    M = cv2.getRotationMatrix2D(center, est_angle, 1.0)
    if expand_canvas:
        cos_a = abs(M[0, 0])
        sin_a = abs(M[0, 1])
        new_w = int(math.ceil(h * sin_a + w * cos_a))
        new_h = int(math.ceil(h * cos_a + w * sin_a))
        M[0, 2] += (new_w / 2.0) - center[0]
        M[1, 2] += (new_h / 2.0) - center[1]
        out_size = (new_w, new_h)
    else:
        out_size = (w, h)

    border_val = (255, 255, 255) if arr.ndim == 3 and arr.shape[2] == 3 else 255
    rotated = cv2.warpAffine(
        arr,
        M,
        out_size,
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=border_val,
    )
    M_inv = cv2.invertAffineTransform(M)
    info.update(
        {
            "applied": True,
            "reason": "corrected",
            "output_shape": [int(rotated.shape[0]), int(rotated.shape[1])],
            "transform_matrix_2x3": [[round(float(v), 6) for v in row] for row in M],
            "inverse_matrix_2x3": [[round(float(v), 6) for v in row] for row in M_inv],
        }
    )
    return rotated, info


def map_point_to_original(x: float, y: float, inverse_matrix_2x3: list[list[float]]) -> tuple[float, float]:
    """Map a point from the deskewed image coordinate frame back to the original image."""
    m = inverse_matrix_2x3
    ox = m[0][0] * x + m[0][1] * y + m[0][2]
    oy = m[1][0] * x + m[1][1] * y + m[1][2]
    return (ox, oy)


def map_polygon_to_original(
    corners: list[tuple[float, float]] | list[list[float]],
    inverse_matrix_2x3: list[list[float]],
) -> list[tuple[float, float]]:
    """Map all 4 bounding-box/polygon corners from deskewed frame back to original frame."""
    return [map_point_to_original(float(x), float(y), inverse_matrix_2x3) for x, y in corners]


def polygon_signed_area(corners: list[tuple[float, float]]) -> float:
    """Shoelace signed area (preserves CW/CCW orientation check across affine transforms)."""
    n = len(corners)
    if n < 3:
        return 0.0
    return 0.5 * sum(
        corners[i][0] * corners[(i + 1) % n][1] - corners[(i + 1) % n][0] * corners[i][1]
        for i in range(n)
    )
