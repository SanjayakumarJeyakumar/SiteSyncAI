"""Isolated Document Extraction Router Prototype (Stage 2C + Lesson 5.2).

Classifies PDFs deterministically as ``digital``, ``scanned``, ``empty``, or
``UNSUPPORTED_MIXED_DOCUMENT``:
- Digital PDFs -> ``.venv-docling`` subprocess (1 per document, ``do_ocr=False``).
- Scanned PDFs -> 1 fresh ``.venv-paddleocr`` subprocess per page (MKLDNN ON,
  sequential, conditional Hough deskewing via ``tests/deskew_validation.py``).

Never loads PaddleOCR or Docling into the main ``.venv`` orchestrator.
Does NOT modify backend, frontend, BIM, database, or parser modules.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any
from uuid import uuid4

from tests.boq_ocr_parser import parse_boq_document

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DOCLING_PYTHON = REPO_ROOT / ".venv-docling" / "Scripts" / "python.exe"
DEFAULT_PADDLE_PYTHON = REPO_ROOT / ".venv-paddleocr" / "Scripts" / "python.exe"

MIN_DIGITAL_CHARS = 50
MIN_EMPTY_CHARS = 10
SCANNED_IMAGE_COVERAGE_THRESHOLD = 0.50
EMPTY_IMAGE_COVERAGE_THRESHOLD = 0.05

DEFAULT_ENABLE_DESKEW = True
DEFAULT_DESKEW_THRESHOLD_DEG = 0.5
DEFAULT_DESKEW_MAX_CORRECTION_DEG = 12.0
DEFAULT_DESKEW_MAX_WEIGHTED_MAD_DEG = 0.45
DEFAULT_DESKEW_MIN_LINE_COUNT = 10
DEFAULT_DESKEW_EXPAND_CANVAS = True
DEFAULT_RENDER_DPI = 300

_DOCLING_WORKER_CODE = r"""
import json, pathlib, sys
repo_root, pdf_path, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, repo_root)
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.document_converter import DocumentConverter, PdfFormatOption
from tests.docling_boq_normalizer import normalize_docling_boq

opts = PdfPipelineOptions(do_ocr=False)
conv = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})
res = conv.convert(pathlib.Path(pdf_path))
normalized = normalize_docling_boq(res.document.export_to_dict())
pathlib.Path(out_path).write_text(json.dumps(normalized, ensure_ascii=False), encoding="utf-8")
"""

_PADDLE_PAGE_WORKER_CODE = r"""
import json, pathlib, sys, tempfile, time
repo_root, img_path, out_path, cfg_json = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
sys.path.insert(0, repo_root)
cfg = json.loads(cfg_json)

def _write(payload):
    pathlib.Path(out_path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

def _rss_mb():
    try:
        import psutil
        return round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except Exception:
        return None

import cv2
img = cv2.imread(img_path, cv2.IMREAD_COLOR)
if img is None or img.size == 0:
    _write({"ok": False, "error_code": "INVALID_IMAGE", "error": f"Failed to read rendered image: {img_path}"})
    sys.exit(0)

deskew_s = 0.0
deskew_meta = {
    "applied": False,
    "reason": "disabled",
    "estimated_angle_deg": None,
    "weighted_mad_deg": None,
    "threshold_deg": cfg["threshold_deg"],
    "max_correction_deg": cfg["max_correction_deg"],
    "max_weighted_mad_deg": cfg["max_weighted_mad_deg"],
    "min_line_count": cfg["min_line_count"],
    "line_count": 0,
    "hough_seconds": None,
    "original_shape": [int(img.shape[0]), int(img.shape[1])],
    "output_shape": [int(img.shape[0]), int(img.shape[1])],
    "expand_canvas": cfg["expand_canvas"],
    "transform_matrix_2x3": None,
    "inverse_matrix_2x3": None,
}
ocr_input_path = img_path
tmp_ctx = tempfile.TemporaryDirectory()
try:
    if cfg["enable_deskew"]:
        t_ds = time.perf_counter()
        try:
            from tests.deskew_validation import apply_deskew
            corr, dm = apply_deskew(
                img,
                threshold_deg=cfg["threshold_deg"],
                max_correction_deg=cfg["max_correction_deg"],
                max_weighted_mad_deg=cfg["max_weighted_mad_deg"],
                min_line_count=cfg["min_line_count"],
                expand_canvas=cfg["expand_canvas"],
            )
            deskew_meta = dm
            if dm.get("applied"):
                corr_path = str(pathlib.Path(tmp_ctx.name) / "deskewed.png")
                if not cv2.imwrite(corr_path, corr):
                    raise RuntimeError("Failed to write deskewed image.")
                ocr_input_path = corr_path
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
        # Keep MKLDNN ON in fresh per-page subprocesses (Lesson 4.2 C_fresh_per_page).
        ocr = PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)
    except Exception as exc:
        _write({
            "ok": False,
            "error_code": "OCR_INIT_FAILED",
            "error": f"{type(exc).__name__}: {exc}",
            "deskew": deskew_meta,
            "deskew_seconds": deskew_s,
            "rss_mb": _rss_mb(),
        })
        sys.exit(0)
    init_s = round(time.perf_counter() - t_init, 3)

    t_ocr = time.perf_counter()
    try:
        results = list(ocr.predict(ocr_input_path))
        res_json = results[0].json if results else {"res": {}}
    except Exception as exc:
        _write({
            "ok": False,
            "error_code": "OCR_INFERENCE_FAILED",
            "error": f"{type(exc).__name__}: {exc}",
            "deskew": deskew_meta,
            "deskew_seconds": deskew_s,
            "init_seconds": init_s,
            "rss_mb": _rss_mb(),
        })
        sys.exit(0)
    ocr_s = round(time.perf_counter() - t_ocr, 3)

    res_inner = res_json.get("res") or {}
    raw_texts = res_inner.get("rec_texts") or []
    _write({
        "ok": True,
        "result": res_json,
        "deskew": deskew_meta,
        "deskew_seconds": deskew_s,
        "init_seconds": init_s,
        "ocr_seconds": ocr_s,
        "raw_region_count": len(raw_texts),
        "rss_mb": _rss_mb(),
    })
finally:
    tmp_ctx.cleanup()
"""

_FIELDS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")


def _map_polygon_to_original(
    corners: list[list[float]] | list[tuple[float, float]] | None,
    inverse_matrix_2x3: list[list[float]] | None,
) -> list[list[float]] | None:
    if not corners or not inverse_matrix_2x3:
        return None
    m = inverse_matrix_2x3
    return [
        [
            round(m[0][0] * float(x) + m[0][1] * float(y) + m[0][2], 3),
            round(m[1][0] * float(x) + m[1][1] * float(y) + m[1][2], 3),
        ]
        for x, y in corners
    ]


def _box_to_corners(bbox: list[float] | None) -> list[list[float]] | None:
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    x1, y1, x2, y2 = (float(v) for v in bbox)
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]


def _parse_dec_safe(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    try:
        d = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def reconcile_multipage_financials(
    parsed_items: list[dict[str, Any]],
    doc_summary: dict[str, Any],
    *,
    tolerance: Decimal = Decimal("0.01"),
) -> dict[str, Any]:
    """Compute non-mutating page- and document-level financial reconciliation diagnostics."""
    page_counts: dict[str, int] = {}
    page_amounts: dict[str, list[Decimal | None]] = {}
    item_pages: dict[str, set[int]] = {}

    for it in parsed_items:
        pnum = it.get("page_number")
        pkey = str(pnum) if pnum is not None else "unknown"
        page_counts[pkey] = page_counts.get(pkey, 0) + 1
        page_amounts.setdefault(pkey, []).append(_parse_dec_safe(it.get("amount")))
        code = it.get("item")
        if code is not None and isinstance(pnum, int):
            item_pages.setdefault(str(code), set()).add(pnum)

    page_sums: dict[str, str | None] = {}
    for pkey, vals in page_amounts.items():
        if vals and all(v is not None for v in vals):
            page_sums[pkey] = format(sum((v for v in vals if v is not None), Decimal("0")).quantize(Decimal("0.01")), "f")
        else:
            page_sums[pkey] = None

    dup_items = sorted(code for code, pgs in item_pages.items() if len(pgs) > 1)

    # Detect which pages contributed summary rows from summary.provenance
    sum_prov = doc_summary.get("provenance") or {}
    label_pages: dict[str, list[int]] = {}
    all_sum_pages: set[int] = set()
    for skey, entries in sum_prov.items():
        if isinstance(entries, list):
            pgs = sorted({int(e["page_number"]) for e in entries if isinstance(e, dict) and isinstance(e.get("page_number"), int)})
        elif isinstance(entries, dict) and isinstance(entries.get("page_number"), int):
            pgs = [int(entries["page_number"])]
        else:
            pgs = []
        if pgs:
            label_pages[skey] = pgs
            all_sum_pages.update(pgs)

    dup_summary = any(len(pgs) > 1 for pgs in label_pages.values()) or len(all_sum_pages) > 1
    doc_items_sum = _parse_dec_safe(doc_summary.get("items_sum"))
    doc_subtotal = _parse_dec_safe(doc_summary.get("subtotal"))
    warnings: list[str] = []

    if dup_items:
        warnings.append(f"Duplicate item codes detected across pages: {dup_items}.")
    if dup_summary:
        scope_status = "duplicate_summaries_detected"
        warnings.append(f"Summary entries span multiple pages: {sorted(all_sum_pages)}.")
    elif doc_subtotal is None:
        scope_status = "not_found"
    elif doc_items_sum is None:
        scope_status = "incomplete_document_items"
        warnings.append("Document subtotal found, but one or more line items are missing valid amounts.")
    elif abs(doc_items_sum - doc_subtotal) <= tolerance:
        scope_status = "single_page_matches_document"
    else:
        scope_status = "single_page_mismatch_document"
        warnings.append(
            f"Summary subtotal ({doc_subtotal}) does not equal document items sum ({doc_items_sum}); "
            "a page-level summary may not cover all pages."
        )

    return {
        "page_item_counts": page_counts,
        "page_items_sums": page_sums,
        "document_item_count": len(parsed_items),
        "document_items_sum": doc_summary.get("items_sum"),
        "duplicate_item_codes": dup_items,
        "summary_pages_detected": sorted(all_sum_pages),
        "duplicate_summary_detected": dup_summary,
        "summary_scope_status": scope_status,
        "warnings": warnings,
    }


def _derive_outcome_code(
    *,
    extraction_status: str,
    engine: str,
    item_count: int,
    total_raw_regions: int | None,
    error_code: str | None,
) -> str:
    if extraction_status == "EMPTY_DOCUMENT":
        return "BLANK_DOCUMENT"
    if extraction_status == "UNSUPPORTED_MIXED_DOCUMENT":
        return "UNSUPPORTED_MIXED_DOCUMENT"
    if extraction_status == "PARTIAL_SUCCESS":
        return "PARTIAL_EXTRACTION"
    if extraction_status == "FAILED":
        return error_code or "OCR_INFERENCE_FAILED"
    if item_count > 0:
        return "BOQ_EXTRACTED"
    if engine == "paddleocr":
        if total_raw_regions == 0:
            return "OCR_NO_READABLE_TEXT"
        return "BOQ_NOT_DETECTED"
    if engine == "docling":
        return "BOQ_NOT_DETECTED" if (total_raw_regions or 0) > 0 else "NO_EXTRACTABLE_TEXT"
    return "NO_EXTRACTABLE_TEXT"


def _base_response(
    *,
    document_id: str,
    filename: str,
    page_count: int = 0,
    extraction_engine: str = "none",
    extraction_status: str = "FAILED",
    outcome_code: str | None = None,
    classification: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    page_results: list[dict[str, Any]] | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resolved_outcome = outcome_code or _derive_outcome_code(
        extraction_status=extraction_status,
        engine=extraction_engine,
        item_count=0,
        total_raw_regions=None,
        error_code=(error or {}).get("code"),
    )
    return {
        "document": {
            "document_id": document_id,
            "filename": filename,
            "page_count": page_count,
            "document_type": "BOQ",
            "extraction_engine": extraction_engine,
            "extraction_status": extraction_status,
            "outcome_code": resolved_outcome,
        },
        "classification": classification or {"route": "none", "pages": []},
        "items": [],
        "summary": {
            "items_sum": None,
            "subtotal": None,
            "gst_rate_pct": None,
            "gst_amount": None,
            "grand_total": None,
        },
        "validation": {
            "quantity_rate_check": [],
            "subtotal_check": None,
            "gst_check": None,
            "grand_total_check": None,
            "outcome_code": resolved_outcome,
            "summary_provenance": {},
            "reconciliation": None,
            "page_results": page_results or [],
            "warnings": warnings or [],
        },
        "error": error,
    }


def classify_page_metrics(
    *,
    page_number: int,
    char_count: int,
    image_coverage: float,
) -> dict[str, Any]:
    """Classify one page deterministically from extracted text length and image coverage."""
    if char_count < MIN_EMPTY_CHARS and image_coverage < EMPTY_IMAGE_COVERAGE_THRESHOLD:
        kind = "empty"
    elif char_count >= MIN_DIGITAL_CHARS and image_coverage < SCANNED_IMAGE_COVERAGE_THRESHOLD:
        kind = "digital"
    elif image_coverage >= SCANNED_IMAGE_COVERAGE_THRESHOLD and char_count < MIN_DIGITAL_CHARS:
        kind = "scanned"
    elif char_count >= MIN_DIGITAL_CHARS and image_coverage >= SCANNED_IMAGE_COVERAGE_THRESHOLD:
        kind = "mixed"
    else:
        kind = "scanned" if image_coverage >= EMPTY_IMAGE_COVERAGE_THRESHOLD else "digital"
    return {
        "page_number": page_number,
        "char_count": char_count,
        "image_coverage": round(image_coverage, 4),
        "classification": kind,
    }


def decide_document_route(page_classifications: list[dict[str, Any]]) -> str:
    """Decide document-level route strictly when all non-empty pages agree."""
    if not page_classifications:
        return "EMPTY_DOCUMENT"
    active = {p["classification"] for p in page_classifications if p["classification"] != "empty"}
    if not active:
        return "EMPTY_DOCUMENT"
    if "mixed" in active or len(active) > 1:
        return "UNSUPPORTED_MIXED_DOCUMENT"
    only = next(iter(active))
    if only == "digital":
        return "docling"
    if only == "scanned":
        return "paddleocr"
    return "UNSUPPORTED_MIXED_DOCUMENT"


def classify_pdf(pdf_path: Path) -> dict[str, Any]:
    """Inspect every page of ``pdf_path`` via PyMuPDF without modifying the file."""
    import pymupdf

    doc = pymupdf.open(str(pdf_path))
    try:
        page_metrics: list[dict[str, Any]] = []
        for idx, page in enumerate(doc, start=1):
            text = (page.get_text("text") or "").strip()
            meaningful_chars = sum(1 for ch in text if not ch.isspace())
            rect = page.rect
            page_area = max(float(rect.width * rect.height), 1.0)
            img_area = 0.0
            for img in page.get_images(full=True):
                xref = img[0]
                for img_rect in page.get_image_rects(xref):
                    clipped = img_rect & rect
                    if not clipped.is_empty:
                        img_area += float(clipped.width * clipped.height)
            coverage = min(img_area / page_area, 1.0)
            page_metrics.append(
                classify_page_metrics(
                    page_number=idx,
                    char_count=meaningful_chars,
                    image_coverage=coverage,
                )
            )
        route = decide_document_route(page_metrics)
        return {"page_count": len(page_metrics), "route": route, "pages": page_metrics}
    finally:
        doc.close()


def map_to_common_schema(
    raw: dict[str, Any],
    *,
    document_id: str,
    filename: str,
    page_count: int,
    engine: str,
    classification: dict[str, Any],
    page_results: list[dict[str, Any]] | None = None,
    page_polys_by_num: dict[int, list[list[list[float]]]] | None = None,
    page_inv_matrices: dict[int, list[list[float]] | None] | None = None,
    extra_warnings: list[str] | None = None,
    extraction_status_override: str | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Map Docling-normalized or PaddleOCR-parsed output into the backward-compatible common contract."""
    items_out: list[dict[str, Any]] = []
    qr_checks: list[dict[str, Any]] = []
    warnings = list(raw.get("warnings") or [])
    if extra_warnings:
        warnings.extend(extra_warnings)

    for it in raw.get("items") or []:
        raw_prov = it.get("provenance") or {}
        prov_out: dict[str, dict[str, Any] | None] = {}
        for f in _FIELDS:
            entry = raw_prov.get(f)
            if engine == "docling" and isinstance(entry, dict):
                bbox = entry.get("bbox")
                prov_out[f] = {
                    "source_page": entry.get("page_number"),
                    "source_text": entry.get("original_text"),
                    "bbox": bbox,
                    "extraction_method": entry.get("extraction_method", "docling_table"),
                    "source_ref": entry.get("source_ref"),
                    "row_index": entry.get("row_index"),
                    "regions": [
                        {
                            "source_page": entry.get("page_number"),
                            "source_text": entry.get("original_text"),
                            "bbox": bbox,
                            "polygon": None,
                            "original_polygon": None,
                            "source_ref": entry.get("source_ref"),
                            "confidence": None,
                            "flags": [],
                        }
                    ],
                }
            elif engine == "paddleocr" and isinstance(entry, list) and entry:
                first = entry[0]
                regions_out: list[dict[str, Any]] = []
                for e in entry:
                    pnum = e.get("page_number")
                    rid = e.get("region_id")
                    rbbox = e.get("bbox")
                    poly: list[list[float]] | None = None
                    if (
                        page_polys_by_num
                        and isinstance(pnum, int)
                        and isinstance(rid, int)
                        and pnum in page_polys_by_num
                        and 0 <= rid < len(page_polys_by_num[pnum])
                    ):
                        poly = page_polys_by_num[pnum][rid]
                    if poly is None:
                        poly = _box_to_corners(rbbox)
                    inv_m = page_inv_matrices.get(pnum) if (page_inv_matrices and isinstance(pnum, int)) else None
                    orig_poly = _map_polygon_to_original(poly, inv_m) if inv_m else poly
                    regions_out.append(
                        {
                            "source_page": pnum,
                            "source_text": e.get("text"),
                            "bbox": rbbox,
                            "polygon": poly,
                            "original_polygon": orig_poly,
                            "source_ref": f"region:{rid}",
                            "confidence": e.get("confidence"),
                            "flags": list(e.get("heuristic_flags") or []),
                        }
                    )
                prov_out[f] = {
                    "source_page": first.get("page_number"),
                    "source_text": " ".join(str(e.get("text", "")) for e in entry),
                    "bbox": first.get("bbox"),
                    "extraction_method": "paddleocr",
                    "source_ref": f"region:{first.get('region_id')}",
                    "row_index": first.get("row_index"),
                    "regions": regions_out,
                }
            else:
                prov_out[f] = None

        item_flags = (
            list(it.get("heuristic_flags") or [])
            if engine == "paddleocr"
            else list(it.get("validation_flags") or [])
        )
        items_out.append(
            {
                "item": it.get("item"),
                "description": it.get("description"),
                "grade": it.get("grade"),
                "unit": it.get("unit"),
                "quantity": it.get("quantity"),
                "rate": it.get("rate"),
                "amount": it.get("amount"),
                "confidence": (
                    {"average_ocr_confidence": it.get("average_ocr_confidence")}
                    if engine == "paddleocr"
                    else None
                ),
                "flags": item_flags,
                "provenance": prov_out,
            }
        )
        qr_checks.append(
            {
                "item": it.get("item"),
                "calculated_amount": it.get("calculated_amount"),
                "extracted_amount": it.get("amount"),
                "difference": it.get("amount_difference"),
                "valid": it.get("amount_valid"),
                "needs_review": it.get("needs_review", False),
            }
        )

    raw_sum = raw.get("summary") or {}
    if extraction_status_override:
        status = extraction_status_override
    else:
        status = "SUCCESS" if items_out else "EMPTY_EXTRACTION"
    if not items_out and status in ("EMPTY_EXTRACTION", "PARTIAL_SUCCESS"):
        warnings.append("No BOQ items were extracted.")

    reconciliation = reconcile_multipage_financials(raw.get("items") or [], raw_sum)
    total_raw_regions: int | None = None
    if page_results:
        ok_pgs = [p for p in page_results if p.get("status") == "ok"]
        if ok_pgs:
            total_raw_regions = sum(int(p.get("raw_region_count") or 0) for p in ok_pgs)
    outcome_code = _derive_outcome_code(
        extraction_status=status,
        engine=engine,
        item_count=len(items_out),
        total_raw_regions=total_raw_regions,
        error_code=(error or {}).get("code"),
    )

    return {
        "document": {
            "document_id": document_id,
            "filename": filename,
            "page_count": page_count,
            "document_type": "BOQ",
            "extraction_engine": engine,
            "extraction_status": status,
            "outcome_code": outcome_code,
        },
        "classification": classification,
        "items": items_out,
        "summary": {
            "items_sum": raw_sum.get("items_sum"),
            "subtotal": raw_sum.get("subtotal"),
            "gst_rate_pct": raw_sum.get("gst_rate_pct"),
            "gst_amount": raw_sum.get("gst_amount"),
            "grand_total": raw_sum.get("grand_total"),
        },
        "validation": {
            "quantity_rate_check": qr_checks,
            "subtotal_check": raw_sum.get("subtotal_valid"),
            "gst_check": raw_sum.get("gst_valid"),
            "grand_total_check": raw_sum.get("grand_total_valid"),
            "outcome_code": outcome_code,
            "summary_provenance": raw_sum.get("provenance") or {},
            "reconciliation": reconciliation,
            "page_results": page_results or [],
            "warnings": warnings,
        },
        "error": error,
    }


def _run_paddleocr_pages(
    *,
    path: Path,
    doc_id: str,
    page_count: int,
    cls_info: dict[str, Any],
    paddle_python: Path,
    page_timeout_seconds: int,
    render_dpi: int,
    deskew_cfg: dict[str, Any],
    t0: float,
) -> dict[str, Any]:
    """Process each scanned PDF page sequentially in its own fresh ``.venv-paddleocr`` subprocess."""
    import pymupdf

    page_results: list[dict[str, Any]] = []
    valid_pages: list[dict[str, Any]] = []
    page_polys_by_num: dict[int, list[list[list[float]]]] = {}
    page_inv_matrices: dict[int, list[list[float]] | None] = {}
    extra_warnings: list[str] = []
    cfg_json = json.dumps(deskew_cfg)
    mat = pymupdf.Matrix(render_dpi / 72.0, render_dpi / 72.0)

    try:
        doc = pymupdf.open(str(path))
    except Exception as exc:
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            page_count=page_count,
            extraction_engine="paddleocr",
            extraction_status="FAILED",
            classification=cls_info,
            error={"code": "RENDER_FAILED", "message": f"{type(exc).__name__}: {exc}"},
        )

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            for idx in range(1, len(doc) + 1):
                cls_page = cls_info["pages"][idx - 1]
                p_t0 = time.perf_counter()

                if cls_page.get("classification") == "empty":
                    cls_page["deskew"] = None
                    page_results.append(
                        {
                            "page_number": idx,
                            "status": "skipped_empty",
                            "error": None,
                            "duration_seconds": 0.0,
                            "raw_region_count": 0,
                        }
                    )
                    continue

                img_path = tmp_path / f"page_{idx}.png"
                out_json = tmp_path / f"page_{idx}.json"
                try:
                    doc[idx - 1].get_pixmap(matrix=mat, alpha=False).save(str(img_path))
                except Exception as exc:
                    err = {"code": "RENDER_FAILED", "message": f"Page {idx}: {type(exc).__name__}: {exc}"}
                    cls_page["deskew"] = None
                    page_results.append(
                        {
                            "page_number": idx,
                            "status": "failed",
                            "error": err,
                            "duration_seconds": round(time.perf_counter() - p_t0, 3),
                            "raw_region_count": 0,
                        }
                    )
                    extra_warnings.append(f"Page {idx} failed to render: {err['message']}")
                    continue

                cmd = [
                    str(paddle_python),
                    "-c",
                    _PADDLE_PAGE_WORKER_CODE,
                    str(REPO_ROOT),
                    str(img_path),
                    str(out_json),
                    cfg_json,
                ]
                try:
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        timeout=page_timeout_seconds,
                        check=False,
                    )
                except subprocess.TimeoutExpired as exc:
                    err = {
                        "code": "SUBPROCESS_TIMEOUT",
                        "message": f"Page {idx} timed out after {page_timeout_seconds}s ({exc}).",
                    }
                    cls_page["deskew"] = None
                    page_results.append(
                        {
                            "page_number": idx,
                            "status": "timeout",
                            "error": err,
                            "duration_seconds": round(time.perf_counter() - p_t0, 3),
                            "raw_region_count": 0,
                        }
                    )
                    extra_warnings.append(f"Page {idx} timed out after {page_timeout_seconds}s.")
                    continue

                if proc.returncode != 0:
                    err = {
                        "code": "SUBPROCESS_FAILED",
                        "returncode": proc.returncode,
                        "message": (proc.stderr or proc.stdout or "")[-2000:],
                    }
                    cls_page["deskew"] = None
                    page_results.append(
                        {
                            "page_number": idx,
                            "status": "failed",
                            "error": err,
                            "duration_seconds": round(time.perf_counter() - p_t0, 3),
                            "raw_region_count": 0,
                        }
                    )
                    extra_warnings.append(f"Page {idx} OCR subprocess failed (rc={proc.returncode}).")
                    continue

                if not out_json.is_file():
                    err = {
                        "code": "MISSING_OUTPUT_JSON",
                        "message": f"Page {idx}: subprocess exited 0 without writing output JSON.",
                    }
                    cls_page["deskew"] = None
                    page_results.append(
                        {
                            "page_number": idx,
                            "status": "failed",
                            "error": err,
                            "duration_seconds": round(time.perf_counter() - p_t0, 3),
                            "raw_region_count": 0,
                        }
                    )
                    extra_warnings.append(err["message"])
                    continue

                try:
                    payload = json.loads(out_json.read_text(encoding="utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("Page output JSON root must be an object.")
                except Exception as exc:
                    err = {
                        "code": "INVALID_JSON",
                        "message": f"Page {idx}: {type(exc).__name__}: {exc}",
                    }
                    cls_page["deskew"] = None
                    page_results.append(
                        {
                            "page_number": idx,
                            "status": "failed",
                            "error": err,
                            "duration_seconds": round(time.perf_counter() - p_t0, 3),
                            "raw_region_count": 0,
                        }
                    )
                    extra_warnings.append(err["message"])
                    continue

                deskew_meta = payload.get("deskew")
                cls_page["deskew"] = deskew_meta
                if not payload.get("ok"):
                    err = {
                        "code": payload.get("error_code") or "OCR_INFERENCE_FAILED",
                        "message": payload.get("error") or f"Page {idx}: OCR worker reported failure.",
                    }
                    page_results.append(
                        {
                            "page_number": idx,
                            "status": "failed",
                            "error": err,
                            "duration_seconds": round(time.perf_counter() - p_t0, 3),
                            "deskew_seconds": payload.get("deskew_seconds"),
                            "init_seconds": payload.get("init_seconds"),
                            "rss_mb": payload.get("rss_mb"),
                            "raw_region_count": 0,
                        }
                    )
                    extra_warnings.append(f"Page {idx} failed ({err['code']}): {err['message']}")
                    continue

                res_json = payload.get("result") or {"res": {}}
                res_inner = res_json.get("res") or {}
                polys = res_inner.get("rec_polys") or res_inner.get("dt_polys")
                if isinstance(polys, list) and polys:
                    page_polys_by_num[idx] = [
                        [[float(pt[0]), float(pt[1])] for pt in poly] for poly in polys
                    ]
                if isinstance(deskew_meta, dict) and deskew_meta.get("applied"):
                    page_inv_matrices[idx] = deskew_meta.get("inverse_matrix_2x3")

                valid_pages.append(
                    {
                        "page_number": idx,
                        "image": f"{path.name}#page={idx}",
                        "result": res_json,
                    }
                )
                page_results.append(
                    {
                        "page_number": idx,
                        "status": "ok",
                        "error": None,
                        "duration_seconds": round(time.perf_counter() - p_t0, 3),
                        "deskew_seconds": payload.get("deskew_seconds"),
                        "init_seconds": payload.get("init_seconds"),
                        "ocr_seconds": payload.get("ocr_seconds"),
                        "rss_mb": payload.get("rss_mb"),
                        "raw_region_count": payload.get("raw_region_count", 0),
                    }
                )
    finally:
        doc.close()

    failed_pages = [p for p in page_results if p["status"] in ("failed", "timeout")]
    if not valid_pages:
        first_err = failed_pages[0]["error"] if failed_pages else {
            "code": "NO_PROCESSABLE_PAGES",
            "message": "No scanned pages could be processed.",
        }
        resp = _base_response(
            document_id=doc_id,
            filename=path.name,
            page_count=page_count,
            extraction_engine="paddleocr",
            extraction_status="FAILED",
            classification=cls_info,
            warnings=extra_warnings,
            page_results=page_results,
            error=first_err,
        )
        resp["document"]["duration_seconds"] = round(time.perf_counter() - t0, 3)
        return resp

    parsed = parse_boq_document(valid_pages, source_file=path.name)
    # Detect per-page summary labels independently so duplicate summaries on later pages are caught
    per_page_sum_pages: list[int] = []
    for vp in valid_pages:
        texts = ((vp.get("result") or {}).get("res") or {}).get("rec_texts") or []
        joined = " ".join(str(t) for t in texts).lower()
        if any(tok in joined for tok in ("subtotal", "grand total")):
            per_page_sum_pages.append(int(vp["page_number"]))
    doc_error: dict[str, Any] | None = None
    status_override: str | None = None
    if failed_pages:
        status_override = "PARTIAL_SUCCESS"
        doc_error = {
            "code": "PARTIAL_PAGE_FAILURE",
            "message": f"{len(failed_pages)} of {len(failed_pages) + len(valid_pages)} page(s) failed.",
            "failed_pages": [p["page_number"] for p in failed_pages],
        }

    mapped = map_to_common_schema(
        parsed,
        document_id=doc_id,
        filename=path.name,
        page_count=page_count,
        engine="paddleocr",
        classification=cls_info,
        page_results=page_results,
        page_polys_by_num=page_polys_by_num,
        page_inv_matrices=page_inv_matrices,
        extra_warnings=extra_warnings,
        extraction_status_override=status_override,
        error=doc_error,
    )
    if per_page_sum_pages:
        rec = mapped["validation"]["reconciliation"]
        rec["summary_pages_detected"] = sorted(set(rec["summary_pages_detected"]) | set(per_page_sum_pages))
        if len(rec["summary_pages_detected"]) > 1:
            rec["duplicate_summary_detected"] = True
            rec["summary_scope_status"] = "duplicate_summaries_detected"
            msg = f"Summary entries detected on multiple pages: {rec['summary_pages_detected']}."
            if msg not in rec["warnings"]:
                rec["warnings"].append(msg)
    mapped["document"]["duration_seconds"] = round(time.perf_counter() - t0, 3)
    return mapped


def route_and_extract_pdf(
    pdf_path: str | Path,
    *,
    document_id: str | None = None,
    docling_python: Path = DEFAULT_DOCLING_PYTHON,
    paddle_python: Path = DEFAULT_PADDLE_PYTHON,
    timeout_seconds: int = 180,
    page_timeout_seconds: int | None = None,
    enable_deskew: bool = DEFAULT_ENABLE_DESKEW,
    deskew_threshold_deg: float = DEFAULT_DESKEW_THRESHOLD_DEG,
    deskew_max_correction_deg: float = DEFAULT_DESKEW_MAX_CORRECTION_DEG,
    deskew_max_weighted_mad_deg: float = DEFAULT_DESKEW_MAX_WEIGHTED_MAD_DEG,
    deskew_min_line_count: int = DEFAULT_DESKEW_MIN_LINE_COUNT,
    deskew_expand_canvas: bool = DEFAULT_DESKEW_EXPAND_CANVAS,
    render_dpi: int = DEFAULT_RENDER_DPI,
) -> dict[str, Any]:
    """Classify a PDF, invoke the matching isolated Python engine, and validate output JSON."""
    path = Path(pdf_path)
    doc_id = document_id or str(uuid4())
    t0 = time.perf_counter()

    if not path.is_file():
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            extraction_status="FAILED",
            error={"code": "FILE_NOT_FOUND", "message": f"PDF does not exist: {path.name}"},
        )

    if path.stat().st_size == 0:
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            extraction_status="EMPTY_DOCUMENT",
            error={"code": "EMPTY_FILE", "message": "Uploaded PDF is 0 bytes."},
        )

    try:
        cls_info = classify_pdf(path)
    except Exception as exc:
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            extraction_status="FAILED",
            error={"code": "CORRUPT_PDF", "message": f"{type(exc).__name__}: {exc}"},
        )

    route = cls_info["route"]
    page_count = cls_info["page_count"]
    if route in ("EMPTY_DOCUMENT", "UNSUPPORTED_MIXED_DOCUMENT"):
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            page_count=page_count,
            extraction_engine="none",
            extraction_status=route,
            classification=cls_info,
        )

    exe = docling_python if route == "docling" else paddle_python
    if not Path(exe).is_file():
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            page_count=page_count,
            extraction_engine=route,
            extraction_status="FAILED",
            classification=cls_info,
            error={"code": "MISSING_PYTHON_ENV", "message": f"Executable not found: {exe}"},
        )

    if route == "paddleocr":
        deskew_cfg = {
            "enable_deskew": enable_deskew,
            "threshold_deg": deskew_threshold_deg,
            "max_correction_deg": deskew_max_correction_deg,
            "max_weighted_mad_deg": deskew_max_weighted_mad_deg,
            "min_line_count": deskew_min_line_count,
            "expand_canvas": deskew_expand_canvas,
        }
        return _run_paddleocr_pages(
            path=path,
            doc_id=doc_id,
            page_count=page_count,
            cls_info=cls_info,
            paddle_python=Path(exe),
            page_timeout_seconds=page_timeout_seconds or timeout_seconds,
            render_dpi=render_dpi,
            deskew_cfg=deskew_cfg,
            t0=t0,
        )

    # Digital PDF path -> Docling (unchanged; never deskewed)
    with tempfile.TemporaryDirectory() as tmp_dir:
        out_json = Path(tmp_dir) / "result.json"
        cmd = [str(exe), "-c", _DOCLING_WORKER_CODE, str(REPO_ROOT), str(path.resolve()), str(out_json)]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return _base_response(
                document_id=doc_id,
                filename=path.name,
                page_count=page_count,
                extraction_engine=route,
                extraction_status="FAILED",
                classification=cls_info,
                error={"code": "SUBPROCESS_TIMEOUT", "message": f"Timed out after {timeout_seconds}s ({exc})."},
            )

        if proc.returncode != 0:
            return _base_response(
                document_id=doc_id,
                filename=path.name,
                page_count=page_count,
                extraction_engine=route,
                extraction_status="FAILED",
                classification=cls_info,
                error={
                    "code": "SUBPROCESS_FAILED",
                    "returncode": proc.returncode,
                    "message": (proc.stderr or proc.stdout or "")[-2000:],
                },
            )

        if not out_json.is_file():
            return _base_response(
                document_id=doc_id,
                filename=path.name,
                page_count=page_count,
                extraction_engine=route,
                extraction_status="FAILED",
                classification=cls_info,
                error={"code": "MISSING_OUTPUT_JSON", "message": "Subprocess exited 0 without writing output JSON."},
            )

        try:
            raw = json.loads(out_json.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("Output JSON root must be an object.")
        except Exception as exc:
            return _base_response(
                document_id=doc_id,
                filename=path.name,
                page_count=page_count,
                extraction_engine=route,
                extraction_status="FAILED",
                classification=cls_info,
                error={"code": "INVALID_JSON", "message": f"{type(exc).__name__}: {exc}"},
            )

    mapped = map_to_common_schema(
        raw,
        document_id=doc_id,
        filename=path.name,
        page_count=page_count,
        engine=route,
        classification=cls_info,
    )
    mapped["document"]["duration_seconds"] = round(time.perf_counter() - t0, 3)
    return mapped
