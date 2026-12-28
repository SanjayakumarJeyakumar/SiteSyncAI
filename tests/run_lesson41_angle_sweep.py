"""Lesson 4.1: Angle Generalization Sweep (+1,-1,+2,-2,+3.5,-3.5,+5,-5,+8) & False-Positive Tests.

Runs in .venv-paddleocr with python -u and writes results incrementally after each run.
Does NOT modify document_extraction_router.py, boq_ocr_parser.py, or original fixtures.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

import cv2
import numpy as np
import pymupdf
from paddleocr import PaddleOCR

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests.boq_ocr_parser import _canonical_header_name, parse_boq_document
from tests.deskew_validation import apply_deskew, estimate_skew_angle_hough, map_point_to_original

FIXTURE_DIR = REPO_ROOT / "tests" / "ocr_samples" / "synthetic_scanned_boq"
OUT_DIR = FIXTURE_DIR / "lesson41_results"
OUT_JSON = OUT_DIR / "lesson41_report.json"

CLEAN_PDF = FIXTURE_DIR / "synthetic_boq_clean.pdf"
CLEAN_GT = FIXTURE_DIR / "synthetic_boq_clean.ground_truth.json"
SPEC_PDF = REPO_ROOT / "tests" / "ocr_samples" / "SiteSyncAI_Sample_02_Technical_Specification.pdf"

SWEEP_ANGLES = [2.0, -2.0, 3.5, -3.5, 5.0, -5.0, 8.0]
OUT_JSON = OUT_DIR / "lesson41_remaining7_report.json"
FIELDS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")


def _render_page_bgr(pdf_path: Path, dpi: int = 300) -> np.ndarray:
    doc = pymupdf.open(str(pdf_path))
    try:
        pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(dpi / 72.0, dpi / 72.0), alpha=False)
        return cv2.cvtColor(np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n), cv2.COLOR_RGB2BGR)
    finally:
        doc.close()


def _rotate_expanded(img: np.ndarray, angle_ccw_deg: float) -> np.ndarray:
    h, w = img.shape[:2]
    center = (w / 2.0, h / 2.0)
    M = cv2.getRotationMatrix2D(center, angle_ccw_deg, 1.0)
    cos_a, sin_a = abs(M[0, 0]), abs(M[0, 1])
    new_w = int(math.ceil(h * sin_a + w * cos_a))
    new_h = int(math.ceil(h * cos_a + w * sin_a))
    M[0, 2] += (new_w / 2.0) - center[0]
    M[1, 2] += (new_h / 2.0) - center[1]
    return cv2.warpAffine(
        img,
        M,
        (new_w, new_h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )


def _make_multi_orientation_page() -> np.ndarray:
    """Synthetic page with horizontal, +12-deg tilted, and vertical text regions."""
    img = np.full((1600, 1200, 3), 255, dtype=np.uint8)
    for y in (200, 270, 340, 410):
        cv2.putText(img, "Horizontal technical note line for orientation test", (100, y), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (20, 20, 20), 2, cv2.LINE_AA)
    stamp = np.full((300, 750, 3), 255, dtype=np.uint8)
    cv2.putText(stamp, "DIAGONAL STAMP 12 DEG", (40, 160), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (90, 90, 90), 4, cv2.LINE_AA)
    rot_stamp = _rotate_expanded(stamp, 12.0)
    sh, sw = rot_stamp.shape[:2]
    y0, x0 = 620, 180
    roi = img[y0 : y0 + sh, x0 : x0 + sw]
    mask = cv2.cvtColor(rot_stamp, cv2.COLOR_BGR2GRAY) < 245
    roi[mask] = rot_stamp[mask]
    vert = np.full((120, 700, 3), 255, dtype=np.uint8)
    cv2.putText(vert, "VERTICAL SIDE MARGIN LABEL", (30, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (30, 30, 30), 2, cv2.LINE_AA)
    vert_r = cv2.rotate(vert, cv2.ROTATE_90_COUNTERCLOCKWISE)
    img[500 : 500 + vert_r.shape[0], 1030 : 1030 + vert_r.shape[1]] = vert_r
    return img


def _eval_boq(parsed: dict, gt: dict) -> dict[str, Any]:
    gt_items = gt.get("items") or []
    by_code = {it.get("item"): it for it in (parsed.get("items") or []) if it.get("item")}
    exact = 0
    for g in gt_items:
        e = by_code.get(g["item"])
        if not e:
            continue
        for f in FIELDS:
            if e.get(f) == g.get(f):
                exact += 1
    s = parsed.get("summary") or {}
    return {
        "header_detected": bool(parsed["pages"] and parsed["pages"][0]["column_count"] > 0),
        "items_got": len(parsed.get("items") or []),
        "items_exp": len(gt_items),
        "fields_exact": exact,
        "fields_total": len(gt_items) * len(FIELDS),
        "subtotal_valid": s.get("subtotal_valid"),
        "gst_valid": s.get("gst_valid"),
        "grand_total_valid": s.get("grand_total_valid"),
    }


def _header_y_spread(texts: list[str], boxes: list[Any]) -> float | None:
    ys = []
    seen = set()
    for t, b in zip(texts, boxes):
        c = _canonical_header_name(t)
        if c is not None and c not in seen:
            seen.add(c)
            ys.append((float(b[1]) + float(b[3])) / 2.0)
    return round(max(ys) - min(ys), 2) if len(ys) >= 4 else None


def _save_report(report: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, indent=2), encoding="utf-8")


def main() -> None:
    gt = json.loads(CLEAN_GT.read_text(encoding="utf-8"))
    clean_img = _render_page_bgr(CLEAN_PDF, dpi=300)

    # Phase 3: False-positive estimator tests (fast, pure OpenCV)
    fp_cases = {
        "clean_boq": clean_img,
        "low_quality_boq": _render_page_bgr(FIXTURE_DIR / "synthetic_boq_low_quality.pdf", dpi=300),
        "missing_invalid_boq": _render_page_bgr(FIXTURE_DIR / "synthetic_boq_missing_invalid_fields.pdf", dpi=300),
        "tableless_spec_page": _render_page_bgr(SPEC_PDF, dpi=300),
        "multi_orientation_page": _make_multi_orientation_page(),
    }
    false_positives = {}
    for name, img in fp_cases.items():
        _, meta = apply_deskew(img, expand_canvas=True)
        false_positives[name] = {
            "estimated_angle_deg": meta["estimated_angle_deg"],
            "weighted_mad_deg": meta["weighted_mad_deg"],
            "line_count": meta["line_count"],
            "applied": meta["applied"],
            "reason": meta["reason"],
            "status": meta["status"],
        }
        print(f"[FP | {name}] est={meta['estimated_angle_deg']} deg mad={meta['weighted_mad_deg']} lines={meta['line_count']} applied={meta['applied']}", flush=True)

    report: dict[str, Any] = {"false_positive_checks": false_positives, "angle_sweep": []}
    _save_report(report)

    # Phase 2: 9-angle generalization sweep with PaddleOCR
    t_init = time.perf_counter()
    ocr = PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)
    report["ocr_init_s"] = round(time.perf_counter() - t_init, 3)

    with tempfile.TemporaryDirectory() as tmp:
        for angle_ccw in SWEEP_ANGLES:
            skewed = _rotate_expanded(clean_img, angle_ccw)
            t0 = time.perf_counter()
            corrected, meta = apply_deskew(skewed, expand_canvas=False)
            deskew_s = round(time.perf_counter() - t0, 4)

            residual_angle, _ = estimate_skew_angle_hough(corrected) if meta["applied"] else (meta["estimated_angle_deg"], {})
            img_path = Path(tmp) / f"deskew_{angle_ccw:+.1f}.png"
            cv2.imwrite(str(img_path), corrected)

            t1 = time.perf_counter()
            res = list(ocr.predict(str(img_path)))[0].json.get("res", {})
            ocr_s = round(time.perf_counter() - t1, 3)
            texts = res.get("rec_texts", [])
            boxes = res.get("rec_boxes", [])
            scores = [float(x) for x in res.get("rec_scores", [])]

            parsed = parse_boq_document(
                [{"page_number": 1, "image": f"clean_rot_{angle_ccw:+.1f}", "result": {"res": res}}],
                source_file=f"synthetic_boq_clean_rot_{angle_ccw:+.1f}.pdf",
            )
            ev = _eval_boq(parsed, gt)

            # Coordinate traceability check on first item bbox if present
            coord_ok = None
            if boxes and meta["inverse_matrix_2x3"] is not None:
                b0 = boxes[0]
                cx, cy = (float(b0[0]) + float(b0[2])) / 2.0, (float(b0[1]) + float(b0[3])) / 2.0
                ox, oy = map_point_to_original(cx, cy, meta["inverse_matrix_2x3"])
                sh, sw = skewed.shape[:2]
                coord_ok = (0.0 <= ox <= sw) and (0.0 <= oy <= sh)

            row = {
                "actual_ccw_deg": angle_ccw,
                "expected_image_slope_deg": -angle_ccw,
                "estimated_angle_deg": meta["estimated_angle_deg"],
                "estimation_error_deg": round(meta["estimated_angle_deg"] - (-angle_ccw), 3),
                "weighted_mad_deg": meta["weighted_mad_deg"],
                "applied": meta["applied"],
                "residual_skew_deg": residual_angle,
                "header_y_spread_px": _header_y_spread(texts, boxes),
                "original_shape": meta["original_shape"],
                "output_shape": meta["output_shape"],
                "coord_in_bounds": coord_ok,
                "deskew_s": deskew_s,
                "ocr_s": ocr_s,
                "region_count": len(texts),
                "avg_conf": round(sum(scores) / len(scores), 4) if scores else None,
                **ev,
            }
            report["angle_sweep"].append(row)
            _save_report(report)
            print(
                f"[ANGLE {angle_ccw:+.1f}] est={meta['estimated_angle_deg']:+.3f} err={row['estimation_error_deg']:+.3f} "
                f"res={residual_angle:+.3f} applied={meta['applied']} items={ev['items_got']}/{ev['items_exp']} "
                f"fields={ev['fields_exact']}/{ev['fields_total']} ocr={ocr_s}s",
                flush=True,
            )

    print(f"Saved {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
