# Docling Lesson 2 — Generalization Testing Report

**Environment:** `.venv-docling` (`docling 2.159.2`, `PdfPipelineOptions(do_ocr=False)`).
**OCR performed?** **No** (`do_ocr=False` — embedded PDF text extraction + layout detection + TableFormer only).

## 1. Execution Summary
| Doc | Pages | Duration | Status | Tables Detected | Table Shapes |
|---|---:|---:|---|---:|---|
| **DOC_A** (`doc_a_different_layout.pdf`) | 1 | `5.017 s` | `ConversionStatus.SUCCESS` | 1 | `6×7` (p1, `has_bbox=True`) |
| **DOC_B** (`doc_b_complex_descriptions.pdf`) | 1 | `1.563 s` | `ConversionStatus.SUCCESS` | 1 | `6×7` (p1, `has_bbox=True`) |
| **DOC_C** (`doc_c_multipage_boq.pdf`) | 2 | `2.164 s` | `ConversionStatus.SUCCESS` | 2 | `4×7` (p1, `has_bbox=True`), `4×7` (p2, `has_bbox=True`) |

## 2. Exact Field-Level Metrics (Match / Denominator)
| Metric | DOC_A | DOC_B | DOC_C | Overall |
|---|---:|---:|---:|---:|
| **Items detected** | `5/5` | `5/5` | `6/6` | **`16/16`** |
| `item` | `5/5` | `5/5` | `6/6` | **`16/16`** |
| `description` | `5/5` | `5/5` | `6/6` | **`16/16`** |
| `grade` | `5/5` | `5/5` | `6/6` | **`16/16`** |
| `unit` | `5/5` | `5/5` | `6/6` | **`16/16`** |
| `quantity` | `5/5` | `5/5` | `6/6` | **`16/16`** |
| `rate` | `5/5` | `5/5` | `6/6` | **`16/16`** |
| `amount` | `5/5` | `5/5` | `6/6` | **`16/16`** |
| **Summary (inside `doc.tables`)** | `n/a` | `n/a` | `0/4` | **`0/4`** |

## 3. Financial Validation (`Decimal`)
- All **16/16** item rows passed `quantity * unit_rate == amount` (verified strictly in `Decimal`, tolerance `0.01`; details in `generalization_summary.json`).
- **DOC_C summary values:** Exact text was extracted in reading order under `doc.texts`:
  `['Commercial Summary', 'Subtotal', '1,410,000.00', 'GST (12%)', '169,200.00', 'Grand Total', '1,579,200.00']`,
  **but Docling did NOT classify this borderless summary block as a table**, so table-only summary parsing returned `0/4` (`None`).

## 4. Key Engineering Findings
1. **Huge win over PaddleOCR on flat digital PDFs:** `16/16` items & every single field matched (`DOC_A` different headers, `DOC_B` wrapped descriptions + missing grades, `DOC_C` `"PEI 4"` space preserved, `8.74 s` total vs ~`190 s` CPU OCR).
2. **Multi-page tables are NOT automatically merged:** `DOC_C` emitted two separate `4×7` tables (one per page with repeated header). Downstream ingestion must stitch tables across pages with matching column schemas.
3. **Borderless key-value summaries can fall into `doc.texts`:** Always pair table extraction with a fallback key-value text/geometry parser (and `Decimal` financial reconciliation!).
4. **Provenance is available:** Every detected table carries `prov` page number and bounding-box metadata (`has_bbox: True`).

## 5. Artifacts Saved
- `DOC_A.md`, `DOC_A.json`
- `DOC_B.md`, `DOC_B.json`
- `DOC_C.md`, `DOC_C.json`
- `generalization_summary.json`
- `generalization_report.md`
