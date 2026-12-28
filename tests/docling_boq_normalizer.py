"""Deterministic normalizer turning Docling JSON exports into structured BOQ records.

Pure Python standard library (zero extra packages, no LLM usage).
Preserves original text, page numbers, bounding boxes, source element refs,
extraction method, merge decisions, and Decimal financial validation flags.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any

MONEY_QUANT = Decimal("0.01")
DEFAULT_TOLERANCE = Decimal("0.01")
ROUNDING_POLICY = "ROUND_HALF_UP to 0.01 (Numeric 2dp money comparisons, tolerance ±0.01)"

EXPECTED_COLUMNS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")
NUMERIC_COLUMNS = ("quantity", "rate", "amount")

HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "item": ("item", "item no", "sr no", "s no", "code", "sl no"),
    "description": ("description", "particulars", "work description"),
    "grade": ("grade", "spec", "grade spec", "specification"),
    "unit": ("unit", "uom"),
    "quantity": ("quantity", "qty", "qnty"),
    "rate": ("rate", "unit rate", "rate inr", "price"),
    "amount": ("amount", "total", "amount inr", "line total"),
}

ITEM_CODE_RE = re.compile(r"^\d+(?:\.\d+)+$")
GST_RATE_RE = re.compile(r"\bgst\b.*?(\d+(?:\.\d+)?)\s*%", re.IGNORECASE)


def normalize_header_text(raw: str | None) -> str:
    """Lowercase and strip punctuation/extra spaces from a header label."""
    if not raw:
        return ""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", raw.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def canonicalize_header(raw: str | None) -> str | None:
    norm = normalize_header_text(raw)
    if not norm:
        return None
    for canonical, aliases in HEADER_ALIASES.items():
        if norm in aliases:
            return canonical
    for canonical, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            if norm.startswith(alias + " "):
                return canonical
    return None


def parse_decimal(raw: str | None) -> Decimal | None:
    """Parse numeric text into ``Decimal``; invalid/missing returns ``None`` (never ``0``)."""
    if raw is None:
        return None
    cleaned = str(raw).replace(",", "").replace("₹", "").replace("INR", "").strip()
    if not cleaned:
        return None
    try:
        d = Decimal(cleaned)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def fmt_decimal(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")


def fmt_money(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP), "f")


def _extract_table_page(table: dict[str, Any]) -> int | None:
    prov = table.get("prov") or []
    if prov and isinstance(prov[0], dict):
        p = prov[0].get("page_no")
        return int(p) if p is not None else None
    return None


def _identify_header_row(grid: list[list[dict[str, Any]]]) -> tuple[int | None, dict[int, str]]:
    """Return ``(header_row_idx, {col_idx: canonical_name})`` for a BOQ table."""
    for ridx, row in enumerate(grid[:3]):
        col_map: dict[int, str] = {}
        seen_names: set[str] = set()
        for cidx, cell in enumerate(row):
            canon = canonicalize_header(cell.get("text", ""))
            if canon is not None and canon not in seen_names:
                col_map[cidx] = canon
                seen_names.add(canon)
        if len(col_map) >= 4 and "item" in seen_names and "description" in seen_names:
            return ridx, col_map
    return None, {}


def _is_summary_table(grid: list[list[dict[str, Any]]]) -> bool:
    flat = " ".join(c.get("text", "") for r in grid for c in r).lower()
    return any(k in flat for k in ("subtotal", "grand total", "gst"))


def _reconcile_boq_tables(
    tables: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Group compatible BOQ tables across pages without merging unrelated tables."""
    warnings: list[str] = []
    boq_groups: list[dict[str, Any]] = []
    summary_tables: list[dict[str, Any]] = []
    merge_decisions: list[dict[str, Any]] = []

    for tbl in tables:
        ref = tbl.get("self_ref", "")
        data = tbl.get("data") or {}
        grid = data.get("grid") or []
        page_no = _extract_table_page(tbl)
        if not grid:
            warnings.append(f"Skipped empty table {ref!r} on page {page_no}.")
            continue

        if _is_summary_table(grid):
            summary_tables.append(tbl)
            continue

        hdr_idx, col_map = _identify_header_row(grid)
        if hdr_idx is None:
            warnings.append(f"Table {ref!r} on page {page_no} has no recognized BOQ header; not merged.")
            merge_decisions.append({"table_ref": ref, "page_no": page_no, "action": "skipped_unrelated"})
            continue

        sig = tuple(col_map[k] for k in sorted(col_map.keys()))
        # Try merging with an existing BOQ group that has the exact same normalized header signature.
        matched_group = next((g for g in boq_groups if g["signature"] == sig), None)
        if matched_group is not None:
            matched_group["fragments"].append(
                {"table": tbl, "page_no": page_no, "header_row_idx": hdr_idx, "col_map": col_map}
            )
            merge_decisions.append(
                {
                    "table_ref": ref,
                    "page_no": page_no,
                    "action": "merged",
                    "group_id": matched_group["group_id"],
                    "signature": list(sig),
                }
            )
        else:
            gid = f"boq_group_{len(boq_groups) + 1}"
            boq_groups.append(
                {
                    "group_id": gid,
                    "signature": sig,
                    "fragments": [
                        {"table": tbl, "page_no": page_no, "header_row_idx": hdr_idx, "col_map": col_map}
                    ],
                }
            )
            merge_decisions.append(
                {
                    "table_ref": ref,
                    "page_no": page_no,
                    "action": "new_group",
                    "group_id": gid,
                    "signature": list(sig),
                }
            )

    return boq_groups, summary_tables, merge_decisions, warnings


def _extract_items_from_group(group: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    items: list[dict[str, Any]] = []
    warnings: list[str] = []

    for frag in group["fragments"]:
        tbl = frag["table"]
        ref = tbl.get("self_ref", "")
        page_no = frag["page_no"]
        hdr_idx = frag["header_row_idx"]
        col_map: dict[int, str] = frag["col_map"]
        grid = (tbl.get("data") or {}).get("grid") or []
        header_sig = tuple(col_map[k] for k in sorted(col_map.keys()))

        for ridx, row in enumerate(grid[hdr_idx + 1 :], start=hdr_idx + 1):
            # Skip repeated header rows inside fragments
            _, row_hdr_map = _identify_header_row([row])
            if row_hdr_map and tuple(row_hdr_map[k] for k in sorted(row_hdr_map.keys())) == header_sig:
                warnings.append(f"Skipped repeated header row {ridx} in {ref} (page {page_no}).")
                continue

            field_values: dict[str, str | None] = {c: None for c in EXPECTED_COLUMNS}
            provenance: dict[str, dict[str, Any] | None] = {c: None for c in EXPECTED_COLUMNS}
            flags: list[str] = []

            for cidx, canon in col_map.items():
                if cidx >= len(row):
                    continue
                cell = row[cidx]
                raw_txt = (cell.get("text") or "").strip()
                field_values[canon] = raw_txt if raw_txt else None
                provenance[canon] = {
                    "original_text": cell.get("text", ""),
                    "page_number": page_no,
                    "bbox": cell.get("bbox"),
                    "source_ref": ref,
                    "row_index": ridx,
                    "col_index": cidx,
                    "extraction_method": "docling_table",
                }

            # Validate item row code
            if not field_values["item"] or not ITEM_CODE_RE.match(field_values["item"]):
                warnings.append(
                    f"Skipped non-item row {ridx} in {ref} (page {page_no}): item={field_values['item']!r}."
                )
                continue

            qty = parse_decimal(field_values["quantity"])
            rate = parse_decimal(field_values["rate"])
            amount = parse_decimal(field_values["amount"])

            for col, parsed_val in (("quantity", qty), ("rate", rate), ("amount", amount)):
                if field_values[col] is None:
                    flags.append(f"missing_{col}")
                elif parsed_val is None:
                    flags.append(f"invalid_number_{col}")
            if field_values["grade"] is None:
                flags.append("missing_grade")
            if field_values["unit"] is None:
                flags.append("missing_unit")

            calc_amt: Decimal | None = None
            diff: Decimal | None = None
            amt_valid: bool | None = None
            if qty is not None and rate is not None:
                calc_amt = (qty * rate).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                if amount is not None:
                    diff = abs(calc_amt - amount)
                    amt_valid = diff <= DEFAULT_TOLERANCE
                    if not amt_valid:
                        flags.append("amount_mismatch")

            needs_review = any(
                f.startswith(("missing_quantity", "missing_rate", "missing_amount", "invalid_number_", "amount_mismatch"))
                for f in flags
            )

            items.append(
                {
                    "page_number": page_no,
                    "source_table": ref,
                    "item": field_values["item"],
                    "description": field_values["description"],
                    "grade": field_values["grade"],
                    "unit": field_values["unit"],
                    "quantity": fmt_decimal(qty),
                    "rate": fmt_money(rate),
                    "amount": fmt_money(amount),
                    "calculated_amount": fmt_money(calc_amt),
                    "amount_difference": fmt_money(diff),
                    "amount_valid": amt_valid,
                    "validation_flags": sorted(set(flags)),
                    "needs_review": needs_review,
                    "provenance": provenance,
                }
            )
    return items, warnings


def _same_line_right_of(label_item: dict[str, Any], value_item: dict[str, Any]) -> bool:
    """Verify two Docling text elements lie on the same page & horizontal baseline with value to the right."""
    lp = (label_item.get("prov") or [{}])[0]
    vp = (value_item.get("prov") or [{}])[0]
    if not lp or not vp:
        return False
    if lp.get("page_no") != vp.get("page_no"):
        return False
    lb = lp.get("bbox")
    vb = vp.get("bbox")
    if not isinstance(lb, dict) or not isinstance(vb, dict):
        return False
    # Docling text prov bboxes are BOTTOMLEFT (t >= b) or TOPLEFT (b >= t)
    lc = (lb["t"] + lb["b"]) / 2.0
    vc = (vb["t"] + vb["b"]) / 2.0
    lh = abs(lb["t"] - lb["b"])
    vh = abs(vb["t"] - vb["b"])
    tol = max(lh, vh, 4.0) * 0.75
    return abs(lc - vc) <= tol and vb["l"] > lb["r"]


def _extract_summary(
    summary_tables: list[dict[str, Any]],
    texts: list[dict[str, Any]],
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    subtotal: Decimal | None = None
    gst_rate: Decimal | None = None
    gst_amount: Decimal | None = None
    grand_total: Decimal | None = None
    prov: dict[str, dict[str, Any]] = {}

    def _record(key: str, label_txt: str, val_txt: str, *, method: str, page_no: int | None, bbox: Any, source_ref: str) -> None:
        nonlocal subtotal, gst_rate, gst_amount, grand_total
        val = parse_decimal(val_txt)
        if val is None:
            return
        ll = label_txt.lower()
        if "subtotal" in ll and subtotal is None:
            subtotal = val
            prov["subtotal"] = {
                "label": label_txt,
                "original_text": val_txt,
                "page_number": page_no,
                "bbox": bbox,
                "source_ref": source_ref,
                "extraction_method": method,
            }
        elif "gst" in ll and gst_amount is None:
            gst_amount = val
            m = GST_RATE_RE.search(label_txt)
            if m:
                gst_rate = parse_decimal(m.group(1))
            prov["gst"] = {
                "label": label_txt,
                "original_text": val_txt,
                "page_number": page_no,
                "bbox": bbox,
                "source_ref": source_ref,
                "extraction_method": method,
            }
        elif "grand total" in ll and grand_total is None:
            grand_total = val
            prov["grand_total"] = {
                "label": label_txt,
                "original_text": val_txt,
                "page_number": page_no,
                "bbox": bbox,
                "source_ref": source_ref,
                "extraction_method": method,
            }

    # 1. Prefer structured Docling summary tables
    for tbl in summary_tables:
        ref = tbl.get("self_ref", "")
        page_no = _extract_table_page(tbl)
        for row in (tbl.get("data") or {}).get("grid") or []:
            if len(row) < 2:
                continue
            label_txt = " ".join((c.get("text") or "").strip() for c in row[:-1]).strip()
            val_cell = row[-1]
            _record(
                label_txt,
                label_txt,
                (val_cell.get("text") or "").strip(),
                method="docling_table",
                page_no=page_no,
                bbox=val_cell.get("bbox"),
                source_ref=ref,
            )

    # 2. Fallback: borderless summary text elements verified by same-line right-of geometry
    for i, item in enumerate(texts):
        if subtotal is not None and gst_amount is not None and grand_total is not None:
            break
        label_txt = (item.get("text") or "").strip()
        ll = label_txt.lower()
        if not any(k in ll for k in ("subtotal", "gst", "grand total")):
            continue
        for j in range(i + 1, min(i + 6, len(texts))):
            cand = texts[j]
            val_txt = (cand.get("text") or "").strip()
            if parse_decimal(val_txt) is None:
                continue
            if _same_line_right_of(item, cand):
                vp = (cand.get("prov") or [{}])[0]
                _record(
                    label_txt,
                    label_txt,
                    val_txt,
                    method="docling_text_same_line",
                    page_no=vp.get("page_no"),
                    bbox=vp.get("bbox"),
                    source_ref=cand.get("self_ref", ""),
                )
                break

    item_amounts = [parse_decimal(it["amount"]) for it in items]
    all_have_amount = bool(items) and all(a is not None for a in item_amounts)
    items_sum = sum((a for a in item_amounts if a is not None), Decimal("0")) if all_have_amount else None

    subtotal_valid = (
        abs(items_sum - subtotal) <= DEFAULT_TOLERANCE
        if (items_sum is not None and subtotal is not None)
        else None
    )
    expected_gst = (
        (subtotal * gst_rate / Decimal("100")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        if (subtotal is not None and gst_rate is not None)
        else None
    )
    gst_valid = (
        abs(expected_gst - gst_amount) <= DEFAULT_TOLERANCE
        if (expected_gst is not None and gst_amount is not None)
        else None
    )
    expected_grand = (
        subtotal + gst_amount
        if (subtotal is not None and gst_amount is not None)
        else None
    )
    grand_total_valid = (
        abs(expected_grand - grand_total) <= DEFAULT_TOLERANCE
        if (expected_grand is not None and grand_total is not None)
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
        "provenance": prov,
    }


def normalize_docling_boq(doc_dict: dict[str, Any]) -> dict[str, Any]:
    """Transform a Docling exported document dictionary into normalized BOQ JSON."""
    tables = list(doc_dict.get("tables") or [])
    texts = list(doc_dict.get("texts") or [])

    boq_groups, summary_tables, merge_decisions, warnings = _reconcile_boq_tables(tables)

    all_items: list[dict[str, Any]] = []
    for group in boq_groups:
        grp_items, grp_warnings = _extract_items_from_group(group)
        all_items.extend(grp_items)
        warnings.extend(grp_warnings)

    if len(boq_groups) > 1:
        warnings.append(
            f"Detected {len(boq_groups)} distinct BOQ table schemas; they were NOT merged."
        )

    summary = _extract_summary(summary_tables, texts, all_items)

    return {
        "document_type": "BOQ",
        "source_name": doc_dict.get("name"),
        "docling_version": doc_dict.get("version"),
        "page_count": len(doc_dict.get("pages") or {}),
        "rounding_policy": ROUNDING_POLICY,
        "item_count": len(all_items),
        "items": all_items,
        "summary": summary,
        "merge_decisions": merge_decisions,
        "warnings": warnings,
    }
