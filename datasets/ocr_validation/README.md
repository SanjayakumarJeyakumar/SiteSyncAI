# OCR Validation Dataset (`datasets/ocr_validation/`)

Isolated workspace prepared for **genuine scanned construction BOQ** validation (Lesson 5.5).

> **Current status: 0 genuine scanned documents present.**
> Do **not** copy synthetic rasterized fixtures from `tests/ocr_samples/synthetic_scanned_boq/` into `raw/` or `sanitized/`, and never label synthetic fixtures as `genuine_scan`.

## Directory Layout
- `raw/` — **git-ignored.** Unmodified original authorized scans (restrict local access; never commit).
- `sanitized/` — **git-ignored.** Redacted/anonymized copies cleared for local evaluation.
- `annotations/` — reviewed ground-truth JSON files conforming to [annotation_schema.json](annotation_schema.json).
- `splits/` — deterministic document-ID split files (e.g., `pilot.json`, `dev.json`, `test.json`).
- `reports/` — evaluation JSON/markdown reports produced from genuine reviewed documents.
- [manifest.template.json](manifest.template.json) — intake metadata template (copy to `manifest.json` once authorized scans arrive).
- [annotation_schema.json](annotation_schema.json) — Draft 2020-12 JSON Schema (unchanged).

---

## Genuine BOQ Intake Checklist

Record every item below in `manifest.json` before evaluating any document:

- [ ] **1. Document source** — authorized origin, supplier, or public repository reference.
- [ ] **2. Permission to use** — confirm explicit written permission or compatible public license (`approved` / `public_license`). Do **not** process `pending` or `restricted` files.
- [ ] **3. Confidentiality status** — classify sensitivity (client PII, commercial pricing, contract IDs, signatures).
- [ ] **4. Redaction requirements** — list fields to mask (names, addresses, phone/email, bank details, tax/GST IDs, logos, signatures, stamps with PII).
- [ ] **5. Original document preservation** — store the untouched original in `raw/` and record its SHA-256 checksum.
- [ ] **6. Sanitized copy verification** — save the redacted copy in `sanitized/`, visually inspect **every** page to confirm zero leaked PII, and ensure no table numbers or headers were altered.
- [ ] **7. Page count** — verify total pages match the original (`>= 1`).
- [ ] **8. Scan resolution** — record DPI if known (note: the router renders PDFs at 300 DPI).
- [ ] **9. Rotation / skew** — note visible skew angle or orientation issues per page.
- [ ] **10. Scan quality** — classify as `clean`, `moderate`, `low_quality`, or `severe_degradation` (note shadows, folds, bleed-through, stamps over text, handwriting).
- [ ] **11. Ground-truth annotation status** — track `none` → `draft` → `reviewed` (only `reviewed` genuine scans are eligible for real-world metrics).

---

## Manual Annotation Workflow

All annotations must conform to the existing [annotation_schema.json](annotation_schema.json) (`schema_version: "1.0.0"`).

1. **Inspect each sanitized PDF page** — record `page_number`, `width_px`, `height_px`, `dpi`, `rotation_deg`, and `scan_quality` in `pages[]`.
2. **Record original text verbatim** — enter exact printed characters (including `₹`, commas, punctuation, typos) in `original_text`.
3. **Record normalized values separately** — enter cleaned canonical values in `normalized_value` (decimal strings without currency symbols or thousands separators for numeric fields, or `null` if missing/illegible). Never overwrite `original_text`.
4. **Annotate item descriptions** — capture full multi-line wrapped descriptions as a single item field with its enclosing `[x1, y1, x2, y2]` bounding box (and optional 4-corner `polygon`).
5. **Annotate quantities and units** — preserve exact unit labels (`Cum`, `MT`, `Sqm`, etc.) and numeric precision.
6. **Annotate rates and amounts** — keep missing or non-numeric entries as `normalized_value: null`; do **not** substitute `0`.
7. **Annotate summary values** — populate `summary.subtotal`, `summary.gst_rate_pct`, `summary.gst_amount`, and `summary.grand_total` when present (otherwise `null`).
8. **Record bounding boxes** — use `[x1, y1, x2, y2]` pixel coordinates in the **original sanitized page coordinate frame** (matching `pages[].width_px × height_px`).
9. **Mark ambiguous or illegible fields** — set field-level `review_status` to `"ambiguous"` or `"illegible"` (and lower `annotation_confidence`), rather than guessing.
10. **Second-reviewer financial verification** — have a second reviewer independently verify every numeric field, line item `quantity × rate == amount`, and summary totals, then set `review_status: "reviewed"`.

Set `"document_origin": "genuine_scan"` **only** for real scanned documents.

---

## Evaluation Procedure (Once Genuine Reviewed Scans Exist)

Run from the repository root using `.venv\Scripts\python.exe`:

1. **Validate every annotation JSON first** (syntax, required fields, duplicates, page bounds, bboxes, Decimal math):
   ```powershell
   .venv\Scripts\python.exe -c "import json; from tests.ocr_validation_framework import load_annotation_json, validate_annotation; data, errs = load_annotation_json('datasets/ocr_validation/annotations/<DOC_ID>.json'); print(errs or validate_annotation(data))"
   ```
   Proceed only when `valid == True` and `errors == []`.

2. **Run the isolated OCR router on the sanitized PDF** (uses `.venv-paddleocr` per page with conditional deskewing):
   ```powershell
   .venv\Scripts\python.exe -c "import json, pathlib; from tests.document_extraction_router import route_and_extract_pdf; res = route_and_extract_pdf('datasets/ocr_validation/sanitized/<FILE>.pdf'); pathlib.Path('datasets/ocr_validation/reports/<DOC_ID>.prediction.json').write_text(json.dumps(res, indent=2), encoding='utf-8'); print(res['document']['extraction_status'], res['document']['outcome_code'], len(res['items']))"
   ```

3. **Compute genuine real-world metrics** (do **not** pass `allow_synthetic=True`):
   ```powershell
   .venv\Scripts\python.exe -c "import json, pathlib; from tests.ocr_validation_framework import load_annotation_json, evaluate_boq_prediction; ann, _ = load_annotation_json('datasets/ocr_validation/annotations/<DOC_ID>.json'); pred = json.loads(pathlib.Path('datasets/ocr_validation/reports/<DOC_ID>.prediction.json').read_text(encoding='utf-8')); report = evaluate_boq_prediction(ann, pred, runtime_seconds=pred['document'].get('duration_seconds')); pathlib.Path('datasets/ocr_validation/reports/<DOC_ID>.eval.json').write_text(json.dumps(report, indent=2), encoding='utf-8'); print(json.dumps(report, indent=2))"
   ```

### Metrics Reported by `evaluate_boq_prediction()`
- **CER** (`text_metrics.mean_cer`) and **Text Recognition Accuracy** (`max(0, 1 - CER)`).
- **WER** (`text_metrics.mean_wer`).
- **Field exact-match accuracy** (`field_exact_match.{description,grade,unit,quantity,rate,amount}`).
- **Item extraction precision, recall, and F1** (`item_extraction`).
- **Bounding-box IoU & center error** (`bbox_metrics.mean_iou`, `mean_center_error_px`).
- **Financial reconciliation** (`financial_reconciliation.{subtotal,gst_rate_pct,gst_amount,grand_total}`).
- **Runtime per page** (`runtime_seconds_per_page`).

### Anti-Contamination Safeguard
`evaluate_boq_prediction()` **refuses** (raises `ValueError`) unless `document_origin == "genuine_scan"` **and** `review_status == "reviewed"`. Never pass `allow_synthetic=True` when generating real-world benchmark reports.
