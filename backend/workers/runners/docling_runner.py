"""Standalone Docling CLI runner — execute strictly inside `.venv-docling`.

Zero imports from ``backend.services.document_processing`` or ``tests.*``.
Configures ``PdfPipelineOptions(do_ocr=False)`` so digital PDFs never invoke RapidOCR.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated Docling PDF exporter.")
    parser.add_argument("--input-pdf", required=True, help="Path to input digital PDF.")
    parser.add_argument("--output-json", required=True, help="Path to write JSON output.")
    args = parser.parse_args(argv)

    pdf_path = Path(args.input_pdf)
    out_path = Path(args.output_json)
    if not pdf_path.is_file():
        _write_json(out_path, {"ok": False, "error_code": "FILE_NOT_FOUND", "error": f"PDF not found: {pdf_path.name}"})
        return 0

    t0 = time.perf_counter()
    try:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption
    except Exception as exc:
        _write_json(out_path, {"ok": False, "error_code": "DOCLING_INIT_FAILED", "error": f"{type(exc).__name__}: {exc}"})
        return 0

    try:
        opts = PdfPipelineOptions(do_ocr=False)
        conv = DocumentConverter(
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)}
        )
        res = conv.convert(pdf_path)
        doc_dict = res.document.export_to_dict()
        _write_json(
            out_path,
            {
                "ok": True,
                "document": doc_dict,
                "duration_seconds": round(time.perf_counter() - t0, 3),
            },
        )
        return 0
    except Exception as exc:
        _write_json(
            out_path,
            {
                "ok": False,
                "error_code": "DOCLING_EXTRACTION_FAILED",
                "error": f"{type(exc).__name__}: {exc}",
                "duration_seconds": round(time.perf_counter() - t0, 3),
            },
        )
        return 0


if __name__ == "__main__":
    sys.exit(main())
