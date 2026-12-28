"""Docling Practical Lesson 1 — First PDF Document Conversion.

MUST be executed with the isolated environment:
    .venv-docling\\Scripts\\python.exe tests\\docling_lesson1.py
"""

from __future__ import annotations

import importlib.metadata
import json
from pathlib import Path
import time

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.document_converter import DocumentConverter, PdfFormatOption

REPO_ROOT = Path(__file__).resolve().parent.parent
INPUT_PDF = REPO_ROOT / "tests" / "ocr_samples" / "SiteSyncAI_Sample_01_BOQ.pdf"
OUTPUT_DIR = REPO_ROOT / "tests" / "ocr_samples" / "docling_lesson1"


def main() -> None:
    if not INPUT_PDF.is_file():
        raise FileNotFoundError(f"Input PDF not found: {INPUT_PDF}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    md_path = OUTPUT_DIR / "boq_docling.md"
    json_path = OUTPUT_DIR / "boq_docling.json"
    summary_path = OUTPUT_DIR / "conversion_summary.json"

    t0 = time.perf_counter()
    pipeline_options = PdfPipelineOptions(do_ocr=False)
    converter = DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)
        }
    )
    conv_result = converter.convert(INPUT_PDF)
    duration_s = round(time.perf_counter() - t0, 3)

    doc = conv_result.document

    # Export Markdown and full JSON document representation.
    markdown_text = doc.export_to_markdown()
    doc_dict = doc.export_to_dict()

    md_path.write_text(markdown_text, encoding="utf-8")
    json_path.write_text(json.dumps(doc_dict, indent=2, ensure_ascii=False), encoding="utf-8")

    # Summarize structure directly from the DoclingDocument object.
    texts = list(getattr(doc, "texts", []) or [])
    headings = [
        {"label": str(getattr(t, "label", "")), "text": getattr(t, "text", "")}
        for t in texts
        if "header" in str(getattr(t, "label", "")).lower()
        or "title" in str(getattr(t, "label", "")).lower()
    ]
    paragraphs = [
        {"label": str(getattr(t, "label", "")), "text": getattr(t, "text", "")}
        for t in texts
        if t not in headings and str(getattr(t, "label", "")).lower() in ("text", "paragraph", "list_item")
    ]

    tables_summary = []
    for idx, table in enumerate(getattr(doc, "tables", []) or [], start=1):
        data = getattr(table, "data", None)
        num_rows = getattr(data, "num_rows", None) if data is not None else None
        num_cols = getattr(data, "num_cols", None) if data is not None else None
        grid_preview = []
        if data is not None and getattr(data, "grid", None):
            for row in data.grid:
                grid_preview.append([getattr(cell, "text", "") for cell in row])
        tables_summary.append({
            "table_index": idx,
            "num_rows": num_rows,
            "num_cols": num_cols,
            "grid": grid_preview,
        })

    errors = [str(e) for e in (getattr(conv_result, "errors", None) or [])]
    summary = {
        "docling_version": importlib.metadata.version("docling"),
        "do_ocr": False,
        "source_pdf": str(INPUT_PDF.relative_to(REPO_ROOT)),
        "source_size_bytes": INPUT_PDF.stat().st_size,
        "conversion_status": str(getattr(conv_result, "status", "unknown")),
        "duration_seconds": duration_s,
        "page_count": len(getattr(doc, "pages", {}) or {}),
        "text_item_count": len(texts),
        "heading_count": len(headings),
        "headings": headings,
        "paragraph_count": len(paragraphs),
        "table_count": len(tables_summary),
        "tables": tables_summary,
        "errors": errors,
        "outputs": {
            "markdown": str(md_path.relative_to(REPO_ROOT)),
            "json": str(json_path.relative_to(REPO_ROOT)),
        },
    }
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print("\n--- MARKDOWN PREVIEW ---")
    print(markdown_text)


if __name__ == "__main__":
    main()
