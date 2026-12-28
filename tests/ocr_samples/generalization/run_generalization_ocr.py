"""Run existing CPU PaddleOCR on all generalization BOQ rendered pages."""

from __future__ import annotations

import json
from pathlib import Path

# Import PyTorch before Paddle (Windows DLL import order).
import torch  # noqa: F401
import paddle  # noqa: F401
from paddleocr import PaddleOCR

GEN_DIR = Path(__file__).resolve().parent
RENDER_DIR = GEN_DIR / "rendered"

DOCS = [
    ("doc_a", "doc_a_ocr_result.json", ["doc_a_page_1.png"]),
    ("doc_b", "doc_b_ocr_result.json", ["doc_b_page_1.png"]),
    ("doc_c", "doc_c_ocr_result.json", ["doc_c_page_1.png", "doc_c_page_2.png"]),
]


def main() -> None:
    ocr = PaddleOCR(lang="en", device="cpu")
    for doc_id, out_name, img_names in DOCS:
        pages_out = []
        for page_num, img_name in enumerate(img_names, start=1):
            img_path = RENDER_DIR / img_name
            results = ocr.predict(str(img_path))
            for r in results:
                pages_out.append({
                    "page_number": page_num,
                    "image": str(img_path),
                    "result": r.json,
                })
            print(f"OCR done: {doc_id} page {page_num} ({img_name})")
        out_path = RENDER_DIR / out_name
        out_path.write_text(json.dumps(pages_out, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Saved: {out_path}")


if __name__ == "__main__":
    main()
