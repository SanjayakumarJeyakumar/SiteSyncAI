"""Pure-Python helpers for full-page content retention (Phase 7B).

Preserves complete extracted text, structured tables (headers/rows/cells), text blocks,
bounding boxes/polygons, OCR confidences, layout metrics, and reproducible render metadata
for every PDF page — without fabricating missing fields or touching BOQ parsing logic.
"""

from __future__ import annotations

import copy
from typing import Any


def _bbox_to_corners(bbox: list[float] | None) -> list[list[float]] | None:
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    x1, y1, x2, y2 = (float(v) for v in bbox)
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]


def _docling_bbox_list(prov_entry: dict[str, Any]) -> list[float] | None:
    bb = prov_entry.get("bbox")
    if isinstance(bb, dict):
        keys = ("l", "t", "r", "b")
        if all(isinstance(bb.get(k), (int, float)) for k in keys):
            return [float(bb["l"]), float(bb["t"]), float(bb["r"]), float(bb["b"])]
    elif isinstance(bb, (list, tuple)) and len(bb) == 4:
        return [float(v) for v in bb]
    return None


def _map_polygon_inverse(
    corners: list[list[float]] | None,
    inverse_matrix_2x3: list[list[float]] | None,
) -> list[list[float]] | None:
    if not corners or not inverse_matrix_2x3:
        return corners
    m = inverse_matrix_2x3
    return [
        [
            round(m[0][0] * float(x) + m[0][1] * float(y) + m[0][2], 3),
            round(m[1][0] * float(x) + m[1][1] * float(y) + m[1][2], 3),
        ]
        for x, y in corners
    ]


def build_render_metadata(
    cls_page: dict[str, Any],
    *,
    render_dpi: int | None = None,
) -> dict[str, Any]:
    """Build lightweight metadata sufficient to re-render the page later without storing PNGs."""
    return {
        "source_page_number": cls_page.get("page_number"),
        "render_dpi": render_dpi,
        "page_width_pt": cls_page.get("page_width_pt"),
        "page_height_pt": cls_page.get("page_height_pt"),
        "orientation": cls_page.get("orientation"),
        "rotation_deg": cls_page.get("rotation_deg"),
    }


def make_page_content_record(
    cls_page: dict[str, Any],
    *,
    extraction_method: str,
    engine: str,
    status: str,
    raw_text: str | None = None,
    text_blocks: list[dict[str, Any]] | None = None,
    tables: list[dict[str, Any]] | None = None,
    ocr_confidence: float | None = None,
    deskew: dict[str, Any] | None = None,
    render_dpi: int | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a canonical retained per-page content dictionary."""
    return {
        "page_number": int(cls_page["page_number"]),
        "extraction_method": extraction_method,
        "engine": engine,
        "status": status,
        "raw_text": raw_text if raw_text else None,
        "text_blocks": list(text_blocks) if text_blocks else [],
        "tables": list(tables) if tables else [],
        "page_width_pt": cls_page.get("page_width_pt"),
        "page_height_pt": cls_page.get("page_height_pt"),
        "orientation": cls_page.get("orientation"),
        "rotation_deg": cls_page.get("rotation_deg"),
        "char_count": int(cls_page.get("char_count") or 0),
        "image_coverage": cls_page.get("image_coverage"),
        "image_count": cls_page.get("image_count"),
        "vector_path_count": cls_page.get("vector_path_count"),
        "ocr_confidence": ocr_confidence,
        "deskew": deskew,
        "render_metadata": build_render_metadata(cls_page, render_dpi=render_dpi),
        "error": error,
    }


def remap_docling_page_numbers(
    doc_dict: dict[str, Any],
    page_map: dict[int, int],
) -> dict[str, Any]:
    """Return a copy of a Docling document dict with ``prov[].page_no`` remapped to original PDF pages."""
    remapped = copy.deepcopy(doc_dict)
    for collection_key in ("texts", "tables", "pictures", "groups", "furniture"):
        items = remapped.get(collection_key)
        if not isinstance(items, list):
            continue
        for el in items:
            if not isinstance(el, dict):
                continue
            for p in el.get("prov") or []:
                if isinstance(p, dict) and isinstance(p.get("page_no"), int):
                    p["page_no"] = page_map.get(p["page_no"], p["page_no"])
    # Also remap top-level ``pages`` dict keys when present.
    if isinstance(remapped.get("pages"), dict):
        new_pages: dict[str, Any] = {}
        for k, v in remapped["pages"].items():
            try:
                old_no = int(k)
                new_no = page_map.get(old_no, old_no)
                if isinstance(v, dict) and isinstance(v.get("page_no"), int):
                    v["page_no"] = new_no
                new_pages[str(new_no)] = v
            except (TypeError, ValueError):
                new_pages[k] = v
        remapped["pages"] = new_pages
    return remapped


def _extract_docling_table_structure(table: dict[str, Any], table_index: int) -> dict[str, Any]:
    data = table.get("data") or {}
    grid = data.get("grid")
    rows: list[list[str]] = []
    headers: list[str] = []
    cell_count = 0

    if isinstance(grid, list) and grid:
        header_row_indices: list[int] = []
        for r_idx, row in enumerate(grid):
            if not isinstance(row, list):
                continue
            row_texts: list[str] = []
            is_header_row = False
            for cell in row:
                if not isinstance(cell, dict):
                    row_texts.append("")
                    continue
                txt = str(cell.get("text") or "").strip()
                if txt:
                    cell_count += 1
                if cell.get("column_header") is True:
                    is_header_row = True
                row_texts.append(txt)
            rows.append(row_texts)
            if is_header_row:
                header_row_indices.append(r_idx)
        if header_row_indices:
            headers = rows[header_row_indices[0]]
        elif rows:
            headers = rows[0]
    else:
        cells = data.get("table_cells") or []
        max_r = -1
        max_c = -1
        cell_map: dict[tuple[int, int], tuple[str, bool]] = {}
        for cell in cells:
            if not isinstance(cell, dict):
                continue
            r = cell.get("start_row_offset_idx")
            c = cell.get("start_col_offset_idx")
            txt = str(cell.get("text") or "").strip()
            if txt:
                cell_count += 1
            if isinstance(r, int) and isinstance(c, int) and r >= 0 and c >= 0:
                max_r = max(max_r, r)
                max_c = max(max_c, c)
                cell_map[(r, c)] = (txt, cell.get("column_header") is True)
        if max_r >= 0 and max_c >= 0:
            header_row_indices = []
            for r in range(max_r + 1):
                row_texts = []
                is_header_row = False
                for c in range(max_c + 1):
                    txt, is_hdr = cell_map.get((r, c), ("", False))
                    if is_hdr:
                        is_header_row = True
                    row_texts.append(txt)
                rows.append(row_texts)
                if is_header_row:
                    header_row_indices.append(r)
            if header_row_indices:
                headers = rows[header_row_indices[0]]
            elif rows:
                headers = rows[0]

    prov = table.get("prov") or []
    bbox = _docling_bbox_list(prov[0]) if (prov and isinstance(prov[0], dict)) else None
    col_count = max((len(r) for r in rows), default=0)
    return {
        "table_index": table_index,
        "source_ref": table.get("self_ref") or f"#/tables/{table_index}",
        "headers": headers,
        "rows": rows,
        "row_count": len(rows),
        "col_count": col_count,
        "cell_count": cell_count,
        "bbox": bbox,
    }


def extract_docling_page_contents(
    doc_dict: dict[str, Any],
    cls_pages: list[dict[str, Any]],
    *,
    target_page_numbers: set[int] | None = None,
) -> dict[int, dict[str, Any]]:
    """Build retained full-page content records from a Docling export dict.

    Assumes ``prov[].page_no`` already matches original 1-based PDF page numbers
    (call :func:`remap_docling_page_numbers` first for hybrid subset PDFs).
    """
    cls_by_num = {int(p["page_number"]): p for p in cls_pages}
    allowed = target_page_numbers if target_page_numbers is not None else set(cls_by_num.keys())

    blocks_by_page: dict[int, list[dict[str, Any]]] = {p: [] for p in allowed}
    tables_by_page: dict[int, list[dict[str, Any]]] = {p: [] for p in allowed}

    for el in doc_dict.get("texts") or []:
        if not isinstance(el, dict):
            continue
        txt = str(el.get("text") or "").strip()
        if not txt:
            continue
        prov = el.get("prov") or []
        first_prov = prov[0] if (prov and isinstance(prov[0], dict)) else None
        pnum = first_prov.get("page_no") if first_prov else None
        if not isinstance(pnum, int) or pnum not in allowed:
            continue
        blocks_by_page[pnum].append(
            {
                "text": txt,
                "label": el.get("label"),
                "bbox": _docling_bbox_list(first_prov) if first_prov else None,
            }
        )

    for tbl_idx, tbl in enumerate(doc_dict.get("tables") or []):
        if not isinstance(tbl, dict):
            continue
        prov = tbl.get("prov") or []
        first_prov = prov[0] if (prov and isinstance(prov[0], dict)) else None
        pnum = first_prov.get("page_no") if first_prov else None
        if not isinstance(pnum, int) or pnum not in allowed:
            continue
        tables_by_page[pnum].append(_extract_docling_table_structure(tbl, tbl_idx))

    out: dict[int, dict[str, Any]] = {}
    for pnum in sorted(allowed):
        cls_pg = cls_by_num[pnum]
        blocks = blocks_by_page.get(pnum, [])
        tables = tables_by_page.get(pnum, [])
        text_lines = [b["text"] for b in blocks if b.get("text")]
        seen_lines = {ln.strip() for ln in text_lines if ln.strip()}
        for tbl in tables:
            for row in tbl.get("rows") or []:
                row_line = " | ".join(c for c in row if c)
                if row_line and row_line not in seen_lines:
                    text_lines.append(row_line)
                    seen_lines.add(row_line)
        raw_text = "\n".join(text_lines) if text_lines else None
        out[pnum] = make_page_content_record(
            cls_pg,
            extraction_method="digital_text",
            engine="docling",
            status="ok",
            raw_text=raw_text,
            text_blocks=blocks,
            tables=tables,
            ocr_confidence=None,
            deskew=None,
        )
    return out


def extract_paddleocr_page_content(
    cls_page: dict[str, Any],
    res_json: dict[str, Any],
    *,
    deskew_meta: dict[str, Any] | None = None,
    render_dpi: int | None = None,
) -> dict[str, Any]:
    """Build a retained full-page content record from a single PaddleOCR page result."""
    res_inner = (res_json or {}).get("res") or {}
    rec_texts = res_inner.get("rec_texts") or []
    rec_scores = res_inner.get("rec_scores") or []
    rec_boxes = res_inner.get("rec_boxes") or []
    rec_polys = res_inner.get("rec_polys") or res_inner.get("dt_polys") or []

    inv_m = (
        deskew_meta.get("inverse_matrix_2x3")
        if (isinstance(deskew_meta, dict) and deskew_meta.get("applied"))
        else None
    )

    blocks: list[dict[str, Any]] = []
    text_lines: list[str] = []
    valid_scores: list[float] = []

    for rid, raw_t in enumerate(rec_texts):
        txt = str(raw_t or "").strip()
        if not txt:
            continue
        score = None
        if rid < len(rec_scores) and isinstance(rec_scores[rid], (int, float)):
            sc = float(rec_scores[rid])
            if 0.0 <= sc <= 1.0:
                score = round(sc, 6)
                valid_scores.append(score)

        bbox = None
        if rid < len(rec_boxes) and isinstance(rec_boxes[rid], (list, tuple)) and len(rec_boxes[rid]) == 4:
            bbox = [float(v) for v in rec_boxes[rid]]

        poly = None
        if rid < len(rec_polys) and isinstance(rec_polys[rid], (list, tuple)) and rec_polys[rid]:
            poly = [[float(pt[0]), float(pt[1])] for pt in rec_polys[rid]]
        elif bbox is not None:
            poly = _bbox_to_corners(bbox)

        orig_poly = _map_polygon_inverse(poly, inv_m) if inv_m else poly
        blocks.append(
            {
                "region_id": rid,
                "text": txt,
                "bbox": bbox,
                "polygon": poly,
                "original_polygon": orig_poly,
                "confidence": score,
            }
        )
        text_lines.append(txt)

    avg_conf = round(sum(valid_scores) / len(valid_scores), 6) if valid_scores else None
    raw_text = "\n".join(text_lines) if text_lines else None
    return make_page_content_record(
        cls_page,
        extraction_method="ocr",
        engine="paddleocr",
        status="ok",
        raw_text=raw_text,
        text_blocks=blocks,
        tables=[],
        ocr_confidence=avg_conf,
        deskew=deskew_meta,
        render_dpi=render_dpi,
    )
