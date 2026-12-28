"""Evaluate the unmodified tests/boq_ocr_parser.py against all 3 generalization BOQs."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))

from tests.boq_ocr_parser import parse_boq_document

GEN_DIR = Path(__file__).resolve().parent
RENDER_DIR = GEN_DIR / "rendered"

CASES = [
    ("DOC_A", "doc_a_ocr_result.json", "doc_a_ground_truth.json", "doc_a_parsed.json"),
    ("DOC_B", "doc_b_ocr_result.json", "doc_b_ground_truth.json", "doc_b_parsed.json"),
    ("DOC_C", "doc_c_ocr_result.json", "doc_c_ground_truth.json", "doc_c_parsed.json"),
]

FIELDS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")


def _norm_eq(field: str, expected, actual) -> bool:
    if expected is None and actual is None:
        return True
    if expected is None or actual is None:
        return False
    if field in ("quantity", "rate", "amount"):
        try:
            return Decimal(str(expected)) == Decimal(str(actual))
        except InvalidOperation:
            return False
    return " ".join(str(expected).split()) == " ".join(str(actual).split())


def main() -> None:
    totals = {f: [0, 0] for f in FIELDS}  # [match, total]
    summary_totals = [0, 0]
    items_detected = [0, 0]
    all_failures = []

    for doc_id, ocr_name, gt_name, parsed_name in CASES:
        ocr_data = json.loads((RENDER_DIR / ocr_name).read_text(encoding="utf-8"))
        gt_data = json.loads((GEN_DIR / gt_name).read_text(encoding="utf-8"))
        parsed = parse_boq_document(ocr_data)
        (RENDER_DIR / parsed_name).write_text(json.dumps(parsed, indent=2, ensure_ascii=False), encoding="utf-8")

        gt_by_item = {it["item"]: it for it in gt_data["items"]}
        got_by_item = {it["item"]: it for it in parsed["items"] if it.get("item")}

        print(f"\n=== {doc_id} ===")
        print(f"Expected items: {len(gt_by_item)} | Extracted items: {len(parsed['items'])} | Warnings: {parsed['warnings']}")
        items_detected[1] += len(gt_by_item)

        for code, gt_it in gt_by_item.items():
            got_it = got_by_item.get(code)
            if got_it is None:
                all_failures.append((doc_id, gt_it["page_number"], code, "ROW_MISSING", gt_it, None))
                for f in FIELDS:
                    totals[f][1] += 1
                print(f"  MISSING ITEM {code} (page {gt_it['page_number']})")
                continue
            items_detected[0] += 1
            for f in FIELDS:
                totals[f][1] += 1
                ok = _norm_eq(f, gt_it[f], got_it.get(f))
                if ok:
                    totals[f][0] += 1
                else:
                    prov = got_it.get("provenance", {}).get(f, [])
                    all_failures.append((doc_id, gt_it["page_number"], code, f, gt_it[f], got_it.get(f), prov, got_it.get("heuristic_flags")))
                    print(f"  MISMATCH {code}.{f}: expected={gt_it[f]!r} actual={got_it.get(f)!r} flags={got_it.get('heuristic_flags')} prov={prov}")
            if got_it.get("needs_review"):
                print(f"  FLAGGED {code}: needs_review=True flags={got_it.get('heuristic_flags')}")

        # Check summary fields when present in ground truth
        gt_sum = gt_data["summary"]
        got_sum = parsed["summary"]
        for sk in ("subtotal", "gst_rate_pct", "gst_amount", "grand_total"):
            if gt_sum.get(sk) is not None:
                summary_totals[1] += 1
                if _norm_eq("amount" if sk != "gst_rate_pct" else "grade", gt_sum[sk], got_sum.get(sk)):
                    summary_totals[0] += 1
                else:
                    all_failures.append((doc_id, 2, "SUMMARY", sk, gt_sum[sk], got_sum.get(sk)))
                    print(f"  SUMMARY MISMATCH {sk}: expected={gt_sum[sk]!r} actual={got_sum.get(sk)!r}")
        if gt_sum.get("subtotal") is not None:
            print(f"  SUMMARY: {json.dumps({k: v for k, v in got_sum.items() if k != 'provenance'})}")

    print("\n=== EXACT COUNTS (MATCH / DENOMINATOR) ===")
    print(f"Items detected: {items_detected[0]}/{items_detected[1]}")
    for f in FIELDS:
        print(f"  {f:<12}: {totals[f][0]}/{totals[f][1]}")
    print(f"  summary     : {summary_totals[0]}/{summary_totals[1]}")
    print(f"Total failure records: {len(all_failures)}")


if __name__ == "__main__":
    main()
