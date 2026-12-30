"""Isolated fresh-process PaddleOCR benchmark worker (Phase 8C.6).

Runs strictly inside ``.venv-paddleocr``. Does not modify production defaults.
Flushes stage timestamps to stdout/stderr so timeout diagnostics are never lost.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[4]
RUNNER_DIR = REPO_ROOT / "backend" / "workers" / "runners"
if str(RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNER_DIR))


def _rss_mb() -> float | None:
    try:
        import psutil

        return round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except Exception:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input-image", required=True)
    parser.add_argument("--output-json", required=True)
    parser.add_argument("--use-textline-orientation", choices=["true", "false"], required=True)
    args = parser.parse_args(argv)

    use_ori = args.use_textline_orientation == "true"
    img_path = Path(args.input_image)
    out_path = Path(args.output_json)
    t_total = time.perf_counter()

    def log_stage(stage: str, **kw) -> None:
        msg = {"stage": stage, "elapsed_s": round(time.perf_counter() - t_total, 3), "rss_mb": _rss_mb(), **kw}
        print("STAGE " + json.dumps(msg), flush=True)

    log_stage("start", use_textline_orientation=use_ori)

    t0 = time.perf_counter()
    import cv2

    img = cv2.imread(str(img_path), cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        raise RuntimeError(f"Failed to read image: {img_path}")
    image_load_s = round(time.perf_counter() - t0, 4)
    img_h, img_w = int(img.shape[0]), int(img.shape[1])
    log_stage("image_load_done", duration_s=image_load_s, width=img_w, height=img_h)

    deskew_meta = {"applied": False}
    ocr_input_path = str(img_path)
    with tempfile.TemporaryDirectory() as td:
        t0 = time.perf_counter()
        from deskew import apply_deskew

        corr, dm = apply_deskew(
            img,
            threshold_deg=0.5,
            max_correction_deg=12.0,
            max_weighted_mad_deg=0.45,
            min_line_count=10,
            expand_canvas=True,
            max_dilated_fg_ratio=0.90,
        )
        deskew_meta = dm
        if dm.get("applied"):
            cp = Path(td) / "deskewed.png"
            cv2.imwrite(str(cp), corr)
            ocr_input_path = str(cp)
        deskew_s = round(time.perf_counter() - t0, 4)
        log_stage("deskew_done", duration_s=deskew_s, applied=dm.get("applied"), reason=dm.get("reason"))

        t0 = time.perf_counter()
        import paddle  # noqa: F401
        from paddleocr import PaddleOCR

        ocr = PaddleOCR(
            lang="en",
            device="cpu",
            use_doc_unwarping=False,
            use_textline_orientation=use_ori,
        )
        init_s = round(time.perf_counter() - t0, 3)
        log_stage("model_init_done", duration_s=init_s)

        t0 = time.perf_counter()
        log_stage("ocr_predict_start")
        results = list(ocr.predict(ocr_input_path))
        ocr_predict_s = round(time.perf_counter() - t0, 3)
        log_stage("ocr_predict_done", duration_s=ocr_predict_s)

    t0 = time.perf_counter()
    res_json = results[0].json if results else {"res": {}}
    inner = res_json.get("res") or {}
    texts = [str(t) for t in (inner.get("rec_texts") or [])]
    scores = [float(s) for s in (inner.get("rec_scores") or []) if s is not None]
    joined = "\n".join(texts)
    avg_conf = round(sum(scores) / len(scores), 4) if scores else None
    post_s = round(time.perf_counter() - t0, 4)
    total_s = round(time.perf_counter() - t_total, 3)
    log_stage("post_process_done", duration_s=post_s, regions=len(texts), chars=len(joined), avg_conf=avg_conf)

    payload = {
        "ok": True,
        "status": "ok",
        "width": img_w,
        "height": img_h,
        "use_textline_orientation": use_ori,
        "timings": {
            "image_load_s": image_load_s,
            "deskew_s": deskew_s,
            "model_init_s": init_s,
            "ocr_predict_s": ocr_predict_s,
            "post_process_s": post_s,
            "total_s": total_s,
            "det_cls_rec_breakdown": "not_exposed_by_public_predict_api",
        },
        "metrics": {
            "region_count": len(texts),
            "char_count": len(joined),
            "avg_confidence": avg_conf,
            "rss_mb": _rss_mb(),
        },
        "deskew": {
            "applied": deskew_meta.get("applied"),
            "reason": deskew_meta.get("reason"),
            "line_count": deskew_meta.get("line_count"),
            "estimated_angle_deg": deskew_meta.get("estimated_angle_deg"),
        },
        "texts": texts,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
