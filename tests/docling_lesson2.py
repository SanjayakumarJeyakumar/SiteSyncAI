"""Docling Lesson 2 — Generalization Testing on DOC_A, DOC_B, and DOC_C.

MUST be executed with:
    .venv-docling\\Scripts\\python.exe tests\\docling_lesson2.py
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from pathlib import Path
import re
import time

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.document_converter import DocumentConverter, PdfFormatOption

REPO_ROOT = Path(__file__).resolve().parent.parent
GEN_DIR = REPO_ROOT / "tests" / "ocr_samples" / "generalization"
OUT_DIR = REPO_ROOT / "tests" / "ocr_samples" / "docling_generalization"

DOCS = [
    ("DOC_A", "doc_a_different_layout.pdf", "doc_a_ground_truth.json"),
    ("DOC_B", "doc_b_complex_descriptions.pdf", "doc_b_ground_truth.json"),
    ("DOC_C", "doc_c_multipage_boq.pdf", "doc_c_ground_truth.json"),
]

FIELDS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")
MONEY_QUANT = Decimal("0.01")
TOL = Decimal("0.01")
ITEM_CODE_RE = re.compile(r"^\d+(?:\.\d+)+$")
GST_RATE_RE = re.compile(r"\bgst\b.*?(\d+(?:\.\d+)?)\s*%", re.IGNORECASE)


def _dec(val: str | None) -> Decimal | None:
    if val is None:
        return None
    cleaned = str(val).replace(",", "").replace("₹", "").replace("INR", "").strip()
    if not cleaned:
        return None
    try:
        d = Decimal(cleaned)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _norm_eq(field: str, expected, actual) -> bool:
    if expected is None and (actual is None or str(actual).strip() == ""):
        return True
    if expected is None or actual is None or str(actual).strip() == "":
        return False
    if field in ("quantity", "rate", "amount"):
        de = _dec(expected)
        da = _dec(actual)
        return de is not None and da is not None and de == da
    return " ".join(str(expected).split()) == " ".join(str(actual).split())


def _extract_tables_from_doc(doc) -> list[dict]:
    out = []
    for idx, tbl in enumerate(getattr(doc, "tables", []) or [], start=1):
        data = getattr(tbl, "data", None)
        grid = []
        if data is not None and getattr(data, "grid", None):
            for row in data.grid:
                grid.append([getattr(c, "text", "").strip() for c in row])
        prov_pages = []
        for p in getattr(tbl, "prov", None) or []:
            prov_pages.append(getattr(p, "page_no", None))
        out.append({
            "table_index": idx,
            "num_rows": getattr(data, "num_rows", None) if data is not None else None,
            "num_cols": getattr(data, "num_cols", None) if data is not None else None,
            "pages": prov_pages,
            "has_bbox": bool(getattr(tbl, "prov", None)),
            "grid": grid,
        })
    return out


def _map_boq_rows(tables: list[dict]) -> tuple[list[dict], dict]:
    items = []
    summary: dict = {"subtotal": None, "gst_rate_pct": None, "gst_amount": None, "grand_total": None}
    for tbl in tables:
        grid = tbl["grid"]
        if not grid:
            continue
        for row in grid:
            if not row:
                continue
            first = row[0].strip()
            # BOQ item rows (expect 7 columns)
            if ITEM_CODE_RE.match(first) and len(row) == 7:
                items.append({
                    "table_index": tbl["table_index"],
                    "page_number": tbl["pages"][0] if tbl["pages"] else None,
                    "item": row[0] or None,
                    "description": row[1] or None,
                    "grade": row[2] or None,
                    "unit": row[3] or None,
                    "quantity": row[4] or None,
                    "rate": row[5] or None,
                    "amount": row[6] or None,
                })
                continue
            # Summary rows (2+ cols)
            joined_low = " ".join(row[:-1]).lower()
            val = _dec(row[-1]) if len(row) >= 2 else None
            if val is not None:
                if "subtotal" in joined_low and summary["subtotal"] is None:
                    summary["subtotal"] = format(val.quantize(MONEY_QUANT, ROUND_HALF_UP), "f")
                elif "gst" in joined_low and summary["gst_amount"] is None:
                    summary["gst_amount"] = format(val.quantize(MONEY_QUANT, ROUND_HALF_UP), "f")
                    m = GST_RATE_RE.search(" ".join(row[:-1]))
                    if m:
                        summary["gst_rate_pct"] = m.group(1)
                elif "grand total" in joined_low and summary["grand_total"] is None:
                    summary["grand_total"] = format(val.quantize(MONEY_QUANT, ROUND_HALF_UP), "f")
    return items, summary


def _validate_financials(items: list[dict], summary: dict) -> dict:
    item_checks = []
    amounts = []
    for it in items:
        q = _dec(it["quantity"])
        r = _dec(it["rate"])
        a = _dec(it["amount"])
        if q is not None and r is not None and a is not None:
            calc = (q * r).quantize(MONEY_QUANT, ROUND_HALF_UP)
            diff = abs(calc - a)
            ok = diff <= TOL
        else:
            calc, diff, ok = None, None, None
        if a is not None:
            amounts.append(a)
        item_checks.append({
            "item": it["item"],
            "calculated_amount": format(calc, "f") if calc is not None else None,
            "extracted_amount": format(a, "f") if a is not None else None,
            "difference": format(diff, "f") if diff is not None else None,
            "valid": ok,
        })

    items_sum = sum(amounts, Decimal("0")) if items and len(amounts) == len(items) else None
    sub = _dec(summary["subtotal"])
    gst_rate = _dec(summary["gst_rate_pct"])
    gst_amt = _dec(summary["gst_amount"])
    grand = _dec(summary["grand_total"])

    expected_gst = (sub * gst_rate / Decimal("100")).quantize(MONEY_QUANT, ROUND_HALF_UP) if (sub is not None and gst_rate is not None) else None
    expected_grand = (sub + gst_amt) if (sub is not None and gst_amt is not None) else None

    return {
        "item_checks": item_checks,
        "items_sum": format(items_sum, "f") if items_sum is not None else None,
        "subtotal": summary["subtotal"],
        "subtotal_valid": abs(items_sum - sub) <= TOL if (items_sum is not None and sub is not None) else None,
        "gst_rate_pct": summary["gst_rate_pct"],
        "expected_gst_amount": format(expected_gst, "f") if expected_gst is not None else None,
        "gst_amount": summary["gst_amount"],
        "gst_valid": abs(expected_gst - gst_amt) <= TOL if (expected_gst is not None and gst_amt is not None) else None,
        "expected_grand_total": format(expected_grand, "f") if expected_grand is not None else None,
        "grand_total": summary["grand_total"],
        "grand_total_valid": abs(expected_grand - grand) <= TOL if (expected_grand is not None and grand is not None) else None,
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    pipeline_options = PdfPipelineOptions(do_ocr=False)
    converter = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)}
    )

    overall_items = [0, 0]
    overall_fields = {f: [0, 0] for f in FIELDS}
    overall_summary = [0, 0]
    doc_results = []

    for doc_id, pdf_name, gt_name in DOCS:
        pdf_path = GEN_DIR / pdf_name
        gt = json.loads((GEN_DIR / gt_name).read_text(encoding="utf-8"))

        t0 = time.perf_counter()
        conv = converter.convert(pdf_path)
        dt = round(time.perf_counter() - t0, 3)

        doc = conv.document
        md_text = doc.export_to_markdown()
        doc_dict = doc.export_to_dict()
        (OUT_DIR / f"{doc_id}.md").write_text(md_text, encoding="utf-8")
        (OUT_DIR / f"{doc_id}.json").write_text(json.dumps(doc_dict, indent=2, ensure_ascii=False), encoding="utf-8")

        tables = _extract_tables_from_doc(doc)
        items, summary = _map_boq_rows(tables)
        fin = _validate_financials(items, summary)

        # Also check text items for summary if Docling did NOT put Commercial Summary into a table
        if any(summary[k] is None for k in summary) and gt["summary"].get("subtotal") is not None:
            raw_texts = [getattr(t, "text", "").strip() for t in getattr(doc, "texts", []) or []]
            # Keep raw_texts in output for honest reporting (do NOT fabricate table extraction!)
        else:
            raw_texts = []

        gt_by_item = {it["item"]: it for it in gt["items"]}
        got_by_item = {it["item"]: it for it in items}
        mismatches = []
        d_items_ok = 0
        d_fields = {f: [0, 0] for f in FIELDS}

        overall_items[1] += len(gt_by_item)
        for code, gt_it in gt_by_item.items():
            got_it = got_by_item.get(code)
            if got_it is None:
                mismatches.append({"item": code, "field": "ROW_MISSING", "expected": gt_it, "actual": None})
                for f in FIELDS:
                    d_fields[f][1] += 1
                    overall_fields[f][1] += 1
                continue
            d_items_ok += 1
            overall_items[0] += 1
            for f in FIELDS:
                d_fields[f][1] += 1
                overall_fields[f][1] += 1
                if _norm_eq(f, gt_it[f], got_it.get(f)):
                    d_fields[f][0] += 1
                    overall_fields[f][0] += 1
                else:
                    mismatches.append({"item": code, "field": f, "expected": gt_it[f], "actual": got_it.get(f)})

        d_sum = [0, 0]
        for sk in ("subtotal", "gst_rate_pct", "gst_amount", "grand_total"):
            if gt["summary"].get(sk) is not None:
                d_sum[1] += 1
                overall_summary[1] += 1
                if _norm_eq("amount" if sk != "gst_rate_pct" else "grade", gt["summary"][sk], summary.get(sk)):
                    d_sum[0] += 1
                    overall_summary[0] += 1
                else:
                    mismatches.append({"item": "SUMMARY", "field": sk, "expected": gt["summary"][sk], "actual": summary.get(sk)})

        res_entry = {
            "document_id": doc_id,
            "pdf": pdf_name,
            "status": str(getattr(conv, "status", "unknown")),
            "duration_seconds": dt,
            "page_count": len(getattr(doc, "pages", {}) or {}),
            "table_count": len(tables),
            "table_shapes": [
                {"table_index": t["table_index"], "rows": t["num_rows"], "cols": t["num_cols"], "pages": t["pages"], "has_bbox": t["has_bbox"]}
                for t in tables
            ],
            "items_detected": [d_items_ok, len(gt_by_item)],
            "fields": d_fields,
            "summary_matched": d_sum,
            "financial_validation": fin,
            "mismatches": mismatches,
            "unparsed_summary_texts_sample": raw_texts[-8:] if raw_texts else [],
            "errors": [str(e) for e in (getattr(conv, "errors", None) or [])],
        }
        doc_results.append(res_entry)
        print(f"\n=== {doc_id} ({dt}s, {res_entry['status']}, tables={len(tables)}) ===")
        print(f"  shapes: {res_entry['table_shapes']}")
        print(f"  items: {d_items_ok}/{len(gt_by_item)} | summary_in_tables: {d_sum[0]}/{d_sum[1]} | mismatches: {len(mismatches)}")
        for mm in mismatches:
            print(f"  MISMATCH: {mm}")
        if raw_texts:
            print(f"  tail texts (summary not in table): {raw_texts[-8:]}")

    summary_payload = {
        "do_ocr": False,
        "overall_items": overall_items,
        "overall_fields": overall_fields,
        "overall_summary": overall_summary,
        "documents": doc_results,
    }
    (OUT_DIR / "generalization_summary.json").write_text(
        json.dumps(summary_payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print("\n=== OVERALL (MATCH / DENOMINATOR) ===")
    print(f"Items: {overall_items[0]}/{overall_items[1]}")
    for f in FIELDS:
        print(f"  {f:<12}: {overall_fields[f][0]}/{overall_fields[f][1]}")
    print(f"  summary     : {overall_summary[0]}/{overall_summary[1]}")


if __name__ == "__main__":
    main()
