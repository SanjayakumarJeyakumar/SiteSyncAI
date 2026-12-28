"""Lesson 4.2: Deskew Safety, Full 4-Corner Coordinate Integrity & PaddleOCR Runtime Matrix.

Strictly isolated validation script. Does NOT modify document_extraction_router.py,
boq_ocr_parser.py, docling_boq_normalizer.py, backend, frontend, or installed packages.
Uses unbuffered output and saves results incrementally after every step.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

import cv2
import numpy as np
import psutil
import pymupdf

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests.deskew_validation import (
    DEFAULT_MAX_WEIGHTED_MAD_DEG,
    apply_deskew,
    estimate_skew_angle_hough,
    map_polygon_to_original,
    polygon_signed_area,
)
from tests.run_lesson41_angle_sweep import (
    CLEAN_PDF,
    FIXTURE_DIR,
    SPEC_PDF,
    _make_multi_orientation_page,
    _render_page_bgr,
    _rotate_expanded,
)

OUT_DIR = FIXTURE_DIR / "lesson42_results"
OVERLAY_DIR = OUT_DIR / "overlays"
PHASE12_JSON = OUT_DIR / "lesson42_phase1_phase2.json"
PHASE3_JSON = OUT_DIR / "lesson42_phase3_runtime.json"

ALL_ANGLES = [1.0, -1.0, 2.0, -2.0, 3.5, -3.5, 5.0, -5.0, 8.0]
VARYING_ANGLES = [1.0, 2.0, 3.5, 5.0]

_PHASE2_WORKER = r"""
import json, math, pathlib, sys, tempfile, time, cv2, numpy as np
repo_root, angle_s, overlay_path = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, repo_root)
from paddleocr import PaddleOCR
from tests.deskew_validation import apply_deskew, map_polygon_to_original, polygon_signed_area
from tests.run_lesson41_angle_sweep import CLEAN_PDF, _render_page_bgr, _rotate_expanded

a = float(angle_s)
clean = _render_page_bgr(CLEAN_PDF, 300)
skewed = _rotate_expanded(clean, a)
sh, sw = skewed.shape[:2]

t0 = time.perf_counter()
corrected, meta = apply_deskew(skewed, expand_canvas=True)
deskew_s = round(time.perf_counter() - t0, 4)

ocr = PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)
with tempfile.TemporaryDirectory() as tmp:
    p = pathlib.Path(tmp) / "corr.png"
    cv2.imwrite(str(p), corrected)
    t1 = time.perf_counter()
    res = list(ocr.predict(str(p)))[0].json.get("res", {})
    ocr_s = round(time.perf_counter() - t1, 3)

polys = res.get("rec_polys") or res.get("dt_polys")
boxes = res.get("rec_boxes") or []
source = "rec_polys" if polys is not None and len(polys) > 0 else "rec_boxes"

M = meta["transform_matrix_2x3"]
M_inv = meta["inverse_matrix_2x3"]

total = 0
valid = 0
oob = 0
order_fail = 0
errors = []
overlay = skewed.copy()

items_iter = polys if source == "rec_polys" else boxes
for item in items_iter:
    total += 1
    if source == "rec_polys":
        corners = [(float(pt[0]), float(pt[1])) for pt in item]
    else:
        x1, y1, x2, y2 = (float(v) for v in item)
        corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]

    orig_corners = map_polygon_to_original(corners, M_inv)
    area_corr = polygon_signed_area(corners)
    area_orig = polygon_signed_area(orig_corners)
    if (area_corr > 0 and area_orig <= 0) or (area_corr < 0 and area_orig >= 0) or area_orig == 0:
        order_fail += 1

    in_bounds = all((-1e-3 <= ox <= sw + 1e-3) and (-1e-3 <= oy <= sh + 1e-3) for ox, oy in orig_corners)
    if in_bounds:
        valid += 1
    else:
        oob += 1

    for (cx, cy), (ox, oy) in zip(corners, orig_corners):
        rx = M[0][0] * ox + M[0][1] * oy + M[0][2]
        ry = M[1][0] * ox + M[1][1] * oy + M[1][2]
        errors.append(math.hypot(rx - cx, ry - cy))

    pts_i32 = np.array([[int(round(ox)), int(round(oy))] for ox, oy in orig_corners], dtype=np.int32)
    color = (0, 180, 0) if in_bounds else (0, 0, 220)
    cv2.polylines(overlay, [pts_i32], isClosed=True, color=color, thickness=2)

# Save downscaled overlay PNG for visual inspection (keeps file size modest)
oh, ow = overlay.shape[:2]
scale = min(1.0, 1400.0 / max(ow, oh))
if scale < 1.0:
    overlay = cv2.resize(overlay, (int(ow * scale), int(oh * scale)), interpolation=cv2.INTER_AREA)
pathlib.Path(overlay_path).parent.mkdir(parents=True, exist_ok=True)
cv2.imwrite(overlay_path, overlay)

out = {
    "actual_ccw_deg": a,
    "estimated_angle_deg": meta["estimated_angle_deg"],
    "weighted_mad_deg": meta["weighted_mad_deg"],
    "applied": meta["applied"],
    "reason": meta["reason"],
    "original_shape": [sh, sw],
    "corrected_shape": meta["output_shape"],
    "polygon_source": source,
    "total_regions": total,
    "valid_mapped_regions": valid,
    "out_of_bounds_regions": oob,
    "polygon_ordering_failures": order_fail,
    "max_roundtrip_error_px": round(max(errors), 6) if errors else None,
    "mean_roundtrip_error_px": round(sum(errors) / len(errors), 6) if errors else None,
    "overlay_path": overlay_path,
    "deskew_s": deskew_s,
    "ocr_s": ocr_s,
}
print("RESULT_JSON:" + json.dumps(out))
"""

_PHASE3_WARM_WORKER = r"""
import json, pathlib, sys, tempfile, time, cv2, psutil
repo_root, mode = sys.argv[1], sys.argv[2]
sys.path.insert(0, repo_root)
from paddleocr import PaddleOCR
from tests.deskew_validation import apply_deskew
from tests.run_lesson41_angle_sweep import CLEAN_PDF, _render_page_bgr, _rotate_expanded

proc = psutil.Process()
rss_samples = [proc.memory_info().rss]
clean = _render_page_bgr(CLEAN_PDF, 300)

if mode == "A_warm_same_shape":
    pages = [("clean_1", clean), ("clean_2", clean), ("clean_3", clean), ("clean_4", clean)]
    enable_mkldnn = True
elif mode == "B_warm_varying_shape":
    pages = [(f"rot_{a:+.1f}", apply_deskew(_rotate_expanded(clean, a), expand_canvas=True)[0]) for a in (1.0, 2.0, 3.5, 5.0)]
    enable_mkldnn = True
elif mode == "D_warm_varying_mkldnn_off":
    pages = [(f"rot_{a:+.1f}", apply_deskew(_rotate_expanded(clean, a), expand_canvas=True)[0]) for a in (1.0, 2.0, 3.5, 5.0)]
    enable_mkldnn = False
else:
    raise ValueError(mode)

t_start = time.perf_counter()
t0 = time.perf_counter()
kwargs = {"lang": "en", "device": "cpu", "use_doc_unwarping": False}
if not enable_mkldnn:
    kwargs["enable_mkldnn"] = False
ocr = PaddleOCR(**kwargs)
init_s = round(time.perf_counter() - t0, 3)
rss_samples.append(proc.memory_info().rss)

page_results = []
succeeded = 0
failed = 0
with tempfile.TemporaryDirectory() as tmp:
    for label, img in pages:
        p = pathlib.Path(tmp) / f"{label}.png"
        cv2.imwrite(str(p), img)
        ti = time.perf_counter()
        try:
            res = list(ocr.predict(str(p)))[0].json.get("res", {})
            infer_s = round(time.perf_counter() - ti, 3)
            rss_samples.append(proc.memory_info().rss)
            succeeded += 1
            page_results.append({"label": label, "shape": [img.shape[0], img.shape[1]], "ok": True, "regions": len(res.get("rec_texts", [])), "infer_s": infer_s})
        except Exception as exc:
            infer_s = round(time.perf_counter() - ti, 3)
            rss_samples.append(proc.memory_info().rss)
            failed += 1
            page_results.append({"label": label, "shape": [img.shape[0], img.shape[1]], "ok": False, "error": f"{type(exc).__name__}: {exc}", "infer_s": infer_s})

out = {
    "mode": mode,
    "enable_mkldnn": enable_mkldnn,
    "init_s": init_s,
    "total_s": round(time.perf_counter() - t_start, 3),
    "succeeded_pages": succeeded,
    "failed_pages": failed,
    "peak_rss_mb": round(max(rss_samples) / (1024 * 1024), 1),
    "pages": page_results,
}
print("RESULT_JSON:" + json.dumps(out))
"""

_PHASE3_SINGLE_FRESH_WORKER = r"""
import json, pathlib, sys, tempfile, time, cv2, psutil
repo_root, angle_s = sys.argv[1], sys.argv[2]
sys.path.insert(0, repo_root)
from paddleocr import PaddleOCR
from tests.deskew_validation import apply_deskew
from tests.run_lesson41_angle_sweep import CLEAN_PDF, _render_page_bgr, _rotate_expanded

proc = psutil.Process()
a = float(angle_s)
clean = _render_page_bgr(CLEAN_PDF, 300)
img, _ = apply_deskew(_rotate_expanded(clean, a), expand_canvas=True)

t_start = time.perf_counter()
t0 = time.perf_counter()
ocr = PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)
init_s = round(time.perf_counter() - t0, 3)
with tempfile.TemporaryDirectory() as tmp:
    p = pathlib.Path(tmp) / f"rot_{a:+.1f}.png"
    cv2.imwrite(str(p), img)
    ti = time.perf_counter()
    res = list(ocr.predict(str(p)))[0].json.get("res", {})
    infer_s = round(time.perf_counter() - ti, 3)
rss_mb = round(proc.memory_info().rss / (1024 * 1024), 1)
print("RESULT_JSON:" + json.dumps({
    "label": f"rot_{a:+.1f}",
    "shape": [img.shape[0], img.shape[1]],
    "ok": True,
    "regions": len(res.get("rec_texts", [])),
    "init_s": init_s,
    "infer_s": infer_s,
    "total_s": round(time.perf_counter() - t_start, 3),
    "rss_mb": rss_mb,
}))
"""


def _save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def run_phase1() -> dict[str, Any]:
    clean = _render_page_bgr(CLEAN_PDF, 300)
    cases: dict[str, np.ndarray] = {
        "clean_boq": clean,
        "low_quality_boq": _render_page_bgr(FIXTURE_DIR / "synthetic_boq_low_quality.pdf", 300),
        "missing_invalid_boq": _render_page_bgr(FIXTURE_DIR / "synthetic_boq_missing_invalid_fields.pdf", 300),
        "tableless_spec_page": _render_page_bgr(SPEC_PDF, 300),
        "multi_orientation_page": _make_multi_orientation_page(),
    }
    for a in ALL_ANGLES:
        cases[f"skewed_{a:+.1f}deg"] = _rotate_expanded(clean, a)

    results = {}
    for name, img in cases.items():
        _, meta = apply_deskew(img, max_weighted_mad_deg=DEFAULT_MAX_WEIGHTED_MAD_DEG, expand_canvas=True)
        results[name] = {
            "estimated_angle_deg": meta["estimated_angle_deg"],
            "weighted_mad_deg": meta["weighted_mad_deg"],
            "max_weighted_mad_deg": meta["max_weighted_mad_deg"],
            "applied": meta["applied"],
            "reason": meta["reason"],
            "line_count": meta["line_count"],
        }
        print(
            f"[P1 | {name}] est={meta['estimated_angle_deg']:+.3f} mad={meta['weighted_mad_deg']} "
            f"applied={meta['applied']} reason={meta['reason']}",
            flush=True,
        )
    return {"threshold_deg": DEFAULT_MAX_WEIGHTED_MAD_DEG, "cases": results}


def run_phase2(p12: dict[str, Any]) -> None:
    OVERLAY_DIR.mkdir(parents=True, exist_ok=True)
    for a in ALL_ANGLES:
        ov_path = str(OVERLAY_DIR / f"overlay_rot_{a:+.1f}.png")
        proc = subprocess.run(
            [sys.executable, "-c", _PHASE2_WORKER, str(REPO_ROOT), str(a), ov_path],
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        hits = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT_JSON:")]
        if proc.returncode != 0 or not hits:
            entry = {"actual_ccw_deg": a, "error": (proc.stderr or proc.stdout)[-800:]}
            print(f"[P2 | {a:+.1f}] FAILED rc={proc.returncode}", flush=True)
        else:
            entry = json.loads(hits[0][12:])
            print(
                f"[P2 | {a:+.1f}] {entry['polygon_source']} {entry['valid_mapped_regions']}/{entry['total_regions']} valid "
                f"oob={entry['out_of_bounds_regions']} ord_fail={entry['polygon_ordering_failures']} "
                f"max_err={entry['max_roundtrip_error_px']}px mean_err={entry['mean_roundtrip_error_px']}px ocr={entry['ocr_s']}s",
                flush=True,
            )
        p12["phase2_coordinates"].append(entry)
        _save_json(PHASE12_JSON, p12)


def run_phase3() -> None:
    p3: dict[str, Any] = {"experiments": []}
    for mode in ("A_warm_same_shape", "B_warm_varying_shape", "D_warm_varying_mkldnn_off"):
        print(f"[P3 | {mode}] running ...", flush=True)
        proc = subprocess.run(
            [sys.executable, "-c", _PHASE3_WARM_WORKER, str(REPO_ROOT), mode],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        hits = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT_JSON:")]
        if proc.returncode != 0 or not hits:
            entry = {"mode": mode, "error": (proc.stderr or proc.stdout)[-1000:], "returncode": proc.returncode}
            print(f"[P3 | {mode}] PROCESS FAILED rc={proc.returncode}", flush=True)
        else:
            entry = json.loads(hits[0][12:])
            print(
                f"[P3 | {mode}] ok={entry['succeeded_pages']} fail={entry['failed_pages']} "
                f"init={entry['init_s']}s total={entry['total_s']}s peak_rss={entry['peak_rss_mb']}MB",
                flush=True,
            )
        p3["experiments"].append(entry)
        _save_json(PHASE3_JSON, p3)

    # C: Fresh process per page
    print("[P3 | C_fresh_per_page] running ...", flush=True)
    t_all = time.perf_counter()
    c_pages = []
    ok_n = 0
    fail_n = 0
    peak_rss = 0.0
    sum_init = 0.0
    for a in VARYING_ANGLES:
        proc = subprocess.run(
            [sys.executable, "-c", _PHASE3_SINGLE_FRESH_WORKER, str(REPO_ROOT), str(a)],
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        hits = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT_JSON:")]
        if proc.returncode != 0 or not hits:
            fail_n += 1
            c_pages.append({"label": f"rot_{a:+.1f}", "ok": False, "error": (proc.stderr or proc.stdout)[-600:]})
        else:
            r = json.loads(hits[0][12:])
            ok_n += 1
            sum_init += r["init_s"]
            peak_rss = max(peak_rss, r["rss_mb"])
            c_pages.append(r)
    c_entry = {
        "mode": "C_fresh_per_page",
        "enable_mkldnn": True,
        "init_s_total": round(sum_init, 3),
        "total_s": round(time.perf_counter() - t_all, 3),
        "succeeded_pages": ok_n,
        "failed_pages": fail_n,
        "peak_rss_mb": round(peak_rss, 1),
        "pages": c_pages,
    }
    print(f"[P3 | C_fresh_per_page] ok={ok_n} fail={fail_n} init_sum={c_entry['init_s_total']}s total={c_entry['total_s']}s peak_rss={c_entry['peak_rss_mb']}MB", flush=True)
    p3["experiments"].append(c_entry)
    _save_json(PHASE3_JSON, p3)


def main() -> None:
    phase = sys.argv[1] if len(sys.argv) > 1 else "all"
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if phase in ("all", "p12"):
        p12: dict[str, Any] = {"phase1_angle_spread": run_phase1(), "phase2_coordinates": []}
        _save_json(PHASE12_JSON, p12)
        if phase in ("all", "p12"):
            run_phase2(p12)
    if phase in ("all", "p3"):
        run_phase3()
    print("Lesson 4.2 run finished.", flush=True)


if __name__ == "__main__":
    main()
