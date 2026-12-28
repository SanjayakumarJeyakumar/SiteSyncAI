"""Standalone per-page PaddleOCR CLI runner — execute strictly inside `.venv-paddleocr`.

Zero imports from ``backend.services.document_processing`` or ``tests.*``.
Runs CPU PaddleOCR with MKLDNN ON in a fresh process per page (Lesson 4.2 validated),
applying conditional Hough deskewing via sibling ``deskew.py``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import time

# Allow importing sibling deskew.py when executed as a standalone script path.
_RUNNER_DIR = Path(__file__).resolve().parent
if str(_RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(_RUNNER_DIR))


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _rss_mb() -> float | None:
    try:
        import psutil

        return round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except Exception:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated per-page PaddleOCR runner.")
    parser.add_argument("--input-image", required=True, help="Path to rendered page PNG.")
    parser.add_argument("--output-json", required=True, help="Path to write JSON output.")
    parser.add_argument("--config-json", default="{}", help="JSON deskew configuration.")
    args = parser.parse_args(argv)

    img_path = Path(args.input_image)
    out_path = Path(args.output_json)
    cfg = json.loads(args.config_json or "{}")

    import cv2

    img = cv2.imread(str(img_path), cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        _write_json(
            out_path,
            {"ok": False, "error_code": "INVALID_IMAGE", "error": f"Failed to read image: {img_path.name}"},
        )
        return 0

    deskew_meta: dict = {
        "applied": False,
        "reason": "disabled",
        "estimated_angle_deg": None,
        "weighted_mad_deg": None,
        "threshold_deg": cfg.get("threshold_deg", 0.5),
        "max_correction_deg": cfg.get("max_correction_deg", 12.0),
        "max_weighted_mad_deg": cfg.get("max_weighted_mad_deg", 0.45),
        "min_line_count": cfg.get("min_line_count", 10),
        "line_count": 0,
        "hough_seconds": None,
        "original_shape": [int(img.shape[0]), int(img.shape[1])],
        "output_shape": [int(img.shape[0]), int(img.shape[1])],
        "expand_canvas": cfg.get("expand_canvas", True),
        "transform_matrix_2x3": None,
        "inverse_matrix_2x3": None,
    }
    deskew_s = 0.0
    ocr_input_path = str(img_path)

    with tempfile.TemporaryDirectory() as tmp_dir:
        if cfg.get("enable_deskew", True):
            t_ds = time.perf_counter()
            try:
                from deskew import apply_deskew

                corr, dm = apply_deskew(
                    img,
                    threshold_deg=cfg.get("threshold_deg", 0.5),
                    max_correction_deg=cfg.get("max_correction_deg", 12.0),
                    max_weighted_mad_deg=cfg.get("max_weighted_mad_deg", 0.45),
                    min_line_count=cfg.get("min_line_count", 10),
                    expand_canvas=cfg.get("expand_canvas", True),
                    max_dilated_fg_ratio=cfg.get("max_dilated_fg_ratio", 0.90),
                )
                deskew_meta = dm
                if dm.get("applied"):
                    corr_path = Path(tmp_dir) / "deskewed.png"
                    if not cv2.imwrite(str(corr_path), corr):
                        raise RuntimeError("Failed to write deskewed image.")
                    ocr_input_path = str(corr_path)
            except Exception as exc:
                deskew_meta = {
                    **deskew_meta,
                    "applied": False,
                    "reason": "deskew_error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            deskew_s = round(time.perf_counter() - t_ds, 4)

        t_init = time.perf_counter()
        try:
            import paddle  # noqa: F401
            from paddleocr import PaddleOCR

            ocr = PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)
        except Exception as exc:
            _write_json(
                out_path,
                {
                    "ok": False,
                    "error_code": "OCR_INIT_FAILED",
                    "error": f"{type(exc).__name__}: {exc}",
                    "deskew": deskew_meta,
                    "deskew_seconds": deskew_s,
                    "rss_mb": _rss_mb(),
                },
            )
            return 0
        init_s = round(time.perf_counter() - t_init, 3)

        t_ocr = time.perf_counter()
        try:
            results = list(ocr.predict(ocr_input_path))
            res_json = results[0].json if results else {"res": {}}
        except Exception as exc:
            _write_json(
                out_path,
                {
                    "ok": False,
                    "error_code": "OCR_INFERENCE_FAILED",
                    "error": f"{type(exc).__name__}: {exc}",
                    "deskew": deskew_meta,
                    "deskew_seconds": deskew_s,
                    "init_seconds": init_s,
                    "rss_mb": _rss_mb(),
                },
            )
            return 0
        ocr_s = round(time.perf_counter() - t_ocr, 3)

    res_inner = res_json.get("res") or {}
    raw_texts = res_inner.get("rec_texts") or []
    _write_json(
        out_path,
        {
            "ok": True,
            "result": res_json,
            "deskew": deskew_meta,
            "deskew_seconds": deskew_s,
            "init_seconds": init_s,
            "ocr_seconds": ocr_s,
            "raw_region_count": len(raw_texts),
            "rss_mb": _rss_mb(),
        },
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
