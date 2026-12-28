"""Geometry-based BOQ OCR row-grouping, column-assignment, and Decimal validator.

Pure Python standard-library module (no extra dependencies).
Note: Assignment flags/margins are geometric heuristics only, NOT statistically
calibrated probabilities.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import re
from statistics import median
from typing import Any

MONEY_QUANT = Decimal("0.01")
DEFAULT_MONEY_TOLERANCE = Decimal("0.01")

ITEM_CODE_RE = re.compile(r"^\d+(?:\.\d+)+$")
GST_RATE_RE = re.compile(r"\bgst\b.*?(\d+(?:\.\d+)?)\s*%", re.IGNORECASE)

HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "item": ("item", "item no", "sr no", "s.no", "code"),
    "description": ("description", "particulars", "work description"),
    "grade": ("grade", "spec", "grade / spec", "grade/spec", "specification"),
    "unit": ("unit", "uom"),
    "quantity": ("quantity", "qty", "qnty"),
    "rate": ("rate", "unit rate", "rate (inr)", "price"),
    "amount": ("amount", "total", "amount (inr)", "line total"),
}

EXPECTED_COLUMNS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")
NUMERIC_COLUMNS = ("quantity", "rate", "amount")


@dataclass(frozen=True)
class OCRRegion:
    region_id: int
    page_number: int
    text: str
    x1: float
    y1: float
    x2: float
    y2: float
    confidence: float

    @property
    def width(self) -> float:
        return self.x2 - self.x1

    @property
    def height(self) -> float:
        return self.y2 - self.y1

    @property
    def center_x(self) -> float:
        return (self.x1 + self.x2) / 2.0

    @property
    def center_y(self) -> float:
        return (self.y1 + self.y2) / 2.0

    def to_provenance(
        self,
        *,
        row_index: int | None = None,
        column: str | None = None,
        flags: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        return {
            "region_id": self.region_id,
            "page_number": self.page_number,
            "text": self.text,
            "confidence": round(self.confidence, 6),
            "bbox": [self.x1, self.y1, self.x2, self.y2],
            "row_index": row_index,
            "column": column,
            "heuristic_flags": list(flags),
        }


@dataclass
class OCRRow:
    row_index: int
    page_number: int
    anchor_y1: float
    anchor_y2: float
    anchor_center_y: float
    anchor_height: float
    regions: list[OCRRegion] = field(default_factory=list)
    region_flags: dict[int, list[str]] = field(default_factory=dict)

    def add(self, region: OCRRegion, flags: list[str] | None = None) -> None:
        self.regions.append(region)
        if flags:
            self.region_flags.setdefault(region.region_id, []).extend(flags)

    def sort_horizontal(self) -> None:
        self.regions.sort(key=lambda r: (r.x1, r.center_y, r.region_id))


@dataclass(frozen=True)
class ColumnBand:
    name: str
    x_min: float
    x_max: float
    header_center_x: float


def parse_decimal(value: str | None) -> Decimal | None:
    """Parse a formatted currency/quantity string into ``Decimal``; never coerces invalid to 0."""
    if value is None:
        return None
    cleaned = value.replace(",", "").replace("₹", "").replace("INR", "").strip()
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    return dec


def fmt_decimal(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def fmt_money(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP), "f")


def _vertical_overlap_ratio(a_y1: float, a_y2: float, b_y1: float, b_y2: float) -> float:
    ha = a_y2 - a_y1
    hb = b_y2 - b_y1
    min_h = min(ha, hb)
    if min_h <= 0:
        return 0.0
    overlap = max(0.0, min(a_y2, b_y2) - max(a_y1, b_y1))
    return overlap / min_h


def _horizontal_overlap_ratio(x1: float, x2: float, band: ColumnBand) -> float:
    w = x2 - x1
    if w <= 0:
        return 0.0
    overlap = max(0.0, min(x2, band.x_max) - max(x1, band.x_min))
    return overlap / w


def _canonical_header_name(text: str) -> str | None:
    norm = re.sub(r"\s+", " ", text.strip().lower()).rstrip(".:")
    for canonical, aliases in HEADER_ALIASES.items():
        if norm in aliases:
            return canonical
    # Prefix check for forms like "grade / spec." or "rate (inr)"
    for canonical, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            if norm.startswith(alias + " ") or norm.startswith(alias + "("):
                return canonical
    return None


def normalize_ocr_regions(
    texts: list[Any],
    boxes: list[Any],
    scores: list[Any],
    *,
    page_number: int = 1,
) -> tuple[list[OCRRegion], list[str]]:
    """Validate and convert parallel OCR arrays into ``OCRRegion`` objects without silent drops."""
    warnings: list[str] = []
    if not (isinstance(texts, list) and isinstance(boxes, list) and isinstance(scores, list)):
        return [], [f"Page {page_number}: OCR arrays must be lists."]

    if not (len(texts) == len(boxes) == len(scores)):
        warnings.append(
            f"Page {page_number}: mismatched OCR array lengths "
            f"(texts={len(texts)}, boxes={len(boxes)}, scores={len(scores)})."
        )

    regions: list[OCRRegion] = []
    for idx, (raw_text, raw_box, raw_score) in enumerate(zip(texts, boxes, scores)):
        if not isinstance(raw_text, str):
            warnings.append(f"Page {page_number} region {idx}: non-string text skipped.")
            continue
        text = raw_text.strip()
        if not text:
            warnings.append(f"Page {page_number} region {idx}: blank text skipped.")
            continue

        if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
            warnings.append(f"Page {page_number} region {idx}: malformed bbox {raw_box!r} skipped.")
            continue
        try:
            x1, y1, x2, y2 = (float(v) for v in raw_box)
            conf = float(raw_score)
        except (TypeError, ValueError):
            warnings.append(f"Page {page_number} region {idx}: non-numeric bbox/score skipped.")
            continue

        if not all(math.isfinite(v) for v in (x1, y1, x2, y2, conf)):
            warnings.append(f"Page {page_number} region {idx}: non-finite bbox/score skipped.")
            continue
        if x2 <= x1 or y2 <= y1:
            warnings.append(
                f"Page {page_number} region {idx}: degenerate bbox [{x1},{y1},{x2},{y2}] skipped."
            )
            continue
        if conf < 0.0 or conf > 1.0:
            warnings.append(
                f"Page {page_number} region {idx}: out-of-range confidence {conf!r}."
            )

        regions.append(
            OCRRegion(
                region_id=idx,
                page_number=page_number,
                text=text,
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                confidence=conf,
            )
        )
    return regions, warnings


def _estimate_body_height(regions: list[OCRRegion]) -> float:
    if not regions:
        return 0.0
    heights = [r.height for r in regions]
    raw_med = float(median(heights))
    body = [h for h in heights if h <= raw_med * 1.8]
    return float(median(body)) if body else raw_med


def group_regions_into_rows(
    regions: list[OCRRegion],
    *,
    min_overlap_ratio: float = 0.40,
    max_center_ratio: float = 0.55,
    max_baseline_ratio: float = 0.55,
    ambiguity_margin_ratio: float = 0.25,
) -> list[OCRRow]:
    """Group OCR regions into rows using frozen anchors, overlap, height, and baseline checks.

    Avoids greedy mean chain drift by keeping each row's initial seed geometry as
    its stable anchor.
    """
    if not regions:
        return []

    body_h = _estimate_body_height(regions)
    sorted_regions = sorted(regions, key=lambda r: (r.center_y, r.x1, r.region_id))
    rows: list[OCRRow] = []

    for region in sorted_regions:
        candidates: list[tuple[float, OCRRow, float]] = []
        for row in rows:
            if row.page_number != region.page_number:
                continue
            min_h = min(region.height, row.anchor_height)
            if min_h <= 0:
                continue
            overlap = _vertical_overlap_ratio(region.y1, region.y2, row.anchor_y1, row.anchor_y2)
            center_dist = abs(region.center_y - row.anchor_center_y)
            baseline_dist = abs(region.y2 - row.anchor_y2)

            if (
                overlap >= min_overlap_ratio
                and center_dist <= max_center_ratio * min_h
                and baseline_dist <= max_baseline_ratio * min_h
            ):
                # Lower score is better: combine normalized center & baseline distance minus overlap.
                score = (center_dist / min_h) + 0.5 * (baseline_dist / min_h) - overlap
                candidates.append((score, row, center_dist))

        if not candidates:
            new_row = OCRRow(
                row_index=len(rows) + 1,
                page_number=region.page_number,
                anchor_y1=region.y1,
                anchor_y2=region.y2,
                anchor_center_y=region.center_y,
                anchor_height=region.height,
            )
            new_row.add(region)
            rows.append(new_row)
        else:
            candidates.sort(key=lambda c: (c[0], c[2], c[1].row_index))
            best_score, best_row, best_dist = candidates[0]
            flags: list[str] = []
            if len(candidates) > 1 and (candidates[1][2] - best_dist) <= ambiguity_margin_ratio * body_h:
                flags.append("ambiguous_row_assignment")
            best_row.add(region, flags)

    rows.sort(key=lambda r: (r.page_number, r.anchor_center_y, r.row_index))
    for idx, row in enumerate(rows, start=1):
        row.row_index = idx
        row.sort_horizontal()
    return rows


def detect_header_and_columns(rows: list[OCRRow]) -> tuple[int | None, list[ColumnBand]]:
    """Detect the BOQ table header row and build non-overlapping horizontal column bands."""
    best_idx: int | None = None
    best_hits: list[tuple[str, OCRRegion]] = []

    for idx, row in enumerate(rows):
        seen: dict[str, OCRRegion] = {}
        for region in row.regions:
            canon = _canonical_header_name(region.text)
            if canon is not None and canon not in seen:
                seen[canon] = region
        if len(seen) >= 4 and "item" in seen and "description" in seen:
            if len(seen) > len(best_hits):
                best_idx = idx
                best_hits = sorted(seen.items(), key=lambda kv: kv[1].center_x)

    if best_idx is None or not best_hits:
        return None, []

    bands: list[ColumnBand] = []
    for i, (name, region) in enumerate(best_hits):
        if i == 0:
            x_min = 0.0
        else:
            prev_r = best_hits[i - 1][1]
            x_min = (prev_r.x2 + region.x1) / 2.0
        if i == len(best_hits) - 1:
            x_max = float("inf")
        else:
            next_r = best_hits[i + 1][1]
            x_max = (region.x2 + next_r.x1) / 2.0
        bands.append(
            ColumnBand(
                name=name,
                x_min=x_min,
                x_max=x_max,
                header_center_x=region.center_x,
            )
        )
    return best_idx, bands


def assign_region_to_column(
    region: OCRRegion,
    columns: list[ColumnBand],
    *,
    ambiguity_overlap_ratio: float = 0.30,
) -> tuple[str | None, list[str]]:
    """Assign a region independently to its best-overlapping header column band."""
    scored: list[tuple[float, float, str]] = []
    for band in columns:
        overlap = _horizontal_overlap_ratio(region.x1, region.x2, band)
        dist = abs(region.center_x - band.header_center_x)
        scored.append((overlap, -dist, band.name))

    if not scored:
        return None, ["no_column_bands"]

    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    best_overlap, _, best_name = scored[0]
    flags: list[str] = []
    if best_overlap <= 0.0:
        return None, ["outside_table_columns"]
    if len(scored) > 1 and scored[1][0] >= ambiguity_overlap_ratio:
        flags.append("ambiguous_column_assignment")
    return best_name, flags


def _is_summary_marker(row: OCRRow) -> bool:
    joined = " ".join(r.text for r in row.regions).lower()
    return any(tok in joined for tok in ("commercial summary", "subtotal", "grand total", "review notes"))


def _build_item_record(
    *,
    columns: list[ColumnBand],
    cells: dict[str, list[tuple[OCRRegion, list[str]]]],
    page_number: int,
    row_index: int,
) -> dict[str, Any]:
    flags: set[str] = set()
    field_text: dict[str, str | None] = {}
    provenance: dict[str, list[dict[str, Any]]] = {}
    all_regions: list[OCRRegion] = []

    for col in EXPECTED_COLUMNS:
        entries = cells.get(col, [])
        if not entries:
            field_text[col] = None
            provenance[col] = []
            continue
        entries.sort(key=lambda e: (e[0].page_number, e[0].center_y, e[0].x1))
        if col in ("item", "unit", *NUMERIC_COLUMNS) and len(entries) > 1:
            flags.add(f"column_collision_{col}")
        for reg, rflags in entries:
            all_regions.append(reg)
            flags.update(rflags)
        provenance[col] = [
            reg.to_provenance(row_index=row_index, column=col, flags=tuple(rflags))
            for reg, rflags in entries
        ]
        if col in ("description", "grade"):
            field_text[col] = " ".join(reg.text for reg, _ in entries)
        else:
            field_text[col] = entries[0][0].text

    qty = parse_decimal(field_text["quantity"])
    rate = parse_decimal(field_text["rate"])
    amount = parse_decimal(field_text["amount"])

    for col, val in (("quantity", qty), ("rate", rate), ("amount", amount)):
        if field_text[col] is None:
            flags.add(f"missing_{col}")
        elif val is None:
            flags.add(f"invalid_number_{col}")

    if field_text["grade"] is None:
        flags.add("missing_grade")
    if field_text["unit"] is None:
        flags.add("missing_unit")

    calc_amount: Decimal | None = None
    diff: Decimal | None = None
    amount_valid: bool | None = None
    if qty is not None and rate is not None:
        calc_amount = qty * rate
        if amount is not None:
            diff = abs(calc_amount - amount)
            amount_valid = diff <= DEFAULT_MONEY_TOLERANCE
            if not amount_valid:
                flags.add("amount_mismatch")

    avg_conf = (
        round(sum(r.confidence for r in all_regions) / len(all_regions), 6)
        if all_regions
        else None
    )
    needs_review = any(
        f.startswith(("ambiguous_", "column_collision_", "missing_quantity", "missing_rate", "missing_amount", "invalid_number_", "amount_mismatch"))
        for f in flags
    )

    return {
        "page_number": page_number,
        "row_index": row_index,
        "item": field_text["item"],
        "description": field_text["description"],
        "grade": field_text["grade"],
        "unit": field_text["unit"],
        "quantity": fmt_decimal(qty),
        "rate": fmt_money(rate),
        "amount": fmt_money(amount),
        "calculated_amount": fmt_money(calc_amount),
        "amount_difference": fmt_money(diff),
        "amount_valid": amount_valid,
        "average_ocr_confidence": avg_conf,
        "heuristic_flags": sorted(flags),
        "needs_review": needs_review,
        "provenance": provenance,
    }


def _extract_summary(
    rows: list[OCRRow],
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    subtotal: Decimal | None = None
    gst_rate: Decimal | None = None
    gst_amount: Decimal | None = None
    grand_total: Decimal | None = None
    summary_provenance: dict[str, list[dict[str, Any]]] = {}

    for row in rows:
        if len(row.regions) < 2:
            continue
        label_text = " ".join(r.text for r in row.regions[:-1]).strip()
        label_lower = label_text.lower()
        val_region = row.regions[-1]
        val = parse_decimal(val_region.text)
        if val is None:
            continue

        if "subtotal" in label_lower and subtotal is None:
            subtotal = val
            summary_provenance["subtotal"] = [r.to_provenance(row_index=row.row_index) for r in row.regions]
        elif "gst" in label_lower and gst_amount is None:
            gst_amount = val
            m = GST_RATE_RE.search(label_text)
            if m:
                gst_rate = parse_decimal(m.group(1))
            summary_provenance["gst"] = [r.to_provenance(row_index=row.row_index) for r in row.regions]
        elif "grand total" in label_lower and grand_total is None:
            grand_total = val
            summary_provenance["grand_total"] = [r.to_provenance(row_index=row.row_index) for r in row.regions]

    item_amounts = [parse_decimal(it["amount"]) for it in items]
    all_items_have_amount = bool(items) and all(a is not None for a in item_amounts)
    items_sum: Decimal | None = (
        sum((a for a in item_amounts if a is not None), Decimal("0"))
        if all_items_have_amount
        else None
    )

    subtotal_valid: bool | None = (
        abs(items_sum - subtotal) <= DEFAULT_MONEY_TOLERANCE
        if items_sum is not None and subtotal is not None
        else None
    )

    expected_gst: Decimal | None = (
        (subtotal * gst_rate / Decimal("100")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        if subtotal is not None and gst_rate is not None
        else None
    )
    gst_valid: bool | None = (
        abs(expected_gst - gst_amount) <= DEFAULT_MONEY_TOLERANCE
        if expected_gst is not None and gst_amount is not None
        else None
    )

    expected_grand: Decimal | None = (
        subtotal + gst_amount
        if subtotal is not None and gst_amount is not None
        else None
    )
    grand_total_valid: bool | None = (
        abs(expected_grand - grand_total) <= DEFAULT_MONEY_TOLERANCE
        if expected_grand is not None and grand_total is not None
        else None
    )

    return {
        "items_sum": fmt_money(items_sum),
        "subtotal": fmt_money(subtotal),
        "subtotal_valid": subtotal_valid,
        "gst_rate_pct": fmt_decimal(gst_rate),
        "expected_gst_amount": fmt_money(expected_gst),
        "gst_amount": fmt_money(gst_amount),
        "gst_valid": gst_valid,
        "expected_grand_total": fmt_money(expected_grand),
        "grand_total": fmt_money(grand_total),
        "grand_total_valid": grand_total_valid,
        "provenance": summary_provenance,
    }


def parse_boq_page(
    texts: list[Any],
    boxes: list[Any],
    scores: list[Any],
    *,
    page_number: int = 1,
    active_columns: list[ColumnBand] | None = None,
) -> dict[str, Any]:
    """Parse one OCR page into structured BOQ rows, items, summary, and warnings."""
    regions, warnings = normalize_ocr_regions(texts, boxes, scores, page_number=page_number)
    rows = group_regions_into_rows(regions)
    header_idx, detected_cols = detect_header_and_columns(rows)
    columns = detected_cols if detected_cols else (active_columns or [])

    items_raw: list[tuple[int, int, dict[str, list[tuple[OCRRegion, list[str]]]]]] = []
    unassigned_rows: list[dict[str, Any]] = []
    summary_rows: list[OCRRow] = []

    if not columns:
        warnings.append(f"Page {page_number}: no BOQ table header detected.")
        return {
            "page_number": page_number,
            "columns": [],
            "rows": rows,
            "items": [],
            "summary_rows": [],
            "unassigned_rows": [
                {"row_index": r.row_index, "texts": [reg.text for reg in r.regions]}
                for r in rows
            ],
            "warnings": warnings,
        }

    in_summary = False
    start_idx = (header_idx + 1) if header_idx is not None else 0
    for row in rows[start_idx:]:
        if _is_summary_marker(row):
            in_summary = True
        if in_summary:
            summary_rows.append(row)
            continue

        row_cells: dict[str, list[tuple[OCRRegion, list[str]]]] = {}
        for region in row.regions:
            col_name, col_flags = assign_region_to_column(region, columns)
            combined_flags = list(row.region_flags.get(region.region_id, [])) + col_flags
            if col_name is not None:
                row_cells.setdefault(col_name, []).append((region, combined_flags))
            else:
                unassigned_rows.append(
                    {"row_index": row.row_index, "unassigned_region": region.to_provenance(row_index=row.row_index, flags=tuple(combined_flags))}
                )

        item_entries = row_cells.get("item", [])
        if item_entries and ITEM_CODE_RE.match(item_entries[0][0].text):
            items_raw.append((row.page_number, row.row_index, row_cells))
            continue

        # Wrapped continuation line: attach description/grade text to previous item row
        only_text_cols = bool(row_cells) and set(row_cells.keys()).issubset({"description", "grade"})
        if only_text_cols and items_raw:
            prev_cells = items_raw[-1][2]
            for col_name, entries in row_cells.items():
                for reg, cflags in entries:
                    prev_cells.setdefault(col_name, []).append(
                        (reg, cflags + ["wrapped_continuation"])
                    )
        else:
            unassigned_rows.append(
                {
                    "row_index": row.row_index,
                    "texts": [reg.text for reg in row.regions],
                }
            )

    items = [
        _build_item_record(
            columns=columns,
            cells=cells,
            page_number=pnum,
            row_index=ridx,
        )
        for pnum, ridx, cells in items_raw
    ]
    return {
        "page_number": page_number,
        "columns": [
            {"name": c.name, "x_min": c.x_min, "x_max": (None if math.isinf(c.x_max) else c.x_max)}
            for c in columns
        ],
        "rows": rows,
        "items": items,
        "summary_rows": summary_rows,
        "unassigned_rows": unassigned_rows,
        "warnings": warnings,
    }


def parse_boq_document(
    pages: list[dict[str, Any]],
    *,
    source_file: str | None = None,
) -> dict[str, Any]:
    """Parse a multi-page PaddleOCR JSON payload into a structured BOQ dictionary."""
    all_items: list[dict[str, Any]] = []
    all_summary_rows: list[OCRRow] = []
    all_warnings: list[str] = []
    active_columns: list[ColumnBand] | None = None
    page_summaries: list[dict[str, Any]] = []
    resolved_source = source_file

    for page_entry in pages:
        page_num = int(page_entry.get("page_number", len(page_summaries) + 1))
        if resolved_source is None and isinstance(page_entry.get("image"), str):
            resolved_source = page_entry["image"]
        res = (page_entry.get("result") or {}).get("res") or {}
        regions, _ = normalize_ocr_regions(
            res.get("rec_texts", []),
            res.get("rec_boxes", []),
            res.get("rec_scores", []),
            page_number=page_num,
        )
        rows = group_regions_into_rows(regions)
        _, detected_cols = detect_header_and_columns(rows)
        if detected_cols:
            active_columns = detected_cols

        parsed = parse_boq_page(
            res.get("rec_texts", []),
            res.get("rec_boxes", []),
            res.get("rec_scores", []),
            page_number=page_num,
            active_columns=active_columns,
        )
        all_items.extend(parsed["items"])
        all_summary_rows.extend(parsed["summary_rows"])
        all_warnings.extend(parsed["warnings"])
        page_summaries.append(
            {
                "page_number": page_num,
                "item_count": len(parsed["items"]),
                "column_count": len(parsed["columns"]),
                "warning_count": len(parsed["warnings"]),
            }
        )

    summary = _extract_summary(all_summary_rows, all_items)
    return {
        "document_type": "BOQ",
        "source_file": resolved_source,
        "page_count": len(pages),
        "pages": page_summaries,
        "item_count": len(all_items),
        "items": all_items,
        "summary": summary,
        "warnings": all_warnings,
    }
