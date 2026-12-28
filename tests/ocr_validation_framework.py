"""Lesson 5.4 — Real-World BOQ OCR Annotation Validator & Evaluation Framework.

Pure Python standard library (zero extra packages).
Strictly separates ``original_text`` from ``normalized_value`` and refuses to
compute real-world accuracy metrics unless ``document_origin == "genuine_scan"``
and ``review_status == "reviewed"`` (unless ``allow_synthetic=True`` is explicitly passed).
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import math
from pathlib import Path
from typing import Any

MONEY_QUANT = Decimal("0.01")
DEFAULT_MONEY_TOLERANCE = Decimal("0.01")

VALID_ORIGINS = frozenset({"genuine_scan", "synthetic_rasterized", "digital_pdf"})
VALID_DOC_REVIEW_STATUS = frozenset({"unreviewed", "draft", "reviewed", "rejected"})
VALID_FIELD_REVIEW_STATUS = frozenset({"unreviewed", "draft", "reviewed", "ambiguous", "illegible"})
REQUIRED_DOC_KEYS = (
    "schema_version",
    "document_id",
    "document_origin",
    "document_type",
    "page_count",
    "review_status",
    "pages",
    "items",
    "summary",
)
REQUIRED_ITEM_KEYS = ("page_number", "item_code", "description", "unit", "quantity", "rate", "amount", "review_status")
NUMERIC_ITEM_FIELDS = ("quantity", "rate", "amount")
TEXT_ITEM_FIELDS = ("item_code", "description", "grade", "unit")
SUMMARY_NUMERIC_FIELDS = ("subtotal", "gst_rate_pct", "gst_amount", "grand_total")


def _parse_decimal(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    try:
        d = Decimal(str(raw).strip())
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _validate_bbox(
    bbox: Any,
    *,
    label: str,
    page_dims: tuple[float, float] | None,
    errors: list[str],
) -> None:
    if bbox is None:
        return
    if not isinstance(bbox, list) or len(bbox) != 4:
        errors.append(f"{label}: bbox must be a 4-element list [x1, y1, x2, y2].")
        return
    try:
        x1, y1, x2, y2 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        errors.append(f"{label}: bbox values must be numeric.")
        return
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        errors.append(f"{label}: bbox contains non-finite coordinate.")
        return
    if x1 < 0 or y1 < 0 or x2 <= x1 or y2 <= y1:
        errors.append(f"{label}: invalid bbox ordering/sign {bbox}.")
        return
    if page_dims is not None:
        pw, ph = page_dims
        if x2 > pw + 1e-3 or y2 > ph + 1e-3:
            errors.append(f"{label}: bbox {bbox} exceeds page bounds ({pw}x{ph}).")


def load_annotation_json(path: str | Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Safely load an annotation JSON file, returning ``(data, errors)``."""
    p = Path(path)
    if not p.is_file():
        return None, [f"Annotation file not found: {p}"]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return None, [f"Invalid JSON syntax: {exc}"]
    if not isinstance(data, dict):
        return None, ["Annotation JSON root must be an object."]
    return data, []


def validate_annotation(
    annotation: Any,
    *,
    money_tolerance: Decimal = DEFAULT_MONEY_TOLERANCE,
) -> dict[str, Any]:
    """Validate annotation schema completeness, geometry, duplicates, numerics, and totals."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(annotation, dict):
        return {"valid": False, "errors": ["Annotation must be a JSON object."], "warnings": []}

    for k in REQUIRED_DOC_KEYS:
        if k not in annotation:
            errors.append(f"Missing required top-level field: '{k}'.")
    if errors:
        return {"valid": False, "errors": errors, "warnings": warnings}

    origin = annotation.get("document_origin")
    if origin not in VALID_ORIGINS:
        errors.append(f"Invalid document_origin: {origin!r}.")
    if annotation.get("review_status") not in VALID_DOC_REVIEW_STATUS:
        errors.append(f"Invalid document review_status: {annotation.get('review_status')!r}.")

    page_count = annotation.get("page_count")
    if not isinstance(page_count, int) or isinstance(page_count, bool) or page_count < 1:
        errors.append(f"Invalid page_count: {page_count!r}.")
        page_count = 0

    page_dims_map: dict[int, tuple[float, float]] = {}
    pages = annotation.get("pages")
    if not isinstance(pages, list) or not pages:
        errors.append("'pages' must be a non-empty list.")
    else:
        seen_pages: set[int] = set()
        for idx, pg in enumerate(pages):
            if not isinstance(pg, dict):
                errors.append(f"pages[{idx}] must be an object.")
                continue
            pnum = pg.get("page_number")
            pw, ph = pg.get("width_px"), pg.get("height_px")
            if not isinstance(pnum, int) or isinstance(pnum, bool) or pnum < 1 or (page_count and pnum > page_count):
                errors.append(f"pages[{idx}]: invalid page_number {pnum!r} for page_count={page_count}.")
                continue
            if pnum in seen_pages:
                errors.append(f"pages[{idx}]: duplicate page_number {pnum}.")
            seen_pages.add(pnum)
            if not isinstance(pw, (int, float)) or not isinstance(ph, (int, float)) or pw <= 0 or ph <= 0:
                errors.append(f"pages[{idx}]: width_px and height_px must be positive numbers.")
            else:
                page_dims_map[pnum] = (float(pw), float(ph))

    items = annotation.get("items")
    seen_codes: set[str] = set()
    item_amounts: list[Decimal | None] = []
    if not isinstance(items, list):
        errors.append("'items' must be a list.")
        items = []

    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            errors.append(f"items[{idx}] must be an object.")
            continue
        for rk in REQUIRED_ITEM_KEYS:
            if rk not in it:
                errors.append(f"items[{idx}]: missing required field '{rk}'.")
        pnum = it.get("page_number")
        pdims = None
        if not isinstance(pnum, int) or isinstance(pnum, bool) or pnum < 1 or (page_count and pnum > page_count):
            errors.append(f"items[{idx}]: invalid page_number {pnum!r} (page_count={page_count}).")
        else:
            pdims = page_dims_map.get(pnum)

        # Validate item_code uniqueness
        ic_field = it.get("item_code")
        if isinstance(ic_field, dict) and ic_field.get("normalized_value"):
            code = str(ic_field["normalized_value"]).strip()
            if code in seen_codes:
                errors.append(f"items[{idx}]: duplicate item_code '{code}'.")
            seen_codes.add(code)

        # Validate per-field structure & bounding boxes
        parsed_nums: dict[str, Decimal | None] = {}
        for fname in (*TEXT_ITEM_FIELDS, *NUMERIC_ITEM_FIELDS):
            fval = it.get(fname)
            if fval is None:
                parsed_nums[fname] = None
                continue
            if not isinstance(fval, dict):
                errors.append(f"items[{idx}].{fname}: must be an annotated field object or null.")
                parsed_nums[fname] = None
                continue
            for fk in ("original_text", "normalized_value", "bbox", "annotation_confidence", "review_status"):
                if fk not in fval:
                    errors.append(f"items[{idx}].{fname}: missing key '{fk}'.")
            if fval.get("review_status") not in VALID_FIELD_REVIEW_STATUS:
                errors.append(f"items[{idx}].{fname}: invalid review_status {fval.get('review_status')!r}.")
            conf = fval.get("annotation_confidence")
            if conf is not None and (not isinstance(conf, (int, float)) or not (0.0 <= float(conf) <= 1.0)):
                errors.append(f"items[{idx}].{fname}: annotation_confidence must be in [0, 1].")
            _validate_bbox(fval.get("bbox"), label=f"items[{idx}].{fname}", page_dims=pdims, errors=errors)

            if fname in NUMERIC_ITEM_FIELDS:
                norm_v = fval.get("normalized_value")
                if norm_v is not None:
                    dec = _parse_decimal(norm_v)
                    if dec is None:
                        errors.append(f"items[{idx}].{fname}: invalid numeric normalized_value {norm_v!r}.")
                    parsed_nums[fname] = dec
                else:
                    parsed_nums[fname] = None

        q, r, a = parsed_nums.get("quantity"), parsed_nums.get("rate"), parsed_nums.get("amount")
        item_amounts.append(a)
        if q is not None and r is not None and a is not None:
            calc = (q * r).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            if abs(calc - a) > money_tolerance:
                errors.append(f"items[{idx}]: financial mismatch qty*rate={calc} != amount={a}.")

    summary = annotation.get("summary")
    sum_vals: dict[str, Decimal | None] = {}
    if not isinstance(summary, dict):
        errors.append("'summary' must be an object.")
    else:
        for sf in SUMMARY_NUMERIC_FIELDS:
            sfield = summary.get(sf)
            if sfield is None:
                sum_vals[sf] = None
                continue
            if not isinstance(sfield, dict):
                errors.append(f"summary.{sf}: must be an annotated numeric field object or null.")
                sum_vals[sf] = None
                continue
            norm_v = sfield.get("normalized_value")
            if norm_v is not None:
                dec = _parse_decimal(norm_v)
                if dec is None:
                    errors.append(f"summary.{sf}: invalid numeric normalized_value {norm_v!r}.")
                sum_vals[sf] = dec
            else:
                sum_vals[sf] = None
            _validate_bbox(sfield.get("bbox"), label=f"summary.{sf}", page_dims=None, errors=errors)

        sub = sum_vals.get("subtotal")
        gst_rate = sum_vals.get("gst_rate_pct")
        gst_amt = sum_vals.get("gst_amount")
        grand = sum_vals.get("grand_total")

        if sub is not None and items and all(v is not None for v in item_amounts):
            items_sum = sum((v for v in item_amounts if v is not None), Decimal("0")).quantize(MONEY_QUANT)
            if abs(items_sum - sub) > money_tolerance:
                errors.append(f"summary.subtotal ({sub}) != sum of item amounts ({items_sum}).")
        if sub is not None and gst_rate is not None and gst_amt is not None:
            exp_gst = (sub * gst_rate / Decimal("100")).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            if abs(exp_gst - gst_amt) > money_tolerance:
                errors.append(f"summary.gst_amount ({gst_amt}) != expected GST ({exp_gst}).")
        if sub is not None and gst_amt is not None and grand is not None:
            exp_grand = (sub + gst_amt).quantize(MONEY_QUANT)
            if abs(exp_grand - grand) > money_tolerance:
                errors.append(f"summary.grand_total ({grand}) != subtotal + gst_amount ({exp_grand}).")

    return {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}


def _levenshtein(seq_a: list[Any] | str, seq_b: list[Any] | str) -> int:
    la, lb = len(seq_a), len(seq_b)
    if la == 0:
        return lb
    if lb == 0:
        return la
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        curr = [i] + [0] * lb
        ai = seq_a[i - 1]
        for j in range(1, lb + 1):
            cost = 0 if ai == seq_b[j - 1] else 1
            curr[j] = min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[lb]


def character_error_rate(reference: str, hypothesis: str) -> float:
    """Compute Character Error Rate (CER = edit_distance / len(reference))."""
    ref = reference or ""
    hyp = hypothesis or ""
    if not ref:
        return 0.0 if not hyp else 1.0
    return _levenshtein(ref, hyp) / len(ref)


def word_error_rate(reference: str, hypothesis: str) -> float:
    """Compute Word Error Rate (WER = word_edit_distance / len(reference_words))."""
    ref_w = (reference or "").split()
    hyp_w = (hypothesis or "").split()
    if not ref_w:
        return 0.0 if not hyp_w else 1.0
    return _levenshtein(ref_w, hyp_w) / len(ref_w)


def text_recognition_accuracy(reference: str, hypothesis: str) -> float:
    """Bounded character-level recognition accuracy ``max(0.0, 1.0 - CER)``."""
    return max(0.0, 1.0 - character_error_rate(reference, hypothesis))


def bbox_localization_metrics(gt_box: list[float], pred_box: list[float]) -> dict[str, float]:
    """Compute IoU, center L2 distance, and max corner L2 error between two [x1,y1,x2,y2] boxes."""
    ax1, ay1, ax2, ay2 = (float(v) for v in gt_box)
    bx1, by1, bx2, by2 = (float(v) for v in pred_box)
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    iou = inter / union if union > 0 else 0.0
    acx, acy = (ax1 + ax2) / 2.0, (ay1 + ay2) / 2.0
    bcx, bcy = (bx1 + bx2) / 2.0, (by1 + by2) / 2.0
    center_err = math.hypot(acx - bcx, acy - bcy)
    corner_errs = [
        math.hypot(ax1 - bx1, ay1 - by1),
        math.hypot(ax2 - bx2, ay1 - by1),
        math.hypot(ax2 - bx2, ay2 - by2),
        math.hypot(ax1 - bx1, ay2 - by2),
    ]
    return {
        "iou": round(iou, 6),
        "center_error_px": round(center_err, 4),
        "max_corner_error_px": round(max(corner_errs), 4),
    }


def evaluate_boq_prediction(
    annotation: dict[str, Any],
    prediction: dict[str, Any],
    *,
    runtime_seconds: float | None = None,
    allow_synthetic: bool = False,
) -> dict[str, Any]:
    """Evaluate a router common-schema prediction against a reviewed annotation.

    Refuses to compute real-world accuracy metrics for non-genuine or unreviewed
    annotations unless ``allow_synthetic=True`` is explicitly requested.
    """
    val = validate_annotation(annotation)
    if not val["valid"]:
        raise ValueError(f"Invalid annotation: {val['errors']}")

    is_genuine_reviewed = (
        annotation["document_origin"] == "genuine_scan"
        and annotation["review_status"] == "reviewed"
    )
    if not is_genuine_reviewed and not allow_synthetic:
        raise ValueError(
            "Refusing to compute real-world accuracy metrics on non-genuine or unreviewed data "
            f"(origin={annotation['document_origin']!r}, review_status={annotation['review_status']!r})."
        )

    gt_items = annotation["items"]
    pred_items = prediction.get("items") or []

    gt_by_code = {
        str(it["item_code"]["normalized_value"]): it
        for it in gt_items
        if isinstance(it.get("item_code"), dict) and it["item_code"].get("normalized_value") is not None
    }
    pred_by_code = {str(it["item"]): it for it in pred_items if it.get("item") is not None}

    tp = len(set(gt_by_code) & set(pred_by_code))
    fp = len(set(pred_by_code) - set(gt_by_code))
    fn = len(set(gt_by_code) - set(pred_by_code))
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0

    field_exact = {"description": 0, "grade": 0, "unit": 0, "quantity": 0, "rate": 0, "amount": 0}
    field_total = {k: 0 for k in field_exact}
    cers: list[float] = []
    wers: list[float] = []
    text_accs: list[float] = []
    ious: list[float] = []
    center_errs: list[float] = []

    for code, git in gt_by_code.items():
        pit = pred_by_code.get(code)
        for f in field_exact:
            gf = git.get(f)
            if gf is None:
                continue
            field_total[f] += 1
            if pit is None:
                continue
            gv = gf.get("normalized_value")
            pv = pit.get(f)
            if f in NUMERIC_ITEM_FIELDS:
                gd = _parse_decimal(gv)
                pd = _parse_decimal(pv)
                if gd is None and pd is None:
                    field_exact[f] += 1
                elif gd is not None and pd is not None and gd == pd:
                    field_exact[f] += 1
            else:
                if (gv or None) == (pv or None):
                    field_exact[f] += 1
                if gv is not None:
                    cers.append(character_error_rate(str(gv), str(pv or "")))
                    wers.append(word_error_rate(str(gv), str(pv or "")))
                    text_accs.append(text_recognition_accuracy(str(gv), str(pv or "")))
            gbox = gf.get("bbox")
            pprov = (pit.get("provenance") or {}).get(f) or {}
            pbox = pprov.get("bbox")
            if isinstance(gbox, list) and len(gbox) == 4 and isinstance(pbox, list) and len(pbox) == 4:
                bm = bbox_localization_metrics(gbox, pbox)
                ious.append(bm["iou"])
                center_errs.append(bm["center_error_px"])

    pred_sum = prediction.get("summary") or {}
    gt_sum = annotation.get("summary") or {}
    sum_matches: dict[str, bool | None] = {}
    for sf in SUMMARY_NUMERIC_FIELDS:
        gf = gt_sum.get(sf)
        if not isinstance(gf, dict) or gf.get("normalized_value") is None:
            sum_matches[sf] = None
            continue
        gd = _parse_decimal(gf["normalized_value"])
        pd = _parse_decimal(pred_sum.get(sf))
        sum_matches[sf] = (gd == pd) if (gd is not None and pd is not None) else False

    pages = max(int(annotation["page_count"]), 1)
    return {
        "document_id": annotation["document_id"],
        "document_origin": annotation["document_origin"],
        "item_extraction": {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
        },
        "field_exact_match": {
            f: {"exact": field_exact[f], "total": field_total[f]} for f in field_exact
        },
        "text_metrics": {
            "mean_cer": round(sum(cers) / len(cers), 6) if cers else None,
            "mean_wer": round(sum(wers) / len(wers), 6) if wers else None,
            "mean_text_accuracy": round(sum(text_accs) / len(text_accs), 6) if text_accs else None,
        },
        "bbox_metrics": {
            "compared_boxes": len(ious),
            "mean_iou": round(sum(ious) / len(ious), 6) if ious else None,
            "mean_center_error_px": round(sum(center_errs) / len(center_errs), 4) if center_errs else None,
        },
        "financial_reconciliation": sum_matches,
        "runtime_seconds_per_page": (
            round(runtime_seconds / pages, 3) if runtime_seconds is not None else None
        ),
    }
