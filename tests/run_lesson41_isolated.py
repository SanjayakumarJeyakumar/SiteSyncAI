"""Run remaining Lesson 4.1 rotated angles (+3.5, -3.5, +5, -5, +8) in isolated subprocesses."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_JSON = REPO_ROOT / "tests" / "ocr_samples" / "synthetic_scanned_boq" / "lesson41_results" / "lesson41_remaining5_report.json"
ANGLES = [3.5, -3.5, 5.0, -5.0, 8.0]

WORKER = r"""
import json, pathlib, sys, tempfile, time, cv2
repo_root, angle_s = sys.argv[1], sys.argv[2]
sys.path.insert(0, repo_root)
from paddleocr import PaddleOCR
from tests.boq_ocr_parser import parse_boq_document
from tests.deskew_validation import apply_deskew, estimate_skew_angle_hough, map_point_to_original
from tests.run_lesson41_angle_sweep import _render_page_bgr, _rotate_expanded, _eval_boq, _header_y_spread, CLEAN_PDF, CLEAN_GT

a = float(angle_s)
gt = json.loads(CLEAN_GT.read_text(encoding="utf-8"))
clean = _render_page_bgr(CLEAN_PDF, 300)
sk = _rotate_expanded(clean, a)
t0 = time.perf_counter()
corr, m = apply_deskew(sk, expand_canvas=True)
ds = round(time.perf_counter() - t0, 4)
res_ang, _ = estimate_skew_angle_hough(corr)

ocr = PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)
with tempfile.TemporaryDirectory() as tmp:
    p = pathlib.Path(tmp) / "d.png"
    cv2.imwrite(str(p), corr)
    t1 = time.perf_counter()
    res = list(ocr.predict(str(p)))[0].json.get("res", {})
    ocr_s = round(time.perf_counter() - t1, 3)

texts = res.get("rec_texts", [])
boxes = res.get("rec_boxes", [])
scores = [float(x) for x in res.get("rec_scores", [])]
parsed = parse_boq_document([{"page_number": 1, "image": f"rot_{a}", "result": {"res": res}}])
ev = _eval_boq(parsed, gt)

coord_ok = None
if boxes and m["inverse_matrix_2x3"] is not None:
    b0 = boxes[0]
    ox, oy = map_point_to_original((float(b0[0]) + float(b0[2])) / 2.0, (float(b0[1]) + float(b0[3])) / 2.0, m["inverse_matrix_2x3"])
    coord_ok = (0.0 <= ox <= sk.shape[1]) and (0.0 <= oy <= sk.shape[0])

out = {
    "actual_ccw_deg": a,
    "expected_image_slope_deg": -a,
    "estimated_angle_deg": m["estimated_angle_deg"],
    "estimation_error_deg": round(m["estimated_angle_deg"] + a, 3),
    "weighted_mad_deg": m["weighted_mad_deg"],
    "applied": m["applied"],
    "residual_skew_deg": res_ang,
    "header_y_spread_px": _header_y_spread(texts, boxes),
    "original_shape": m["original_shape"],
    "output_shape": m["output_shape"],
    "coord_in_bounds": coord_ok,
    "deskew_s": ds,
    "ocr_s": ocr_s,
    "region_count": len(texts),
    "avg_conf": round(sum(scores) / len(scores), 4) if scores else None,
    **ev,
}
print("RESULT_JSON:" + json.dumps(out))
"""


def main() -> None:
    rows = []
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    for a in ANGLES:
        proc = subprocess.run([sys.executable, "-c", WORKER, str(REPO_ROOT), str(a)], capture_output=True, text=True, timeout=180, check=False)
        hits = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT_JSON:")]
        if proc.returncode != 0 or not hits:
            print(f"[ANGLE {a:+.1f}] FAILED rc={proc.returncode}", flush=True)
            rows.append({"actual_ccw_deg": a, "error": (proc.stderr or proc.stdout)[-800:]})
        else:
            r = json.loads(hits[0][12:])
            rows.append(r)
            print(f"[ANGLE {a:+.1f}] est={r['estimated_angle_deg']:+.3f} res={r['residual_skew_deg']:+.3f} items={r['items_got']}/5 fields={r['fields_exact']}/35 y_spread={r['header_y_spread_px']} ocr={r['ocr_s']}s", flush=True)
        OUT_JSON.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print(f"Saved {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
