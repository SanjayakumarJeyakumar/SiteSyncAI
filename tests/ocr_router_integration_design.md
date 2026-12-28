# Lesson 5.1 — OCR Router Integration Architecture Design

> **Status:** Design / Audit only. No Python source files, backend, frontend, Docling, or environments were modified.
> **Scope:** Controlled prototype integration under `tests/` of the Lesson 4.2 validated conditional Hough deskewing module (`tests/deskew_validation.py`) and per-page PaddleOCR subprocess lifecycle into `tests/document_extraction_router.py`. Does **not** authorize backend production integration or claim real-world scan robustness.

---

## 1. Existing Architecture & Investigation Summary

| Concern | Current Behavior (Verified from Source) |
|---|---|
| **Orchestrator** | `tests/document_extraction_router.py` running in `.venv\Scripts\python.exe`. |
| **Digital-PDF flow** | `classify_pdf()` inspects every page with PyMuPDF (`char_count`, `image_coverage`) → if all active pages are `digital`, spawns **one** `.venv-docling\Scripts\python.exe` subprocess running inline `_DOCLING_WORKER_CODE` (`PdfPipelineOptions(do_ocr=False)`) + `tests.docling_boq_normalizer.normalize_docling_boq()` → writes `result.json` → `map_to_common_schema()`. |
| **Scanned-PDF flow** | If all active pages are `scanned`, spawns **one** `.venv-paddleocr\Scripts\python.exe` subprocess running inline `_PADDLE_WORKER_CODE` (renders all pages at 300 DPI PNG via PyMuPDF, initializes **one warm** `PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)`, calls `ocr.predict()` in a loop, passes all pages to `tests.boq_ocr_parser.parse_boq_document()`) → writes `result.json` → `map_to_common_schema()`. |
| **Page rendering** | Inside `_PADDLE_WORKER_CODE` via `pymupdf.Matrix(300 / 72, 300 / 72)`, `alpha=False`, saved as temporary PNG per page inside `tempfile.TemporaryDirectory()`. |
| **OCR invocation** | Single warm `PaddleOCR` instance per **document** (NOT per page). No deskewing is performed prior to OCR. |
| **Subprocess management** | `subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_seconds, check=False)` with explicit executable path lists (no `shell=True`) and inline `-c` Python strings; JSON IPC via temp file. |
| **Page-level error handling** | None for scanned PDFs: if any single page fails or times out inside `_PADDLE_WORKER_CODE`, the entire document fails with `SUBPROCESS_FAILED` or `SUBPROCESS_TIMEOUT` and loses all other pages. |
| **Bounding boxes & confidence** | `boq_ocr_parser.py` preserves `[x1, y1, x2, y2]` (`rec_boxes`), per-region `confidence`, `average_ocr_confidence`, `heuristic_flags`, and multi-region lists for wrapped descriptions. However, `map_to_common_schema()` currently keeps **only `entry[0]`** (`bbox`, `source_ref`, `source_page`, `row_index`) and **drops** `average_ocr_confidence`, per-region `confidence`, `heuristic_flags`, extra bboxes on wrapped fields, and `summary.provenance`. |
| **Known runtime risk** | Lesson 4.2 (`B_warm_varying_shape`) proved that reusing a single warm `PaddleOCR` CPU predictor (`MKLDNN` ON) across varying image dimensions crashes with `RuntimeError: Unknown exception` (`1/4` succeeded, `3/4` failed, `peak_rss = 2633.3 MB`). Disabling `MKLDNN` fixes crashes but is **2.25× slower** (`518.4s` vs `230.0s`). |
| **Existing consumers** | Zero references in `backend/` or `frontend/`. Only consumers in repo: `tests/test_document_extraction_router.py` and `tests/run_stage2d_validation.py`. (`tests/deskew_validation.py` is currently imported only by Lesson 4.1/4.2 scripts and `tests/test_deskew_validation.py`.) |

---

## 2. Proposed Architecture

Keep **Docling** unchanged (one subprocess per digital document).
Change the **scanned/PaddleOCR path** to:
1. Render pages in the `.venv` orchestrator (or a lightweight step) using PyMuPDF at 300 DPI into a `tempfile.TemporaryDirectory()`.
2. Spawn **one fresh `.venv-paddleocr\Scripts\python.exe` subprocess per page** (MKLDNN ON — avoiding the warm multi-shape crash while staying 2.25× faster than `enable_mkldnn=False`).
3. Inside each per-page worker:
   - Load rendered page PNG via OpenCV.
   - Optionally call `tests.deskew_validation.apply_deskew(..., threshold_deg=0.5, max_correction_deg=12.0, max_weighted_mad_deg=0.45, expand_canvas=True)` (configurable via parameter `enable_deskew: bool = True`).
   - Save deskewed image (only if `applied=True`, otherwise pass original PNG) to temp file.
   - Run `PaddleOCR(lang="en", device="cpu", use_doc_unwarping=False)`.
   - Write per-page JSON containing `rec_texts`, `rec_boxes`, `rec_polys` (if present), `rec_scores`, `deskew` metadata (including `transform_matrix_2x3`, `inverse_matrix_2x3`, `original_shape`, `output_shape`, `weighted_mad_deg`, `applied`, `reason`), and worker timing/metadata.
4. Aggregate all succeeded page payloads in the `.venv` orchestrator and invoke `parse_boq_document(pages, source_file=path.name)` in `.venv` (pure stdlib — zero PaddleOCR import in `.venv`!).
5. Map to the **backward-compatible extended common JSON schema** via `map_to_common_schema()`.

```mermaid
flowchart TD
    A["PDF Input"] --> B["classify_pdf() in .venv (PyMuPDF)"]
    B -->|EMPTY_DOCUMENT / UNSUPPORTED_MIXED_DOCUMENT| Z["Structured Response (no worker)"]
    B -->|docling| D[".venv-docling subprocess (1 per doc, do_ocr=False)"]
    D --> M["map_to_common_schema()"]
    B -->|paddleocr| R["Render pages @ 300 DPI PNG (.venv temp dir)"]
    R --> P1["Page 1: fresh .venv-paddleocr subprocess<br/>deskew (MAD gate) -> OCR -> page_1.json"]
    R --> Pn["Page N: fresh .venv-paddleocr subprocess<br/>deskew (MAD gate) -> OCR -> page_n.json"]
    P1 --> AGG["Aggregate pages + record page-level failures (.venv)"]
    Pn --> AGG
    AGG --> PARSE["parse_boq_document() in .venv (pure Python)"]
    PARSE --> M
    M --> OUT["Common JSON Output (backward-compatible)"]
```

---

## 3. Data Flow (Scanned Path)

1. `route_and_extract_pdf(pdf_path, ..., enable_deskew=True, page_timeout_seconds=180)` validates file existence, size, and `classify_pdf()`.
2. For `route == "paddleocr"`, `.venv` opens `pdf_path`, iterates pages `1..N`, writes `page_{idx}.png` at 300 DPI inside `TemporaryDirectory`.
3. For each page `idx`:
   - Runs `[paddle_python, "-c", _PADDLE_PAGE_WORKER_CODE, repo_root, page_png, page_out_json, str(int(enable_deskew))]` with `timeout=page_timeout_seconds`.
   - Validates return code, file existence, and JSON dict shape.
   - Records `page_status` (`ok` | `failed` | `timeout`), `deskew` metadata, and raw OCR `result` (`res`).
4. Calls `parse_boq_document(valid_pages, source_file=path.name)` in `.venv` (reuses `active_columns` across pages identically to today).
5. Attaches per-page `deskew` metadata and maps `items`, `summary`, `validation`, and optional backward-compatible fields (`confidence`, `flags`, `regions[]`, `deskew`, `page_results[]`).

---

## 4. Files to Change vs. Files to Remain Untouched

### Must Change (upon future approval — NOT in Lesson 5.1)
- `tests/document_extraction_router.py` — per-page PaddleOCR worker, optional `enable_deskew` flag, per-page error aggregation, backward-compatible schema extensions.
- `tests/test_document_extraction_router.py` — add tests for skewed scanned recovery, multi-orientation rejection (`high_angle_spread`), `enable_deskew=False` rollback switch, per-page timeout/failure handling, and backward-compatible schema keys.

### Must Remain Untouched
- `tests/boq_ocr_parser.py` and `tests/test_boq_ocr_parser.py` (already pure stdlib, zero changes required).
- `tests/docling_boq_normalizer.py` and `tests/test_docling_boq_normalizer.py`.
- `tests/deskew_validation.py` and `tests/test_deskew_validation.py` (already validated 9/9; optionally reuse directly as-is).
- All `backend/`, `frontend/`, BIM, progress, migrations, database, and virtual environments (`.venv`, `.venv-docling`, `.venv-paddleocr`).
- All existing sample PDFs and ground-truth JSON fixtures.

---

## 5. Subprocess Lifecycle

- **Docling (unchanged):** 1 subprocess per document using `.venv-docling\Scripts\python.exe`, `timeout=timeout_seconds`.
- **PaddleOCR (new):** 1 fresh subprocess **per page** using `.venv-paddleocr\Scripts\python.exe`, `MKLDNN` ON, sequential execution (avoids CPU oversubscription and RAM spikes from parallel CPU inference), `timeout=page_timeout_seconds`.
- **Startup cost:** ~`2.0–2.9s` per page (measured `9.429s` across 4 pages in Lesson 4.2 `C_fresh_per_page`).
- **Peak memory:** ~`1.3–1.4 GB` per page subprocess, fully reclaimed by OS on subprocess exit (no cross-page leak or static-shape crash).
- **Temp cleanup:** All rendered PNGs, deskewed PNGs, and JSON IPC files live inside `tempfile.TemporaryDirectory()` and are cleaned automatically.
- **No `shell=True`:** Explicit argument lists only; executables resolved relative to `REPO_ROOT`.

---

## 6. Coordinate Transformation Strategy

- When `deskew.applied == True` (`expand_canvas=True`):
  - OCR executes on the **deskewed** image; `boq_ocr_parser.py` continues to operate cleanly in the **deskewed** (axis-aligned) coordinate frame with zero parser changes.
  - Both `transform_matrix_2x3` (`original → deskewed`) and `inverse_matrix_2x3` (`deskewed → original`) are preserved in `classification.pages[i].deskew` (and/or `pages[i].deskew`).
  - Downstream UI/overlay consumers map any polygon/bbox back to the original skewed page using `map_polygon_to_original(corners, inverse_matrix_2x3)` (verified `522/522` valid, `0` OOB, max roundtrip error `0.002555 px`).
  - Store `polygon` (4 corners from `rec_polys` when available) alongside the axis-aligned `bbox` `[x1, y1, x2, y2]` so original skewed overlays remain tight and accurate.
- When `deskew.applied == False`:
  - `transform_matrix_2x3 = null`, `inverse_matrix_2x3 = null`; OCR runs directly on the original image pixels (zero interpolation blur, identical coordinate frame).

---

## 7. Backward-Compatible Schema Extension Proposal

Keep **every existing top-level and nested key unchanged** (`document`, `classification`, `items[]`, `summary`, `validation`, `error`). Add **optional, additive keys only**:

1. `items[].confidence`: `{"average_ocr_confidence": float | null}` (`paddleocr` only; `null` for `docling`).
2. `items[].flags`: `list[str]` (copies `heuristic_flags` / `validation_flags`).
3. `items[].provenance.<field>.regions`: `list[dict]` preserving **every** contributing region on wrapped/multi-line fields:
   - `source_page`, `source_text`, `bbox`, `polygon` (optional 4-corner list), `source_ref`, `confidence`, `flags`.
   - Top-level `provenance.<field>.bbox` remains unchanged (`entry[0]` or single cell bbox) so existing consumers do not break.
4. `classification.pages[i].deskew` (nullable object, populated on `paddleocr` pages):
   - `applied`, `reason`, `estimated_angle_deg`, `weighted_mad_deg`, `threshold_deg`, `max_correction_deg`, `max_weighted_mad_deg`, `original_shape`, `output_shape`, `transform_matrix_2x3`, `inverse_matrix_2x3`.
5. `validation.summary_provenance`: `dict` (preserves summary cell/row provenance from both engines).
6. `validation.page_results`: `list[dict]` (`page_number`, `status`, `error`, `duration_seconds`, `raw_region_count`) for explicit partial-success visibility.

*Compatibility check:* Existing assertions in `tests/test_document_extraction_router.py` read only `document.*`, `classification.route`, `items[].provenance.amount.{source_page, bbox}`, `validation.quantity_rate_check`, `validation.subtotal_check`, and `error.code` — all 100% preserved.

---

## 8. Error-Handling Strategy

| Failure Scenario | Expected Status | Behavior |
|---|---|---|
| Missing / corrupt / 0-byte PDF | `FAILED` / `EMPTY_DOCUMENT` | Unchanged structured error (`FILE_NOT_FOUND`, `CORRUPT_PDF`, `EMPTY_FILE`). |
| Missing `.venv-paddleocr` or `.venv-docling` | `FAILED` | Unchanged (`MISSING_PYTHON_ENV`). |
| Deskew failure / invalid image / excessive angle / high MAD spread | Page continues on **original** image | Logs `deskew.applied=false` with explicit `reason` (`high_angle_spread`, `exceeds_max_correction`, `deskew_error`); never crashes the page. |
| Single page subprocess crashes or times out on a multi-page PDF | `PARTIAL_SUCCESS` (if ≥1 other page succeeded) or `FAILED` (if all pages failed) | Failed page recorded in `validation.page_results[]` and `validation.warnings[]`; succeeded pages still parsed without fabricating missing items. |
| All pages succeed, 0 BOQ items extracted (e.g., low-quality scan) | `EMPTY_EXTRACTION` | Preserves warnings and `deskew` metadata. |
| Single-page noise image times out | `FAILED` | `error.code = "SUBPROCESS_TIMEOUT"` (matches current Stage 2D contract). |

---

## 9. Test Plan (for Future Implementation Task)

1. **Unit tests (fast, `.venv` + `.venv-paddleocr`):**
   - `tests.test_deskew_validation` (9/9 must stay green).
   - `tests.test_boq_ocr_parser` (9/9 must stay green).
   - Router unit tests with mocked subprocess output verifying `PARTIAL_SUCCESS`, `high_angle_spread` fallback, `enable_deskew=False`, and all new additive schema keys without breaking existing keys.
2. **Digital regression:**
   - `tests.test_document_extraction_router` (all 4 digital BOQ PDFs via `.venv-docling`, unchanged results).
3. **Scanned E2E tests (`.venv-paddleocr`, synthetic fixtures):**
   - `synthetic_boq_clean.pdf` → `applied=false`, `5/5`, `35/35`, all financial checks `true`.
   - `synthetic_boq_skewed.pdf` (`3.5°`) → `applied=true`, `5/5`, `35/35`, all financial checks `true`, inverse matrix recorded.
   - `synthetic_boq_missing_invalid_fields.pdf` → `4/4`, `null` preserved, `needs_review=["1.1","1.2","1.3"]`, `items[].flags` populated.
   - `synthetic_boq_low_quality.pdf` → `applied=false`, `EMPTY_EXTRACTION`, zero fabricated items.
   - `synthetic_blank_page.pdf` → `EMPTY_DOCUMENT`.
   - `synthetic_noise_unreadable.pdf` → `FAILED` (`SUBPROCESS_TIMEOUT`).
   - Synthetic 2-page mixed-skew PDF (`+1.0°` and `+3.5°`) → verifies per-page subprocess avoids the Lesson 4.2 warm multi-shape crash.

---

## 10. Performance Risks

- **CPU OCR latency:** Fresh subprocess per page averages `~50–58s/page` (`230s` for 4 pages in Lesson 4.2). A 20-page scanned PDF takes **~16–20 minutes** sequentially on CPU.
- **Process startup overhead:** `~2.4s/page` (~4.5% of total OCR time) — acceptable trade-off vs. 3/4 warm crashes or 2.25× `enable_mkldnn=False` slowdown.
- **Disk/temp usage:** 300 DPI PNGs (~2–5 MB/page) plus deskewed expanded PNGs (~3–7 MB/page); mitigated by cleaning temp files immediately after each page finishes.
- **Future mitigation:** GPU PaddlePaddle or bounded worker recycling (only when shapes match) can be evaluated later once backend job queues exist.

---

## 11. Rollback Strategy

- Feature-flag deskewing behind **`enable_deskew: bool = True`** (passing `False` skips `apply_deskew()` immediately while preserving per-page subprocess isolation).
- Keep `tests/deskew_validation.py` decoupled as a standalone module (no cross-imports into `boq_ocr_parser.py` or `docling_boq_normalizer.py`).
- All changes are strictly isolated to `tests/document_extraction_router.py` and `tests/test_document_extraction_router.py` — a single `git checkout` restores the prior router with zero backend, DB, or environment impact.
- All schema changes are purely additive, so existing consumers remain compatible either way.

---

## 12. Recommendation

**Proceed with controlled prototype integration** in a dedicated Lesson 5.2 implementation task (strictly under `tests/`, no backend changes yet):
1. Switch `tests/document_extraction_router.py` scanned path to **per-page fresh `.venv-paddleocr` subprocesses** with MKLDNN ON.
2. Integrate `apply_deskew()` behind `enable_deskew=True` (with `threshold_deg=0.5`, `max_correction_deg=12.0`, `max_weighted_mad_deg=0.45`, `expand_canvas=True`).
3. Add the backward-compatible schema extensions (`confidence`, `flags`, `provenance.<field>.regions[]`, `classification.pages[].deskew`, `validation.summary_provenance`, `validation.page_results`).
4. Verify with all unit, digital regression, and scanned E2E tests — and continue flagging that **real-world scanned BOQ validation** is still required before production backend integration.

*Awaiting approval before modifying any Python source files.*
