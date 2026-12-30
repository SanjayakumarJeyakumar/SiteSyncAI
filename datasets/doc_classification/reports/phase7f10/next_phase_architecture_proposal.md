# Next-Phase Architecture Proposal — Scanned Drawing & BOQ Hardening

> **Status:** Design proposal only (no code changes implemented).
> **Evidence Base:** Phase 7F.10.1 (`rules-v2.1.0` frozen) on `2022040838.pdf` (8 pp., A4 portrait scan, 150 DPI) and `ETH_8000044649_Drawings.pdf` (9 pp., large-format landscape scan, 72 DPI).

---

## 1. OCR Spatial Table Reconstruction (Fixes `2022040838` p01–p06 BOQ False Negatives)

### Problem
PaddleOCR emits scanned table cells as individual `text_blocks` with bounding boxes in reading order rather than horizontal table rows. As a result, single-line header checks (`ocr_header_lines`) see fragmented tokens (`"Quantity"`, `"Unit"`, `"Basic Rate"`, `"Amount"`) on separate lines and miss genuine BOQ schedules on all 6 table pages of `2022040838.pdf`.

### Architecture
Add a pure-Python, deterministic `reconstruct_ocr_table_bands(text_blocks, page_height_px)` helper inside `backend/services/document_processing/ocr_spatial_tables.py` (invoked during feature extraction, non-destructive to original `raw_text` and `text_blocks`).

### Input Data
- `text_blocks`: list of `{text, bbox: [x1, y1, x2, y2], confidence}` from PaddleOCR.
- `page_width_px`, `page_height_px` (or inferred canvas bounds if absent).

### Processing Steps
1. Normalize coordinates to `[0, 1]` by `(page_width_px, page_height_px)` and compute each box's height `h_i = y2_i - y1_i` and center `yc_i`.
2. Compute `median_box_height = median(h_i)` across non-empty blocks (zero hardcoded pixel thresholds; invariant to DPI and page size).
3. Group blocks into horizontal bands where `abs(yc_i - band.anchor_y) <= max(1.35 * median_box_height, 0.8 * h_i)` using a stable anchor (no chain drift).
4. Sort each band left-to-right by `x1_i`.
5. Optionally merge two adjacent header bands when they share vertical alignment/multi-line headers (e.g., `"Rate"` / `"including"` / `"GST"`).
6. Score each band against BOQ column concepts and check for aligned column x-centers across the following `>= 2` data rows (quantity/unit/rate/amount numeric alignment).
7. Emit structured `reconstructed_tables` / `ocr_header_bands` with full source `bbox` provenance.

### Expected Output
```json
{
  "band_index": 1,
  "anchor_y_norm": 0.365,
  "median_box_height_norm": 0.0135,
  "joined_header": "Sl. | Items | Quantity | Unit | Basic Rate | GST in % | Rate including GST | Amount (Rs.)",
  "detected_concepts": ["amount", "quantity", "rate", "unit"],
  "column_x_centers_norm": [0.16, 0.35, 0.55, 0.62, 0.68, 0.73, 0.79, 0.86],
  "aligned_data_rows": 12
}
```

### Tests
- Multi-line header grouping across 150 DPI, 200 DPI, and 300 DPI versions of the same page (invariance check).
- `2022040838` p01–p06 recover `>= 3` BOQ header concepts each.
- Non-table prose paragraphs and multi-column contract clauses do NOT form aligned BOQ tables.
- Skewed/rotated box fallback does not panic or chain-drift.

### Failure Cases
- Severely degraded OCR (`p06`: `"Basis Rate"`, `"U'nít"`) may require cautious fuzzy concept matching bounded to edit distance 1 on known header tokens.
- Tightly packed double-line descriptions can slightly pull band anchors if anchor updating is not frozen.
- Borderless multi-column prose could mimic horizontal bands unless corroborated by column x-alignment and numeric data rows.

### Performance Implications
- O(n log n) pure Python over ~100–300 text blocks per page (< 1 ms/page). Zero additional OCR or ML cost.

---

## 2. Engineering Drawing Visual Recognition (Fixes `2022040838` p07 & Scanned Portrait Drawings)

### Problem
Text-only rules abstain (`UNKNOWN`) on genuine scanned drawings that lack `DWG NO:` / `SCALE` text or landscape orientation (e.g., `2022040838` p07: `"FRONT ELEVATION"`, `"SIDE ELEVATION"`, `"PLAN"`, `"Soak pit"`, `"W.C."`, `"Bath"`, portrait A4, `vectors=0` because it is a raster scan).

### Architecture
Two-tier opt-in visual evidence signal attached as a separate `visual_drawing_signals` channel (never mutating deterministic text channels):
1. **Lightweight OpenCV line/layout probe** (CPU, fast, deterministic) inside the OCR runner to measure:
   - Long orthogonal line density and border frame detection.
   - Enclosed room/box contour ratio vs dense text-line density.
   - Sparse-text spatial dispersion (drawing labels are scattered; prose/tables form aligned paragraphs/grids).
   - Corner title-block frame candidate detection.
2. **Optional local VLM escalation** (existing Phase 7F.3/7F.4 Ollama adapter, **only** on `UNKNOWN` / `NEEDS_REVIEW` pages with visual drawing cues, keeping `HybridFusionPolicy.accept_vlm_on_rule_unknown = False` until separately evaluated on manually labeled ground truth).

### Input Data
- Rasterized page image (already rendered during PaddleOCR extraction).
- Existing `text_blocks` bounding boxes for text-dispersion metrics.

### Processing Steps
1. Compute deterministic visual geometry features (orthogonal line count, border frame flag, text area ratio, sparse label entropy, horizontal/vertical projection uniformity).
2. Gate drawing visual corroboration on a combination of structural linework + sparse non-tabular text + drawing semantic cues (`elevation`, `plan`, `section`, `footing`, `reinforcement`, room tags).
3. Emit `visual_drawing_signals` with explicit numeric values and confidence-free `raw_score` semantics.

### Expected Output
```json
{
  "has_outer_border_frame": true,
  "orthogonal_line_count": 142,
  "text_area_ratio": 0.08,
  "sparse_label_dispersion": 0.74,
  "is_tabular_grid": false,
  "visual_drawing_candidate": true
}
```

### Tests
- `2022040838` p07 (`PLAN` / `FRONT ELEVATION` / `SIDE ELEVATION`) produces `visual_drawing_candidate=true`.
- `2022040838` p01–p06 (dense tabular BOQ pages) produce `is_tabular_grid=true`, `visual_drawing_candidate=false`.
- `pdf_1_tender` p16 & `tezpur_bid` p48 (contract prose) produce `visual_drawing_candidate=false`.
- Blank / noise-only scans produce `visual_drawing_candidate=false`.

### Failure Cases
- Dense bordered tables on portrait scans have high orthogonal line count — must be separated via text-area ratio and regular grid periodicity.
- Hand-drawn sketches or heavily skewed/low-contrast scans can drop Hough line counts.

### Performance Implications
- OpenCV line/projection probe adds ~50–150 ms/page on CPU (reuses already-decoded raster image). Zero VRAM required.

---

## 3. BOQ-vs-Reinforcement Annotation Separation (Fixes `2022040838` p08 False Positive)

### Problem
On `2022040838` p08 (structural reinforcement detail drawing), `_OCR_ITEM_ROW_RE` matched 4 rebar callouts (`"2 nos 16 mm dia cranked Bar"`, `"2 nos 12 mm dia Bar"` ×2, `"12 OT @ 150 C/C"`) as `ocr_boq_repeated_item_rows`, falsely classifying a structural detail drawing as **`BOQ` (`6.5`, `auto`, `BOQ_SCHEDULE`)**.

### Architecture
Replace naive regex-only item-row matching with a two-part **BOQ Row vs Engineering Callout Classifier** inside `page_classifier.py` (or helper `boq_row_discriminator.py`) — **without** globally banning `"nos"` or digits (since real BOQ rows legitimately use `"nos"`, `"each"`, and numbers).

### Input Data
- Candidate OCR text line (and, when available, its spatial band neighbors and column x-positions).

### Processing Steps
1. **Check reinforcement/drawing-callout grammar** (negative feature for BOQ row, positive feature for `STRUCTURAL` context):
   - Bar diameter / spacing patterns: `\b\d+\s*mm\s*dia\b`, `\b\d+\s*(?:mm|ot|t)?\s*@\s*\d+\s*(?:c/?c|mm)\b`, `\b(?:cranked|straight|main|distribution|bent[- ]?up)\s+bar\b`, `\bstirrups?\b`, `\bboth\s*ways\b`.
2. **Require BOQ numeric-column evidence** for `ocr_boq_repeated_item_rows`:
   - Line/band must carry at least 2 independent quantity/rate/amount numeric values (or spatial alignment with a reconstructed BOQ header band), NOT a single leading bar count + bar diameter (`"2 nos 16 mm"`).
   - Bar-diameter tokens (`12 mm`, `16 mm`, `6 mm`) must NOT count as BOQ quantity/rate/amount columns.
3. Preserve `"nos"` as a valid BOQ unit token whenever the row is NOT a rebar callout and satisfies spatial/numeric alignment (e.g., `"4.02 | Supply of PVC door | nos | 8 | 2000.00 | 16000.00"`).

### Expected Output
- Per-candidate classification: `"boq_item_row"` | `"rebar_callout"` | `"ambiguous"`.
- Auditable rule match recorded in `evidence_channels_summary`.

### Tests
- `2022040838` p08 callouts (`"2 nos 16 mm dia cranked Bar"`, `"2 nos 12 mm dia Bar"`, `"12 OT @ 150 C/C"`) classify as `rebar_callout` → **NOT** `BOQ`.
- Genuine BOQ OCR row with `"nos"` (e.g., `"5 | Supply of wash basin | nos | 4 | 1500.00 | 6000.00"`) classifies as `boq_item_row` → **still `BOQ`**.
- Mixed BBS (Bar Bending Schedule) table with actual columns (`Shape | Dia | Length | Qty | Weight`) is handled distinctly without regressing structural drawing rules.

### Failure Cases
- A genuine **BOQ line item** describing RCC work may say `"Providing and laying RCC with 2 nos 12 mm dia bar ... cum | 12.50 | 4500.00 | 56250.00"`. Because it ALSO has aligned quantity/rate/amount columns, the discriminator must treat rebar terms inside a full commercial row as description text, NOT discard the row when commercial columns are present!

### Performance Implications
- Pure compiled regex + token checks (< 0.2 ms/page). Zero external dependencies.
