"""Measure header geometry (OLS slope y=ax+b) and evaluate unmodified parser on ablation outputs."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
from statistics import median
import sys

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT))

from tests.boq_ocr_parser import (
    _canonical_header_name,
    detect_header_and_columns,
    group_regions_into_rows,
    normalize_ocr_regions,
    parse_boq_document,
)

ABLATION_DIR = Path(__file__).resolve().parent
GEN_DIR = ABLATION_DIR.parent

DOCS = [
    ("DOC_A", "doc_a_ocr_result.json", "doc_a_ground_truth.json"),
    ("DOC_B", "doc_b_ocr_result.json", "doc_b_ground_truth.json"),
    ("DOC_C", "doc_c_ocr_result.json", "doc_c_ground_truth.json"),
]
FIELDS = ("item", "description", "grade", "unit", "quantity", "rate", "amount")


def _ols_slope(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Ordinary least squares fit y(x) = a*x + b."""
    n = len(points)
    if n < 2:
        return 0.0, (points[0][1] if points else 0.0)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    denom = sum((x - mx) ** 2 for x, _ in points)
    if denom == 0:
        return 0.0, my
    a = sum((x - mx) * (y - my) for x, y in points) / denom
    b = my - a * mx
    return a, b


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


def analyze_config(label: str) -> dict:
    cfg_dir = ABLATION_DIR / label
    timings = json.loads((cfg_dir / "timings.json").read_text(encoding="utf-8"))
    print(f"\n==================== CONFIG: {label} ====================")
    print(f"Timings: {timings}")

    items_ok, items_tot = 0, 0
    field_counts = {f: [0, 0] for f in FIELDS}
    sum_ok, sum_tot = 0, 0
    hdr_ok, hdr_tot = 0, 0
    flagged_items = 0
    total_regions = 0
    page_metrics = []

    for doc_id, ocr_name, gt_name in DOCS:
        ocr_data = json.loads((cfg_dir / ocr_name).read_text(encoding="utf-8"))
        gt_data = json.loads((GEN_DIR / gt_name).read_text(encoding="utf-8"))

        for page in ocr_data:
            pnum = int(page["page_number"])
            res = page["result"]["res"]
            regions, _ = normalize_ocr_regions(
                res["rec_texts"], res["rec_boxes"], res["rec_scores"], page_number=pnum
            )
            total_regions += len(regions)
            heights = [r.height for r in regions]
            h_min = min(heights) if heights else 0.0
            h_med = median(heights) if heights else 0.0
            h_max = max(heights) if heights else 0.0

            # Find all candidate header token boxes by canonical alias
            hdr_tokens = [r for r in regions if _canonical_header_name(r.text) is not None]
            # Keep only the first cluster matching the header band (lowest y with >= 4 tokens)
            hdr_tokens.sort(key=lambda r: (r.center_x, r.center_y))
            seen_canon = {}
            for r in sorted(hdr_tokens, key=lambda r: r.center_y):
                c = _canonical_header_name(r.text)
                if c not in seen_canon:
                    seen_canon[c] = r
            pts = sorted([(r.center_x, r.center_y) for r in seen_canon.values()])
            slope_a, intercept_b = _ols_slope(pts)
            y_disp = (max(y for _, y in pts) - min(y for _, y in pts)) if pts else 0.0
            dy_lr = (pts[-1][1] - pts[0][1]) if len(pts) >= 2 else 0.0
            mean_conf = (sum(r.confidence for r in regions) / len(regions)) if regions else 0.0

            rows = group_regions_into_rows(regions)
            hidx, cols = detect_header_and_columns(rows)
            hdr_tot += 1
            if hidx is not None and len(cols) == 7:
                hdr_ok += 1

            pm = {
                "doc": doc_id,
                "page": pnum,
                "regions": len(regions),
                "mean_conf": round(mean_conf, 5),
                "h_min_med_max": [round(h_min, 1), round(h_med, 1), round(h_max, 1)],
                "hdr_tokens": len(seen_canon),
                "hdr_y_range_px": round(y_disp, 2),
                "hdr_dy_left_to_right_px": round(dy_lr, 2),
                "ols_slope_px_per_px": round(slope_a, 6),
                "ols_intercept_b": round(intercept_b, 2),
                "parser_header_cols": len(cols),
            }
            page_metrics.append(pm)
            print(f"  GEOM {pm}")

        parsed = parse_boq_document(ocr_data)
        gt_by_item = {it["item"]: it for it in gt_data["items"]}
        got_by_item = {it["item"]: it for it in parsed["items"] if it.get("item")}
        items_tot += len(gt_by_item)
        for code, gt_it in gt_by_item.items():
            got_it = got_by_item.get(code)
            if got_it is None:
                for f in FIELDS:
                    field_counts[f][1] += 1
                continue
            items_ok += 1
            if got_it.get("needs_review"):
                flagged_items += 1
            for f in FIELDS:
                field_counts[f][1] += 1
                if _norm_eq(f, gt_it[f], got_it.get(f)):
                    field_counts[f][0] += 1

        gt_sum = gt_data["summary"]
        got_sum = parsed["summary"]
        for sk in ("subtotal", "gst_rate_pct", "gst_amount", "grand_total"):
            if gt_sum.get(sk) is not None:
                sum_tot += 1
                if _norm_eq("amount" if sk != "gst_rate_pct" else "grade", gt_sum[sk], got_sum.get(sk)):
                    sum_ok += 1

    print(f"TOTAL regions={total_regions} | hdr_7col={hdr_ok}/{hdr_tot} | items={items_ok}/{items_tot} | flagged={flagged_items}")
    for f in FIELDS:
        print(f"  {f:<12}: {field_counts[f][0]}/{field_counts[f][1]}")
    print(f"  summary     : {sum_ok}/{sum_tot}")
    return {
        "label": label,
        "timings": timings,
        "total_regions": total_regions,
        "hdr_7col": [hdr_ok, hdr_tot],
        "items": [items_ok, items_tot],
        "fields": field_counts,
        "summary": [sum_ok, sum_tot],
        "flagged_items": flagged_items,
        "pages": page_metrics,
    }


def main() -> None:
    en = analyze_config("enabled")
    dis = analyze_config("disabled")
    (ABLATION_DIR / "ablation_summary.json").write_text(
        json.dumps({"enabled": en, "disabled": dis}, indent=2),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
