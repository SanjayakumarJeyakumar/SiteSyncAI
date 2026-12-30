"""Production document extraction orchestrator (runs strictly inside `.venv`).

Never imports Docling, PaddleOCR, PaddlePaddle, OpenCV, or ``tests.*``.
Dispatches digital PDFs to ``docling_runner.py`` (``.venv-docling``) and scanned
PDFs to per-page ``paddleocr_runner.py`` (``.venv-paddleocr``) via ``subprocess.Popen``
with explicit interpreters, timeouts, optional cancellation, and process-tree cleanup.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
from uuid import uuid4

from backend.services.document_processing.boq_ocr_parser import parse_boq_document
from backend.services.document_processing.contracts import (
    EXPECTED_BOQ_FIELDS,
    DocumentExtractionError,
    ExtractionConfig,
    resolve_docling_python,
    resolve_paddle_python,
)
from backend.services.document_processing.docling_boq_normalizer import normalize_docling_boq
from backend.services.document_processing.page_content import (
    extract_docling_page_contents,
    extract_paddleocr_page_content,
    make_page_content_record,
    remap_docling_page_numbers,
)
from backend.services.document_processing.pdf_inspector import (
    classify_pdf,
    reconcile_multipage_financials,
    render_pdf_page_to_png,
    validate_pdf_header_and_size,
)
from backend.services.document_processing.subprocess_runner import run_json_subprocess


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


def _derive_outcome_code(
    *,
    extraction_status: str,
    engine: str,
    item_count: int,
    total_raw_regions: int | None,
    error_code: str | None,
    has_readable_content: bool | None = None,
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
        if has_readable_content is True:
            return "BOQ_NOT_DETECTED"
        if has_readable_content is False:
            return "NO_EXTRACTABLE_TEXT"
        return "BOQ_NOT_DETECTED" if (total_raw_regions or 0) > 0 else "NO_EXTRACTABLE_TEXT"
    if engine == "hybrid":
        if has_readable_content is False and (total_raw_regions or 0) == 0:
            return "NO_EXTRACTABLE_TEXT"
        return "BOQ_NOT_DETECTED"
    return "NO_EXTRACTABLE_TEXT"


def _count_docling_table_cells(table: dict[str, Any]) -> tuple[int, int]:
    """Return ``(nonempty_cell_count, char_count)`` from a Docling table dict."""
    data = table.get("data") or {}
    cells = data.get("table_cells")
    if isinstance(cells, list) and cells:
        iterable = cells
    else:
        grid = data.get("grid") or []
        iterable = [cell for row in grid if isinstance(row, list) for cell in row]
    cell_count = 0
    char_count = 0
    for cell in iterable:
        if not isinstance(cell, dict):
            continue
        txt = str(cell.get("text") or "").strip()
        if txt:
            cell_count += 1
            char_count += len(txt)
    return cell_count, char_count


def _extract_prov_page_numbers(element: dict[str, Any], page_count: int) -> set[int]:
    pages: set[int] = set()
    for p in element.get("prov") or []:
        if isinstance(p, dict) and isinstance(p.get("page_no"), int):
            pnum = p["page_no"]
            if 1 <= pnum <= page_count:
                pages.add(pnum)
    return pages


def _summarize_docling_pages(
    doc_dict: dict[str, Any],
    page_count: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Build genuine page-level Docling content metrics without fabricating OCR regions."""
    per_page: dict[int, dict[str, int]] = {
        p: {
            "text_element_count": 0,
            "text_char_count": 0,
            "table_count": 0,
            "table_cell_count": 0,
            "table_char_count": 0,
        }
        for p in range(1, max(page_count, 0) + 1)
    }
    unassigned_readable = False

    for el in doc_dict.get("texts") or []:
        if not isinstance(el, dict):
            continue
        txt = str(el.get("text") or "").strip()
        if not txt:
            continue
        pnums = _extract_prov_page_numbers(el, page_count)
        if not pnums:
            unassigned_readable = True
            continue
        for pnum in pnums:
            per_page[pnum]["text_element_count"] += 1
            per_page[pnum]["text_char_count"] += len(txt)

    for tbl in doc_dict.get("tables") or []:
        if not isinstance(tbl, dict):
            continue
        cell_count, char_count = _count_docling_table_cells(tbl)
        pnums = _extract_prov_page_numbers(tbl, page_count)
        if not pnums:
            if cell_count > 0:
                unassigned_readable = True
            continue
        for pnum in pnums:
            per_page[pnum]["table_count"] += 1
            per_page[pnum]["table_cell_count"] += cell_count
            per_page[pnum]["table_char_count"] += char_count

    page_results: list[dict[str, Any]] = []
    any_readable = unassigned_readable
    for pnum in range(1, max(page_count, 0) + 1):
        m = per_page[pnum]
        has_content = m["text_char_count"] > 0 or m["table_cell_count"] > 0
        if has_content:
            any_readable = True
        page_results.append(
            {
                "page_number": pnum,
                "status": "ok",
                "error": None,
                "text_element_count": m["text_element_count"],
                "text_char_count": m["text_char_count"],
                "table_count": m["table_count"],
                "table_cell_count": m["table_cell_count"],
                "has_readable_content": has_content,
            }
        )
    return page_results, any_readable


def _base_response(
    *,
    document_id: str,
    filename: str,
    document_type: str = "BOQ",
    page_count: int = 0,
    extraction_engine: str = "none",
    extraction_status: str = "FAILED",
    outcome_code: str | None = None,
    classification: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    page_results: list[dict[str, Any]] | None = None,
    pages: list[dict[str, Any]] | None = None,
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
            "document_type": document_type,
            "extraction_engine": extraction_engine,
            "extraction_status": extraction_status,
            "outcome_code": resolved_outcome,
        },
        "classification": classification or {"route": "none", "pages": []},
        "pages": pages or [],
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


def map_to_common_schema(
    raw: dict[str, Any],
    *,
    document_id: str,
    filename: str,
    page_count: int,
    engine: str,
    classification: dict[str, Any],
    document_type: str = "BOQ",
    page_results: list[dict[str, Any]] | None = None,
    pages: list[dict[str, Any]] | None = None,
    page_polys_by_num: dict[int, list[list[list[float]]]] | None = None,
    page_inv_matrices: dict[int, list[list[float]] | None] | None = None,
    extra_warnings: list[str] | None = None,
    extraction_status_override: str | None = None,
    error: dict[str, Any] | None = None,
    has_readable_content: bool | None = None,
) -> dict[str, Any]:
    """Map normalized Docling or PaddleOCR BOQ output into the common JSON contract."""
    items_out: list[dict[str, Any]] = []
    qr_checks: list[dict[str, Any]] = []
    warnings = list(raw.get("warnings") or [])
    if extra_warnings:
        warnings.extend(extra_warnings)

    for it in raw.get("items") or []:
        raw_prov = it.get("provenance") or {}
        prov_out: dict[str, dict[str, Any] | None] = {}
        for f in EXPECTED_BOQ_FIELDS:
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
                    inv_m = (
                        page_inv_matrices.get(pnum)
                        if (page_inv_matrices and isinstance(pnum, int))
                        else None
                    )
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
    status = extraction_status_override or ("SUCCESS" if items_out else "EMPTY_EXTRACTION")
    if not items_out and status in ("EMPTY_EXTRACTION", "PARTIAL_SUCCESS"):
        warnings.append("No BOQ items were extracted.")

    reconciliation = reconcile_multipage_financials(raw.get("items") or [], raw_sum)
    total_raw_regions: int | None = None
    resolved_has_readable: bool | None = has_readable_content
    if page_results:
        ok_pgs = [p for p in page_results if p.get("status") == "ok"]
        if ok_pgs:
            if any(isinstance(p.get("raw_region_count"), int) for p in ok_pgs):
                total_raw_regions = sum(
                    p["raw_region_count"]
                    for p in ok_pgs
                    if isinstance(p.get("raw_region_count"), int)
                )
            if resolved_has_readable is None and any("has_readable_content" in p for p in ok_pgs):
                resolved_has_readable = any(bool(p.get("has_readable_content")) for p in ok_pgs)

    outcome_code = _derive_outcome_code(
        extraction_status=status,
        engine=engine,
        item_count=len(items_out),
        total_raw_regions=total_raw_regions,
        error_code=(error or {}).get("code"),
        has_readable_content=resolved_has_readable,
    )

    return {
        "document": {
            "document_id": document_id,
            "filename": filename,
            "page_count": page_count,
            "document_type": document_type,
            "extraction_engine": engine,
            "extraction_status": status,
            "outcome_code": outcome_code,
        },
        "classification": classification,
        "pages": pages or [],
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


def _extract_digital(
    *,
    path: Path,
    doc_id: str,
    page_count: int,
    cls_info: dict[str, Any],
    docling_exe: Path,
    config: ExtractionConfig,
    cancel_event: threading.Event | None,
    t0: float,
) -> dict[str, Any]:
    if not config.docling_runner.is_file():
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=config.document_type,
            page_count=page_count,
            extraction_engine="docling",
            extraction_status="FAILED",
            classification=cls_info,
            error={"code": "MISSING_RUNNER_SCRIPT", "message": f"Runner not found: {config.docling_runner}"},
        )

    with tempfile.TemporaryDirectory() as tmp_dir:
        out_json = Path(tmp_dir) / "docling_export.json"
        cmd = [
            str(docling_exe),
            str(config.docling_runner),
            "--input-pdf",
            str(path.resolve()),
            "--output-json",
            str(out_json),
        ]
        outcome = run_json_subprocess(
            cmd,
            output_json_path=out_json,
            timeout_seconds=config.digital_timeout_seconds,
            cancel_event=cancel_event,
        )

    if not outcome.ok or outcome.payload is None:
        resp = _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=config.document_type,
            page_count=page_count,
            extraction_engine="docling",
            extraction_status="FAILED",
            classification=cls_info,
            error={
                "code": outcome.error_code or "SUBPROCESS_FAILED",
                "message": outcome.error_message or "Docling runner failed.",
                **({"returncode": outcome.returncode} if outcome.returncode is not None else {}),
            },
        )
        resp["document"]["duration_seconds"] = round(time.perf_counter() - t0, 3)
        return resp

    docling_payload = outcome.payload
    if not docling_payload.get("ok", True):
        resp = _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=config.document_type,
            page_count=page_count,
            extraction_engine="docling",
            extraction_status="FAILED",
            classification=cls_info,
            error={
                "code": docling_payload.get("error_code") or "DOCLING_EXTRACTION_FAILED",
                "message": docling_payload.get("error") or "Docling reported extraction failure.",
            },
        )
        resp["document"]["duration_seconds"] = round(time.perf_counter() - t0, 3)
        return resp

    doc_dict = docling_payload.get("document") if "document" in docling_payload else docling_payload
    page_results, has_readable_content = _summarize_docling_pages(doc_dict, page_count)
    page_contents_map = extract_docling_page_contents(doc_dict, cls_info["pages"])
    page_contents = [page_contents_map[p] for p in sorted(page_contents_map)]
    for p_res in page_results:
        pnum = int(p_res["page_number"])
        if cls_info["pages"][pnum - 1].get("classification") == "empty":
            p_res["status"] = "skipped_empty"
            if pnum in page_contents_map:
                page_contents_map[pnum]["status"] = "skipped_empty"
                page_contents_map[pnum]["extraction_method"] = "none"
                page_contents_map[pnum]["engine"] = "none"
    normalized = normalize_docling_boq(doc_dict)
    mapped = map_to_common_schema(
        normalized,
        document_id=doc_id,
        filename=path.name,
        page_count=page_count,
        engine="docling",
        classification=cls_info,
        document_type=config.document_type,
        page_results=page_results,
        pages=page_contents,
        has_readable_content=has_readable_content,
    )
    mapped["document"]["duration_seconds"] = round(time.perf_counter() - t0, 3)
    return mapped


def _extract_scanned_pages(
    *,
    path: Path,
    doc_id: str,
    page_count: int,
    cls_info: dict[str, Any],
    paddle_exe: Path,
    config: ExtractionConfig,
    cancel_event: threading.Event | None,
    t0: float,
) -> dict[str, Any]:
    import pymupdf

    if not config.paddle_runner.is_file():
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=config.document_type,
            page_count=page_count,
            extraction_engine="paddleocr",
            extraction_status="FAILED",
            classification=cls_info,
            error={"code": "MISSING_RUNNER_SCRIPT", "message": f"Runner not found: {config.paddle_runner}"},
        )

    page_results: list[dict[str, Any]] = []
    page_contents_by_num: dict[int, dict[str, Any]] = {}
    valid_pages: list[dict[str, Any]] = []
    page_polys_by_num: dict[int, list[list[list[float]]]] = {}
    page_inv_matrices: dict[int, list[list[float]] | None] = {}
    extra_warnings: list[str] = []
    cfg_json = json.dumps(config.deskew.to_dict())

    try:
        doc = pymupdf.open(str(path))
    except Exception as exc:
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=config.document_type,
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
                if cancel_event is not None and cancel_event.is_set():
                    extra_warnings.append(f"Cancelled before page {idx}.")
                    break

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
                    page_contents_by_num[idx] = make_page_content_record(
                        cls_page,
                        extraction_method="none",
                        engine="none",
                        status="skipped_empty",
                        render_dpi=config.render_dpi,
                    )
                    continue

                img_path = tmp_path / f"page_{idx}.png"
                out_json = tmp_path / f"page_{idx}.json"
                try:
                    render_pdf_page_to_png(doc, idx, img_path, dpi=config.render_dpi)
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
                    page_contents_by_num[idx] = make_page_content_record(
                        cls_page,
                        extraction_method="ocr",
                        engine="paddleocr",
                        status="failed",
                        render_dpi=config.render_dpi,
                        error=err,
                    )
                    extra_warnings.append(f"Page {idx} failed to render: {err['message']}")
                    continue

                cmd = [
                    str(paddle_exe),
                    str(config.paddle_runner),
                    "--input-image",
                    str(img_path),
                    "--output-json",
                    str(out_json),
                    "--config-json",
                    cfg_json,
                ]
                try:
                    outcome = run_json_subprocess(
                        cmd,
                        output_json_path=out_json,
                        timeout_seconds=config.page_timeout_seconds,
                        cancel_event=cancel_event,
                    )
                finally:
                    # Drop rendered page PNG immediately once subprocess completes/terminates.
                    img_path.unlink(missing_ok=True)

                if not outcome.ok or outcome.payload is None:
                    status_lbl = "timeout" if outcome.timed_out else ("cancelled" if outcome.cancelled else "failed")
                    err = {
                        "code": outcome.error_code or "SUBPROCESS_FAILED",
                        "message": outcome.error_message or f"Page {idx} OCR runner failed.",
                        **({"returncode": outcome.returncode} if outcome.returncode is not None else {}),
                    }
                    cls_page["deskew"] = None
                    page_results.append(
                        {
                            "page_number": idx,
                            "status": status_lbl,
                            "error": err,
                            "duration_seconds": round(time.perf_counter() - p_t0, 3),
                            "raw_region_count": 0,
                        }
                    )
                    page_contents_by_num[idx] = make_page_content_record(
                        cls_page,
                        extraction_method="ocr",
                        engine="paddleocr",
                        status=status_lbl,
                        render_dpi=config.render_dpi,
                        error=err,
                    )
                    extra_warnings.append(f"Page {idx} {status_lbl} ({err['code']}).")
                    continue

                payload = outcome.payload
                deskew_meta = payload.get("deskew")
                cls_page["deskew"] = deskew_meta
                if not payload.get("ok"):
                    err = {
                        "code": payload.get("error_code") or "OCR_INFERENCE_FAILED",
                        "message": payload.get("error") or f"Page {idx}: OCR runner reported failure.",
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
                    page_contents_by_num[idx] = make_page_content_record(
                        cls_page,
                        extraction_method="ocr",
                        engine="paddleocr",
                        status="failed",
                        deskew=deskew_meta,
                        render_dpi=config.render_dpi,
                        error=err,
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
                    {"page_number": idx, "image": f"{path.name}#page={idx}", "result": res_json}
                )
                page_contents_by_num[idx] = extract_paddleocr_page_content(
                    cls_page,
                    res_json,
                    deskew_meta=deskew_meta,
                    render_dpi=config.render_dpi,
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

    ordered_pages = [page_contents_by_num[p] for p in sorted(page_contents_by_num)]
    failed_pages = [p for p in page_results if p["status"] in ("failed", "timeout", "cancelled")]
    if not valid_pages:
        first_err = failed_pages[0]["error"] if failed_pages else {
            "code": "NO_PROCESSABLE_PAGES",
            "message": "No scanned pages could be processed.",
        }
        resp = _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=config.document_type,
            page_count=page_count,
            extraction_engine="paddleocr",
            extraction_status="FAILED",
            classification=cls_info,
            warnings=extra_warnings,
            page_results=page_results,
            pages=ordered_pages,
            error=first_err,
        )
        resp["document"]["duration_seconds"] = round(time.perf_counter() - t0, 3)
        return resp

    parsed = parse_boq_document(valid_pages, source_file=path.name)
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
        document_type=config.document_type,
        page_results=page_results,
        pages=ordered_pages,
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


def _extract_hybrid(
    *,
    path: Path,
    doc_id: str,
    page_count: int,
    cls_info: dict[str, Any],
    docling_exe: Path | None,
    paddle_exe: Path | None,
    config: ExtractionConfig,
    cancel_event: threading.Event | None,
    t0: float,
) -> dict[str, Any]:
    """Process mixed digital/scanned/empty PDFs per page while preserving original page numbers."""
    import pymupdf

    cls_pages = cls_info["pages"]
    digital_nums = [int(p["page_number"]) for p in cls_pages if p.get("classification") == "digital"]
    scanned_nums = [int(p["page_number"]) for p in cls_pages if p.get("classification") in ("scanned", "mixed")]
    empty_nums = [int(p["page_number"]) for p in cls_pages if p.get("classification") == "empty"]

    page_results_by_num: dict[int, dict[str, Any]] = {}
    page_contents_by_num: dict[int, dict[str, Any]] = {}
    extra_warnings: list[str] = []
    merged_items: list[dict[str, Any]] = []
    merged_qr_checks: list[dict[str, Any]] = []
    merged_summary: dict[str, Any] = {
        "items_sum": None,
        "subtotal": None,
        "gst_rate_pct": None,
        "gst_amount": None,
        "grand_total": None,
    }
    merged_sum_prov: dict[str, Any] = {}
    subtotal_check = None
    gst_check = None
    grand_total_check = None

    for pnum in empty_nums:
        cls_pg = cls_pages[pnum - 1]
        cls_pg["deskew"] = None
        page_results_by_num[pnum] = {
            "page_number": pnum,
            "status": "skipped_empty",
            "error": None,
            "duration_seconds": 0.0,
            "raw_region_count": 0,
        }
        page_contents_by_num[pnum] = make_page_content_record(
            cls_pg,
            extraction_method="none",
            engine="none",
            status="skipped_empty",
        )

    # --- 1) Digital subset -> existing docling_runner.py ---
    if digital_nums:
        if docling_exe is None or not docling_exe.is_file():
            err = {"code": "MISSING_PYTHON_ENV", "message": "Docling executable not found for digital pages."}
            for pnum in digital_nums:
                cls_pg = cls_pages[pnum - 1]
                page_results_by_num[pnum] = {"page_number": pnum, "status": "failed", "error": err, "duration_seconds": 0.0}
                page_contents_by_num[pnum] = make_page_content_record(
                    cls_pg, extraction_method="digital_text", engine="docling", status="failed", error=err
                )
            extra_warnings.append(f"Digital pages {digital_nums} failed ({err['code']}).")
        elif not config.docling_runner.is_file():
            err = {"code": "MISSING_RUNNER_SCRIPT", "message": f"Runner not found: {config.docling_runner}"}
            for pnum in digital_nums:
                cls_pg = cls_pages[pnum - 1]
                page_results_by_num[pnum] = {"page_number": pnum, "status": "failed", "error": err, "duration_seconds": 0.0}
                page_contents_by_num[pnum] = make_page_content_record(
                    cls_pg, extraction_method="digital_text", engine="docling", status="failed", error=err
                )
            extra_warnings.append(f"Digital pages {digital_nums} failed ({err['code']}).")
        else:
            d_t0 = time.perf_counter()
            page_map = {subset_idx: orig_pnum for subset_idx, orig_pnum in enumerate(digital_nums, start=1)}
            with tempfile.TemporaryDirectory() as tmp_dir:
                subset_pdf = Path(tmp_dir) / "digital_subset.pdf"
                out_json = Path(tmp_dir) / "docling_subset.json"
                src_doc = pymupdf.open(str(path))
                sub_doc = pymupdf.open()
                try:
                    for orig_pnum in digital_nums:
                        sub_doc.insert_pdf(src_doc, from_page=orig_pnum - 1, to_page=orig_pnum - 1)
                    sub_doc.save(str(subset_pdf))
                finally:
                    sub_doc.close()
                    src_doc.close()

                outcome = run_json_subprocess(
                    [
                        str(docling_exe),
                        str(config.docling_runner),
                        "--input-pdf",
                        str(subset_pdf),
                        "--output-json",
                        str(out_json),
                    ],
                    output_json_path=out_json,
                    timeout_seconds=config.digital_timeout_seconds,
                    cancel_event=cancel_event,
                )

            d_dur = round(time.perf_counter() - d_t0, 3)
            if not outcome.ok or outcome.payload is None or not outcome.payload.get("ok", True):
                err_code = (
                    outcome.error_code
                    if (not outcome.ok or outcome.payload is None)
                    else outcome.payload.get("error_code") or "DOCLING_EXTRACTION_FAILED"
                )
                err_msg = (
                    outcome.error_message
                    if (not outcome.ok or outcome.payload is None)
                    else outcome.payload.get("error") or "Docling subset extraction failed."
                )
                status_lbl = "timeout" if outcome.timed_out else ("cancelled" if outcome.cancelled else "failed")
                err = {"code": err_code or "DOCLING_EXTRACTION_FAILED", "message": err_msg}
                for pnum in digital_nums:
                    cls_pg = cls_pages[pnum - 1]
                    page_results_by_num[pnum] = {
                        "page_number": pnum,
                        "status": status_lbl,
                        "error": err,
                        "duration_seconds": d_dur,
                    }
                    page_contents_by_num[pnum] = make_page_content_record(
                        cls_pg, extraction_method="digital_text", engine="docling", status=status_lbl, error=err
                    )
                extra_warnings.append(f"Digital pages {digital_nums} {status_lbl} ({err['code']}).")
            else:
                raw_doc_dict = (
                    outcome.payload.get("document")
                    if "document" in outcome.payload
                    else outcome.payload
                )
                remapped_doc = remap_docling_page_numbers(raw_doc_dict, page_map)
                dig_contents = extract_docling_page_contents(
                    remapped_doc,
                    cls_pages,
                    target_page_numbers=set(digital_nums),
                )
                for pnum, rec in dig_contents.items():
                    page_contents_by_num[pnum] = rec
                    txt_chars = sum(len(b.get("text") or "") for b in rec.get("text_blocks") or [])
                    tbl_cells = sum(int(t.get("cell_count") or 0) for t in rec.get("tables") or [])
                    page_results_by_num[pnum] = {
                        "page_number": pnum,
                        "status": "ok",
                        "error": None,
                        "duration_seconds": d_dur,
                        "text_element_count": len(rec.get("text_blocks") or []),
                        "text_char_count": txt_chars,
                        "table_count": len(rec.get("tables") or []),
                        "table_cell_count": tbl_cells,
                        "has_readable_content": bool(txt_chars > 0 or tbl_cells > 0),
                    }
                dig_norm = normalize_docling_boq(remapped_doc)
                dig_mapped = map_to_common_schema(
                    dig_norm,
                    document_id=doc_id,
                    filename=path.name,
                    page_count=page_count,
                    engine="docling",
                    classification=cls_info,
                    document_type=config.document_type,
                )
                merged_items.extend(dig_mapped["items"])
                merged_qr_checks.extend(dig_mapped["validation"]["quantity_rate_check"])
                extra_warnings.extend(dig_mapped["validation"]["warnings"])
                if dig_mapped["items"]:
                    merged_summary = dig_mapped["summary"]
                    merged_sum_prov = dig_mapped["validation"]["summary_provenance"]
                    subtotal_check = dig_mapped["validation"]["subtotal_check"]
                    gst_check = dig_mapped["validation"]["gst_check"]
                    grand_total_check = dig_mapped["validation"]["grand_total_check"]

    # --- 2) Scanned / mixed pages -> existing paddleocr_runner.py per page ---
    if scanned_nums:
        if paddle_exe is None or not paddle_exe.is_file():
            err = {"code": "MISSING_PYTHON_ENV", "message": "PaddleOCR executable not found for scanned pages."}
            for pnum in scanned_nums:
                cls_pg = cls_pages[pnum - 1]
                page_results_by_num[pnum] = {"page_number": pnum, "status": "failed", "error": err, "duration_seconds": 0.0, "raw_region_count": 0}
                page_contents_by_num[pnum] = make_page_content_record(
                    cls_pg, extraction_method="ocr", engine="paddleocr", status="failed", render_dpi=config.render_dpi, error=err
                )
            extra_warnings.append(f"Scanned pages {scanned_nums} failed ({err['code']}).")
        elif not config.paddle_runner.is_file():
            err = {"code": "MISSING_RUNNER_SCRIPT", "message": f"Runner not found: {config.paddle_runner}"}
            for pnum in scanned_nums:
                cls_pg = cls_pages[pnum - 1]
                page_results_by_num[pnum] = {"page_number": pnum, "status": "failed", "error": err, "duration_seconds": 0.0, "raw_region_count": 0}
                page_contents_by_num[pnum] = make_page_content_record(
                    cls_pg, extraction_method="ocr", engine="paddleocr", status="failed", render_dpi=config.render_dpi, error=err
                )
            extra_warnings.append(f"Scanned pages {scanned_nums} failed ({err['code']}).")
        else:
            valid_scanned: list[dict[str, Any]] = []
            page_polys_by_num: dict[int, list[list[list[float]]]] = {}
            page_inv_matrices: dict[int, list[list[float]] | None] = {}
            cfg_json = json.dumps(config.deskew.to_dict())
            doc = pymupdf.open(str(path))
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    tmp_path = Path(tmp_dir)
                    for idx in scanned_nums:
                        if cancel_event is not None and cancel_event.is_set():
                            extra_warnings.append(f"Cancelled before page {idx}.")
                            break
                        cls_pg = cls_pages[idx - 1]
                        p_t0 = time.perf_counter()
                        img_path = tmp_path / f"page_{idx}.png"
                        out_json = tmp_path / f"page_{idx}.json"
                        try:
                            render_pdf_page_to_png(doc, idx, img_path, dpi=config.render_dpi)
                        except Exception as exc:
                            err = {"code": "RENDER_FAILED", "message": f"Page {idx}: {type(exc).__name__}: {exc}"}
                            cls_pg["deskew"] = None
                            page_results_by_num[idx] = {
                                "page_number": idx, "status": "failed", "error": err,
                                "duration_seconds": round(time.perf_counter() - p_t0, 3), "raw_region_count": 0,
                            }
                            page_contents_by_num[idx] = make_page_content_record(
                                cls_pg, extraction_method="ocr", engine="paddleocr", status="failed",
                                render_dpi=config.render_dpi, error=err,
                            )
                            extra_warnings.append(f"Page {idx} failed to render: {err['message']}")
                            continue

                        try:
                            outcome = run_json_subprocess(
                                [
                                    str(paddle_exe),
                                    str(config.paddle_runner),
                                    "--input-image",
                                    str(img_path),
                                    "--output-json",
                                    str(out_json),
                                    "--config-json",
                                    cfg_json,
                                ],
                                output_json_path=out_json,
                                timeout_seconds=config.page_timeout_seconds,
                                cancel_event=cancel_event,
                            )
                        finally:
                            img_path.unlink(missing_ok=True)

                        if not outcome.ok or outcome.payload is None:
                            status_lbl = "timeout" if outcome.timed_out else ("cancelled" if outcome.cancelled else "failed")
                            err = {
                                "code": outcome.error_code or "SUBPROCESS_FAILED",
                                "message": outcome.error_message or f"Page {idx} OCR runner failed.",
                            }
                            cls_pg["deskew"] = None
                            page_results_by_num[idx] = {
                                "page_number": idx, "status": status_lbl, "error": err,
                                "duration_seconds": round(time.perf_counter() - p_t0, 3), "raw_region_count": 0,
                            }
                            page_contents_by_num[idx] = make_page_content_record(
                                cls_pg, extraction_method="ocr", engine="paddleocr", status=status_lbl,
                                render_dpi=config.render_dpi, error=err,
                            )
                            extra_warnings.append(f"Page {idx} {status_lbl} ({err['code']}).")
                            continue

                        payload = outcome.payload
                        deskew_meta = payload.get("deskew")
                        cls_pg["deskew"] = deskew_meta
                        if not payload.get("ok"):
                            err = {
                                "code": payload.get("error_code") or "OCR_INFERENCE_FAILED",
                                "message": payload.get("error") or f"Page {idx}: OCR runner reported failure.",
                            }
                            page_results_by_num[idx] = {
                                "page_number": idx, "status": "failed", "error": err,
                                "duration_seconds": round(time.perf_counter() - p_t0, 3), "raw_region_count": 0,
                            }
                            page_contents_by_num[idx] = make_page_content_record(
                                cls_pg, extraction_method="ocr", engine="paddleocr", status="failed",
                                deskew=deskew_meta, render_dpi=config.render_dpi, error=err,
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
                        valid_scanned.append(
                            {"page_number": idx, "image": f"{path.name}#page={idx}", "result": res_json}
                        )
                        page_contents_by_num[idx] = extract_paddleocr_page_content(
                            cls_pg, res_json, deskew_meta=deskew_meta, render_dpi=config.render_dpi
                        )
                        page_results_by_num[idx] = {
                            "page_number": idx,
                            "status": "ok",
                            "error": None,
                            "duration_seconds": round(time.perf_counter() - p_t0, 3),
                            "deskew_seconds": payload.get("deskew_seconds"),
                            "init_seconds": payload.get("init_seconds"),
                            "ocr_seconds": payload.get("ocr_seconds"),
                            "rss_mb": payload.get("rss_mb"),
                            "raw_region_count": payload.get("raw_region_count", 0),
                            "has_readable_content": bool(page_contents_by_num[idx].get("raw_text")),
                        }
            finally:
                doc.close()

            if valid_scanned:
                ocr_parsed = parse_boq_document(valid_scanned, source_file=path.name)
                ocr_mapped = map_to_common_schema(
                    ocr_parsed,
                    document_id=doc_id,
                    filename=path.name,
                    page_count=page_count,
                    engine="paddleocr",
                    classification=cls_info,
                    document_type=config.document_type,
                    page_polys_by_num=page_polys_by_num,
                    page_inv_matrices=page_inv_matrices,
                )
                merged_items.extend(ocr_mapped["items"])
                merged_qr_checks.extend(ocr_mapped["validation"]["quantity_rate_check"])
                extra_warnings.extend(ocr_mapped["validation"]["warnings"])
                if not merged_summary.get("items_sum") and ocr_mapped["items"]:
                    merged_summary = ocr_mapped["summary"]
                    merged_sum_prov = ocr_mapped["validation"]["summary_provenance"]
                    subtotal_check = ocr_mapped["validation"]["subtotal_check"]
                    gst_check = ocr_mapped["validation"]["gst_check"]
                    grand_total_check = ocr_mapped["validation"]["grand_total_check"]

    ordered_results = [page_results_by_num[p] for p in sorted(page_results_by_num)]
    ordered_pages = [page_contents_by_num[p] for p in sorted(page_contents_by_num)]
    ok_pages = [p for p in ordered_results if p["status"] == "ok"]
    failed_pages = [p for p in ordered_results if p["status"] in ("failed", "timeout", "cancelled")]
    any_readable = any(bool(pg.get("raw_text")) for pg in ordered_pages if pg.get("status") == "ok")

    if not ok_pages:
        first_err = failed_pages[0]["error"] if failed_pages else {
            "code": "NO_PROCESSABLE_PAGES",
            "message": "No pages could be processed.",
        }
        status = "FAILED"
        doc_error: dict[str, Any] | None = first_err
    elif failed_pages:
        status = "PARTIAL_SUCCESS"
        doc_error = {
            "code": "PARTIAL_PAGE_FAILURE",
            "message": f"{len(failed_pages)} of {len(failed_pages) + len(ok_pages)} page(s) failed.",
            "failed_pages": [p["page_number"] for p in failed_pages],
        }
    elif merged_items:
        status = "SUCCESS"
        doc_error = None
    else:
        status = "EMPTY_EXTRACTION"
        doc_error = None
        extra_warnings.append("No BOQ items were extracted.")

    outcome_code = _derive_outcome_code(
        extraction_status=status,
        engine="hybrid",
        item_count=len(merged_items),
        total_raw_regions=sum(int(p.get("raw_region_count") or 0) for p in ok_pages),
        error_code=(doc_error or {}).get("code"),
        has_readable_content=any_readable,
    )
    reconciliation = reconcile_multipage_financials(
        [
            {
                "item": it.get("item"),
                "amount": it.get("amount"),
                "page_number": ((it.get("provenance") or {}).get("amount") or {}).get("source_page")
                or ((it.get("provenance") or {}).get("item") or {}).get("source_page"),
            }
            for it in merged_items
        ],
        {**merged_summary, "provenance": merged_sum_prov},
    )
    return {
        "document": {
            "document_id": doc_id,
            "filename": path.name,
            "page_count": page_count,
            "document_type": config.document_type,
            "extraction_engine": "hybrid",
            "extraction_status": status,
            "outcome_code": outcome_code,
            "duration_seconds": round(time.perf_counter() - t0, 3),
        },
        "classification": cls_info,
        "pages": ordered_pages,
        "items": merged_items,
        "summary": merged_summary,
        "validation": {
            "quantity_rate_check": merged_qr_checks,
            "subtotal_check": subtotal_check,
            "gst_check": gst_check,
            "grand_total_check": grand_total_check,
            "outcome_code": outcome_code,
            "summary_provenance": merged_sum_prov,
            "reconciliation": reconciliation,
            "page_results": ordered_results,
            "warnings": extra_warnings,
        },
        "error": doc_error,
    }


def extract_document(
    pdf_path: str | Path,
    *,
    document_id: str | None = None,
    config: ExtractionConfig | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Validate, classify, route, extract, normalize, and validate a PDF document."""
    cfg = config or ExtractionConfig()
    path = Path(pdf_path)
    doc_id = document_id or str(uuid4())
    t0 = time.perf_counter()

    try:
        validate_pdf_header_and_size(path, max_pdf_bytes=cfg.max_pdf_bytes)
    except DocumentExtractionError as exc:
        status = "EMPTY_DOCUMENT" if exc.code == "EMPTY_FILE" else "FAILED"
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=cfg.document_type,
            extraction_status=status,
            error={"code": exc.code, "message": exc.message},
        )

    try:
        cls_info = classify_pdf(path, max_pdf_pages=cfg.max_pdf_pages)
    except DocumentExtractionError as exc:
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=cfg.document_type,
            extraction_status="FAILED",
            error={"code": exc.code, "message": exc.message},
        )

    route = cls_info["route"]
    page_count = cls_info["page_count"]
    if route == "EMPTY_DOCUMENT":
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=cfg.document_type,
            page_count=page_count,
            extraction_engine="none",
            extraction_status=route,
            classification=cls_info,
        )

    if route == "hybrid":
        docling_exe = resolve_docling_python(cfg.docling_python)
        paddle_exe = resolve_paddle_python(cfg.paddle_python)
        return _extract_hybrid(
            path=path,
            doc_id=doc_id,
            page_count=page_count,
            cls_info=cls_info,
            docling_exe=docling_exe,
            paddle_exe=paddle_exe,
            config=cfg,
            cancel_event=cancel_event,
            t0=t0,
        )

    exe = resolve_docling_python(cfg.docling_python) if route == "docling" else resolve_paddle_python(cfg.paddle_python)
    if not exe.is_file():
        return _base_response(
            document_id=doc_id,
            filename=path.name,
            document_type=cfg.document_type,
            page_count=page_count,
            extraction_engine=route,
            extraction_status="FAILED",
            classification=cls_info,
            error={"code": "MISSING_PYTHON_ENV", "message": f"Executable not found: {exe}"},
        )

    if route == "docling":
        return _extract_digital(
            path=path,
            doc_id=doc_id,
            page_count=page_count,
            cls_info=cls_info,
            docling_exe=exe,
            config=cfg,
            cancel_event=cancel_event,
            t0=t0,
        )

    return _extract_scanned_pages(
        path=path,
        doc_id=doc_id,
        page_count=page_count,
        cls_info=cls_info,
        paddle_exe=exe,
        config=cfg,
        cancel_event=cancel_event,
        t0=t0,
    )
