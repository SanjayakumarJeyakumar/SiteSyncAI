"""Controlled ablation: PaddleOCR use_doc_unwarping=True vs False on 4 BOQ pages."""

from __future__ import annotations

import json
from pathlib import Path
import time

# Import PyTorch before Paddle (Windows DLL import order).
import torch  # noqa: F401
import paddle  # noqa: F401
from paddleocr import PaddleOCR

ABLATION_DIR = Path(__file__).resolve().parent
RENDER_DIR = ABLATION_DIR.parent / "rendered"

DOCS = [
    ("doc_a", "doc_a_ocr_result.json", ["doc_a_page_1.png"]),
    ("doc_b", "doc_b_ocr_result.json", ["doc_b_page_1.png"]),
    ("doc_c", "doc_c_ocr_result.json", ["doc_c_page_1.png", "doc_c_page_2.png"]),
]


def run_config(label: str, use_unwarping: bool) -> dict:
    out_dir = ABLATION_DIR / label
    out_dir.mkdir(parents=True, exist_ok=True)
    t_init = time.perf_counter()
    ocr = PaddleOCR(lang="en", device="cpu", use_doc_unwarping=use_unwarping)
    init_s = time.perf_counter() - t_init

    timings: dict[str, float] = {"init_seconds": round(init_s, 3)}
    for doc_id, out_name, img_names in DOCS:
        pages_out = []
        for page_num, img_name in enumerate(img_names, start=1):
            img_path = RENDER_DIR / img_name
            t0 = time.perf_counter()
            results = ocr.predict(str(img_path))
            dt = time.perf_counter() - t0
            timings[img_name] = round(dt, 3)
            for r in results:
                pages_out.append({
                    "page_number": page_num,
                    "image": str(img_path),
                    "result": r.json,
                })
            print(f"[{label}] {doc_id} p{page_num} ({img_name}): {dt:.2f}s", flush=True)
        (out_dir / out_name).write_text(
            json.dumps(pages_out, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    (out_dir / "timings.json").write_text(json.dumps(timings, indent=2), encoding="utf-8")
    return timings


def main() -> None:
    t_enabled = run_config("enabled", True)
    t_disabled = run_config("disabled", False)
    print("DONE enabled:", t_enabled)
    print("DONE disabled:", t_disabled)


if __name__ == "__main__":
    main()
