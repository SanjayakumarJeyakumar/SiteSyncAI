# Document Classification Evaluation Dataset (`datasets/doc_classification/`)

Isolated workspace for evaluating SiteSyncAI's page-level construction document classifiers (**Phase 7C deterministic rules** and **Phase 7F.3 safe hybrid rules + local Qwen3-VL**).

> **Current status: `0` genuine labelled construction documents present (`0` genuine pages).**
> Do **not** copy synthetic software test fixtures into `raw/` or `sanitized/`, and never label synthetic fixtures as `genuine_digital` or `genuine_scan`.

## Directory Layout
- `raw/` — **git-ignored.** Original authorized PDFs (never commit).
- `sanitized/` — **git-ignored.** Redacted copies cleared for local evaluation.
- `annotations/` — reviewed per-page annotation JSON files conforming to [annotation_schema.json](annotation_schema.json).
- `splits/` — deterministic **document-ID-grouped** splits (`dev.json`, `val.json`, `test.json`).
- `reports/` — evaluation & comparison JSON reports.
- [manifest.template.json](manifest.template.json) — intake metadata template (including `sha256` for duplicate detection).

---

## Category Definitions & Annotation Guidelines

| Category | Definition |
|---|---|
| `BOQ` | Bill of quantities with item descriptions, units, quantities, rates, and amounts. |
| `INVOICE` | Commercial invoice requesting payment for supplied goods or services (invoice no, supplier/vendor, GST/tax, total due). |
| `PAYMENT_CERTIFICATE` | Interim payment certificate, RA bill, certified payment amount, contractor valuation, retention, or advance recovery. |
| `QUOTATION` | Proposed prices, estimated costs, validity period, commercial offers, or bids. |
| `ARCHITECTURAL` | Floor plans, elevations, sections, room layouts, door/window/finish schedules, architectural title blocks (`A-`/`AR-`). |
| `STRUCTURAL` | Structural plans, foundations, footings, columns, beams, slabs, reinforcement/BBS details (`S-`/`ST-`). |
| `MEP` | Mechanical, electrical, plumbing, HVAC, lighting, cable/pipe layouts, single-line diagrams (`M-`/`E-`/`P-`/`MEP-`). |
| `SPECIFICATION` | Technical specifications, material/workmanship requirements, standards (`IS`/`ASTM`/`BS EN`), testing/acceptance criteria. |
| `UNKNOWN` | **Insufficient classification evidence** (e.g., cover pages, blank pages, unrelated HR/correspondence pages). |
| `NEEDS_REVIEW` *(system outcome / human review flag)* | **Ambiguous or conflicting evidence** where a decision cannot safely be automated. Do **not** use `NEEDS_REVIEW` as `true_category`; mark `review_status: "ambiguous"` with explanatory `annotation_notes` for second-reviewer resolution. |

`UNKNOWN` (insufficient evidence) and `NEEDS_REVIEW` (ambiguous/conflicting — cannot safely automate) are conceptually distinct. Never silently force difficult pages into one of the eight target categories.

---

## Real-World Construction PDF Collection Procedure

1. **Obtain explicit permission** — verify written authorization or compatible public license; never download copyrighted/confidential tender PDFs blindly.
2. **Sanitize confidential information** — redact client names, addresses, bank details, tax/GST IDs, PII, and signatures before placing copies in `sanitized/`.
3. **Keep originals outside Git** — store untouched originals only in git-ignored `raw/` and record SHA-256 checksums in `manifest.json`.
4. **Assign stable identifiers** — assign unique `document_id` (e.g., `SITE_A_TENDER_001`) and `page_id` (`SITE_A_TENDER_001:p001`). Never rely on filenames alone; run `detect_duplicate_document_hashes()` to flag duplicate PDFs for manual review.
5. **Annotate manually per page** — record `dataset_version`, `document_id`, `page_number`, `origin`, `true_category`, `review_status`, `annotation_notes`, optional `evidence`, anonymized `reviewer_id`, and `annotated_at`. **Never** copy classifier or VLM predictions as ground truth.
6. **Resolve ambiguous pages** — mark uncertain pages `review_status: "ambiguous"` and require a second reviewer before promoting to `"reviewed"`.
7. **Build document-level splits** — split **strictly by `document_id`** using `split_by_document_id(..., seed=42)`. All pages of a PDF (even a 100-page bundle) stay in the same split (`dev`, `val`, or `test`).
8. **Record provenance & reviewer metadata** — keep `manifest.json` updated with source, permission, sanitization, SHA-256, and reviewer IDs.
9. **Keep real data strictly local** — never send construction PDFs or extracted text to external cloud APIs or print confidential text in logs.
10. **Generate evaluation reports** — compare **Rule-only (7C)**, **Safe Hybrid (7C + 7F.3/7F.4 with `accept_vlm_on_rule_unknown=False`)**, and optional **experimental VLM-only diagnostic** on the exact same pages and splits.

---

## Reproducibility Commands

Run from the repository root using `.venv\Scripts\python.exe`:

```powershell
# 1) Create deterministic document-grouped splits (default 60% dev / 20% val / 20% test)
.venv\Scripts\python.exe -c "from tests.doc_classification_eval import split_by_document_id; print(split_by_document_id(['DOC1','DOC2','DOC3','DOC4','DOC5'], seed=42))"

# 2) Check manifest for suspected duplicate PDFs via SHA-256 (never deletes files)
.venv\Scripts\python.exe -c "import json; from tests.doc_classification_eval import detect_duplicate_document_hashes; print(detect_duplicate_document_hashes(json.load(open('datasets/doc_classification/manifest.json'))['documents']))"

# 3) Evaluate unchanged Phase 7C classifier on genuine reviewed annotations
.venv\Scripts\python.exe tests\doc_classification_eval.py --annotations datasets\doc_classification\annotations --split datasets\doc_classification\splits\test.json --output datasets\doc_classification\reports\test_eval.json
```

*(Never pass `--allow-synthetic` when generating real-world benchmark reports, and never tune thresholds on the held-out `test` split.)*
