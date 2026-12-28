"""Lesson 4: Controlled OCR Geometry, Preprocessing, Deskewing & Slope-Aware Row Grouping.

Strictly isolated experimental script under tests/.
Does NOT modify boq_ocr_parser.py, docling_boq_normalizer.py, document_extraction_router.py,
source PDFs, backend, frontend, BIM, database, or migrations.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from statistics import median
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

from tests.boq_ocr_parser import (
    EXPECTED_COLUMNS,
    ITEM_CODE_RE,
    OCRRegion,
    OCRRow,
    _build_item_record,
    _canonical_header_name,
    _estimate_body_height,
    _extract_summary,
    _is_summary_marker,
    assign_region_to_column,
    detect_header_and_columns,
    normalize_ocr_regions,
    parse_boq_document,
)

FIXTURE_DIR = REPO_ROOT / "tests" / "ocr_samples" / "synthetic_scanned_boq"
OUT_DIR = FIXTURE_DIR / "lesson4_experiments"

DESKEW_THRESHOLD_DEG = 0.5
FIELDS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")

FIXTURES = [
    ("clean", "synthetic_boq_clean.pdf", "synthetic_boq_clean.ground_truth.json"),
    ("skewed", "synthetic_boq_skewed.pdf", "synthetic_boq_skewed.ground_truth.json"),
    ("low_quality", "synthetic_boq_low_quality.pdf", "synthetic_boq_low_quality.ground_truth.json"),
    ("missing_invalid", "synthetic_boq_missing_invalid_fields.pdf", "synthetic_boq_missing_invalid_fields.ground_truth.json"),
]


def estimate_skew_angle_hough(img_bgr: np.ndarray) -> tuple[float, dict[str, Any]]:
    """Estimate document skew angle (degrees, [-15, +15]) via length-weighted Hough lines."""
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY) if img_bgr.ndim == 3 else img_bgr
    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    # Emphasize horizontal strokes (table rules + text lines)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (35, 3))
    dilated = cv2.dilate(bw, kernel, iterations=1)
    lines = cv2.HoughLinesP(
        dilated,
        rho=1,
        theta=np.pi / 720.0,  # 0.25-degree angular resolution
        threshold=120,
        minLineLength=max(80, gray.shape[1] // 8),
        maxLineGap=20,
    )
    angles: list[tuple[float, float]] = []
    if lines is not None:
        for line in lines[:, 0, :]:
            x1, y1, x2, y2 = int(line[0]), int(line[1]), int(line[2]), int(line[3])
            dx, dy = x2 - x1, y2 - y1
            length = math.hypot(dx, dy)
            if length < 1e-3:
                continue
            ang = math.degrees(math.atan2(dy, dx))
            if -15.0 <= ang <= 15.0:
                angles.append((ang, length))
    if not angles:
        return 0.0, {"method": "hough_horizontal", "line_count": 0}
    # Length-weighted median for robustness against outliers
    angles.sort(key=lambda t: t[0])
    total_w = sum(w for _, w in angles)
    acc = 0.0
    med_ang = 0.0
    for ang, w in angles:
        acc += w
        if acc >= total_w / 2.0:
            med_ang = ang
            break
    return round(med_ang, 3), {"method": "hough_horizontal", "line_count": len(angles)}


def deskew_image(img_bgr: np.ndarray, *, threshold_deg: float = DESKEW_THRESHOLD_DEG) -> tuple[np.ndarray, dict[str, Any]]:
    """Rotate image to remove skew only when |estimated_angle| >= threshold_deg."""
    est_angle, meta = estimate_skew_angle_hough(img_bgr)
    if abs(est_angle) < threshold_deg:
        return img_bgr, {**meta, "estimated_angle_deg": est_angle, "threshold_deg": threshold_deg, "applied": False}
    h, w = img_bgr.shape[:2]
    center = (w / 2.0, h / 2.0)
    rot = cv2.getRotationMatrix2D(center, est_angle, 1.0)
    rotated = cv2.warpAffine(
        img_bgr,
        rot,
        (w, h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )
    return rotated, {**meta, "estimated_angle_deg": est_angle, "threshold_deg": threshold_deg, "applied": True}


def preprocess_image(img_bgr: np.ndarray, mode: str) -> tuple[np.ndarray, dict[str, Any]]:
    """Apply controlled preprocessing mode A–E; returns (BGR image, transform metadata)."""
    t0 = time.perf_counter()
    meta: dict[str, Any] = {"mode": mode, "deskew": None}
    out = img_bgr
    if mode == "A_original":
        out = img_bgr
    elif mode == "B_grayscale":
        gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
        out = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    elif mode == "C_adaptive_threshold":
        gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
        th = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 15)
        out = cv2.cvtColor(th, cv2.COLOR_GRAY2BGR)
    elif mode == "D_deskew":
        out, dmeta = deskew_image(img_bgr)
        meta["deskew"] = dmeta
    elif mode == "E_deskew_threshold":
        ds, dmeta = deskew_image(img_bgr)
        meta["deskew"] = dmeta
        gray = cv2.cvtColor(ds, cv2.COLOR_BGR2GRAY)
        th = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 15)
        out = cv2.cvtColor(th, cv2.COLOR_GRAY2BGR)
    else:
        raise ValueError(f"Unknown mode: {mode}")
    meta["preprocess_s"] = round(time.perf_counter() - t0, 4)
    return out, meta


def analyze_header_geometry(texts: list[str], boxes: list[list[float]]) -> dict[str, Any]:
    """Measure horizontal header word y-centers, vertical spread, and linear slope y = ax + b."""
    hits = []
    for t, b in zip(texts, boxes):
        canon = _canonical_header_name(t)
        if canon is not None:
            x1, y1, x2, y2 = (float(v) for v in b)
            hits.append({"canon": canon, "text": t, "cx": (x1 + x2) / 2.0, "cy": (y1 + y2) / 2.0, "h": y2 - y1})
    # Keep first occurrence per canonical header
    dedup = {}
    for h in sorted(hits, key=lambda r: r["cx"]):
        dedup.setdefault(h["canon"], h)
    pts = list(dedup.values())
    if len(pts) < 2:
        return {"header_hits": pts, "count": len(pts), "y_spread_px": None, "slope": None, "angle_deg": None}
    xs = np.array([p["cx"] for p in pts], dtype=float)
    ys = np.array([p["cy"] for p in pts], dtype=float)
    slope, intercept = np.polyfit(xs, ys, 1)
    return {
        "header_hits": pts,
        "count": len(pts),
        "y_spread_px": round(float(ys.max() - ys.min()), 2),
        "median_h_px": round(float(np.median([p["h"] for p in pts])), 2),
        "slope": round(float(slope), 5),
        "intercept": round(float(intercept), 2),
        "angle_deg": round(float(math.degrees(math.atan(slope))), 3),
    }


def _estimate_baseline_slope_from_regions(regions: list[OCRRegion]) -> float:
    """Estimate residual page slope from canonical header regions via Theil-Sen median slope."""
    hdr_hits = []
    for r in regions:
        c = _canonical_header_name(r.text)
        if c is not None:
            hdr_hits.append((c, r))
    dedup: dict[str, OCRRegion] = {}
    for c, r in sorted(hdr_hits, key=lambda t: t[1].center_x):
        dedup.setdefault(c, r)
    pts = list(dedup.values())
    if len(pts) < 3:
        return 0.0
    slopes = []
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            dx = pts[j].center_x - pts[i].center_x
            if abs(dx) < 80.0:
                continue
            s = (pts[j].center_y - pts[i].center_y) / dx
            # Clamp to plausible skew range (~±12 deg)
            if abs(s) <= 0.212:
                slopes.append(s)
    return float(median(slopes)) if slopes else 0.0


def slope_aware_group_regions_into_rows(
    regions: list[OCRRegion],
    *,
    slope: float,
    max_center_ratio: float = 0.55,
    max_baseline_ratio: float = 0.55,
) -> list[OCRRow]:
    """Frozen-anchor row grouping in baseline-compensated vertical coordinates (no chain drift)."""
    if not regions:
        return []
    body_h = _estimate_body_height(regions)
    # Use projected vertical center for sorting and matching; keep row anchor frozen.
    def y_proj(r: OCRRegion) -> float:
        return r.center_y - slope * r.center_x

    def y2_proj(r: OCRRegion) -> float:
        return r.y2 - slope * r.center_x

    sorted_regions = sorted(regions, key=lambda r: (y_proj(r), r.x1, r.region_id))
    rows: list[OCRRow] = []
    anchor_meta: list[tuple[float, float, float]] = []  # (y_proj, y2_proj, anchor_h)

    for region in sorted_regions:
        rp = y_proj(region)
        rb = y2_proj(region)
        candidates = []
        for row, (ay, ab, ah) in zip(rows, anchor_meta):
            if row.page_number != region.page_number:
                continue
            min_h = min(region.height, ah)
            if min_h <= 0:
                continue
            cdist = abs(rp - ay)
            bdist = abs(rb - ab)
            if cdist <= max_center_ratio * min_h and bdist <= max_baseline_ratio * min_h:
                score = (cdist / min_h) + 0.5 * (bdist / min_h)
                candidates.append((score, row, cdist))
        if not candidates:
            new_row = OCRRow(
                row_index=len(rows) + 1,
                page_number=region.page_number,
                anchor_y1=region.y1,
                anchor_y2=region.y2,
                anchor_center_y=region.center_y,
                anchor_height=region.height,
            )
            new_row.add(region)
            rows.append(new_row)
            anchor_meta.append((rp, rb, region.height))
        else:
            candidates.sort(key=lambda c: (c[0], c[2], c[1].row_index))
            _, best_row, best_dist = candidates[0]
            flags = []
            if len(candidates) > 1 and (candidates[1][2] - best_dist) <= 0.25 * body_h:
                flags.append("ambiguous_row_assignment")
            best_row.add(region, flags)

    rows.sort(key=lambda r: (r.page_number, r.anchor_center_y - slope * r.regions[0].center_x, r.row_index))
    for idx, row in enumerate(rows, start=1):
        row.row_index = idx
        row.sort_horizontal()
    return rows


def parse_with_slope_aware_grouping(texts: list[str], boxes: list[Any], scores: list[Any], *, source_file: str) -> dict[str, Any]:
    """Isolated experimental parser using slope-aware frozen-anchor row grouping."""
    regions, warnings = normalize_ocr_regions(texts, boxes, scores, page_number=1)
    slope = _estimate_baseline_slope_from_regions(regions)
    rows = slope_aware_group_regions_into_rows(regions, slope=slope)
    header_idx, columns = detect_header_and_columns(rows)
    if not columns:
        warnings.append("Page 1: no BOQ table header detected.")
        return {"source_file": source_file, "estimated_slope": round(slope, 5), "items": [], "summary": {}, "warnings": warnings}

    items_raw = []
    summary_rows = []
    in_summary = False
    for row in rows[(header_idx + 1) if header_idx is not None else 0 :]:
        if _is_summary_marker(row):
            in_summary = True
        if in_summary:
            summary_rows.append(row)
            continue
        row_cells = {}
        for region in row.regions:
            col_name, col_flags = assign_region_to_column(region, columns)
            combined = list(row.region_flags.get(region.region_id, [])) + col_flags
            if col_name is not None:
                row_cells.setdefault(col_name, []).append((region, combined))
        item_entries = row_cells.get("item", [])
        if item_entries and ITEM_CODE_RE.match(item_entries[0][0].text):
            items_raw.append((row.page_number, row.row_index, row_cells))
            continue
        if bool(row_cells) and set(row_cells.keys()).issubset({"description", "grade"}) and items_raw:
            prev_cells = items_raw[-1][2]
            for col_name, entries in row_cells.items():
                for reg, cflags in entries:
                    prev_cells.setdefault(col_name, []).append((reg, cflags + ["wrapped_continuation"]))

    items = [_build_item_record(columns=columns, cells=cells, page_number=p, row_index=r) for p, r, cells in items_raw]
    summary = _extract_summary(summary_rows, items)
    return {
        "source_file": source_file,
        "estimated_slope": round(slope, 5),
        "estimated_angle_deg": round(math.degrees(math.atan(slope)), 3),
        "items": items,
        "summary": summary,
        "warnings": warnings,
    }


def evaluate_items(items: list[dict], gt: dict) -> dict[str, Any]:
    gt_items = gt.get("items") or []
    by_code = {it.get("item"): it for it in items if it.get("item")}
    exact_total = 0
    possible_total = len(gt_items) * len(FIELDS)
    for g in gt_items:
        e = by_code.get(g["item"])
        if not e:
            continue
        for f in FIELDS:
            gv = g.get(f)
            expected = None if (f in ("quantity", "rate", "amount") and gv == "TBD") else gv
            if e.get(f) == expected:
                exact_total += 1
    return {
        "items_got": len(items),
        "items_exp": len(gt_items),
        "fields_exact": exact_total,
        "fields_total": possible_total,
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    modes = ("A_original", "B_grayscale", "C_adaptive_threshold", "D_deskew", "E_deskew_threshold")

    t_init0 = time.perf_counter()
    ocr = PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)
    init_s = round(time.perf_counter() - t_init0, 3)

    report: dict[str, Any] = {"ocr_init_s": init_s, "experiments": {}}
    mat = pymupdf.Matrix(300 / 72, 300 / 72)

    with tempfile.TemporaryDirectory() as tmp:
        for label, pdf_name, gt_name in FIXTURES:
            pdf_path = FIXTURE_DIR / pdf_name
            gt = json.loads((FIXTURE_DIR / gt_name).read_text(encoding="utf-8"))
            doc = pymupdf.open(str(pdf_path))
            pix = doc[0].get_pixmap(matrix=mat, alpha=False)
            doc.close()
            base_bgr = cv2.cvtColor(np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n), cv2.COLOR_RGB2BGR)

            report["experiments"][label] = {}
            for mode in modes:
                proc_img, pmeta = preprocess_image(base_bgr, mode)
                img_path = Path(tmp) / f"{label}_{mode}.png"
                cv2.imwrite(str(img_path), proc_img)

                t_ocr0 = time.perf_counter()
                results = list(ocr.predict(str(img_path)))
                ocr_s = round(time.perf_counter() - t_ocr0, 3)
                res = results[0].json.get("res", {}) if results else {}
                texts = res.get("rec_texts", [])
                boxes = res.get("rec_boxes", [])
                scores = [float(x) for x in res.get("rec_scores", [])]

                hdr_geom = analyze_header_geometry(texts, boxes)
                orig_parsed = parse_boq_document(
                    [{"page_number": 1, "image": pdf_name, "result": {"res": res}}],
                    source_file=pdf_name,
                )
                slope_parsed = parse_with_slope_aware_grouping(texts, boxes, scores, source_file=pdf_name)

                orig_eval = evaluate_items(orig_parsed["items"], gt)
                slope_eval = evaluate_items(slope_parsed["items"], gt)

                report["experiments"][label][mode] = {
                    "preprocess": pmeta,
                    "ocr_s": ocr_s,
                    "region_count": len(texts),
                    "avg_conf": round(sum(scores) / len(scores), 4) if scores else None,
                    "header_geometry": {
                        "count": hdr_geom["count"],
                        "y_spread_px": hdr_geom["y_spread_px"],
                        "median_h_px": hdr_geom.get("median_h_px"),
                        "slope": hdr_geom["slope"],
                        "angle_deg": hdr_geom["angle_deg"],
                    },
                    "orig_parser": {
                        **orig_eval,
                        "header_detected": orig_parsed["pages"][0]["column_count"] > 0 if orig_parsed["pages"] else False,
                        "subtotal_valid": orig_parsed["summary"].get("subtotal_valid"),
                        "gst_valid": orig_parsed["summary"].get("gst_valid"),
                        "grand_total_valid": orig_parsed["summary"].get("grand_total_valid"),
                        "needs_review": [it["item"] for it in orig_parsed["items"] if it.get("needs_review")],
                        "warnings": orig_parsed["warnings"],
                    },
                    "slope_aware_parser": {
                        **slope_eval,
                        "estimated_angle_deg": slope_parsed.get("estimated_angle_deg"),
                        "header_detected": len(slope_parsed["items"]) > 0 or not any("no BOQ table header" in w for w in slope_parsed["warnings"]),
                        "subtotal_valid": slope_parsed["summary"].get("subtotal_valid"),
                        "gst_valid": slope_parsed["summary"].get("gst_valid"),
                        "grand_total_valid": slope_parsed["summary"].get("grand_total_valid"),
                        "needs_review": [it["item"] for it in slope_parsed["items"] if it.get("needs_review")],
                        "warnings": slope_parsed["warnings"],
                    },
                }
                print(
                    f"[{label} | {mode}] prep={pmeta['preprocess_s']}s ocr={ocr_s}s "
                    f"reg={len(texts)} conf={report['experiments'][label][mode]['avg_conf']} "
                    f"orig={orig_eval['items_got']}/{orig_eval['items_exp']}({orig_eval['fields_exact']}/{orig_eval['fields_total']}) "
                    f"slope={slope_eval['items_got']}/{slope_eval['items_exp']}({slope_eval['fields_exact']}/{slope_eval['fields_total']})"
                )

    (OUT_DIR / "lesson4_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Saved {OUT_DIR / 'lesson4_results.json'}")


if __name__ == "__main__":
    main()
