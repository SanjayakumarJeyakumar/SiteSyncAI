"""PDF safety validation, deterministic classification, rendering, and financial reconciliation."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from backend.services.document_processing.contracts import (
    DEFAULT_MAX_PDF_BYTES,
    DEFAULT_MAX_PDF_PAGES,
    DEFAULT_RENDER_DPI,
    EMPTY_IMAGE_COVERAGE_THRESHOLD,
    MIN_DIGITAL_CHARS,
    MIN_EMPTY_CHARS,
    SCANNED_IMAGE_COVERAGE_THRESHOLD,
    DocumentExtractionError,
)


def validate_pdf_header_and_size(
    pdf_path: Path,
    *,
    max_pdf_bytes: int = DEFAULT_MAX_PDF_BYTES,
) -> int:
    """Validate file existence, non-empty size, upper bound, and ``%PDF-`` magic header."""
    if not pdf_path.is_file():
        raise DocumentExtractionError("FILE_NOT_FOUND", f"PDF does not exist: {pdf_path.name}")
    size = pdf_path.stat().st_size
    if size == 0:
        raise DocumentExtractionError("EMPTY_FILE", "PDF file is 0 bytes.")
    if size > max_pdf_bytes:
        raise DocumentExtractionError(
            "PDF_TOO_LARGE",
            f"PDF size ({size} bytes) exceeds maximum allowed ({max_pdf_bytes} bytes).",
        )
    with pdf_path.open("rb") as fh:
        head = fh.read(1024).lstrip()
    if not head.startswith(b"%PDF-"):
        raise DocumentExtractionError("CORRUPT_PDF", "File does not start with a valid %PDF- header.")
    return size


def classify_page_metrics(
    *,
    page_number: int,
    char_count: int,
    image_coverage: float,
) -> dict[str, Any]:
    """Classify one page deterministically from extracted text length and image coverage."""
    if char_count < MIN_EMPTY_CHARS and image_coverage < EMPTY_IMAGE_COVERAGE_THRESHOLD:
        kind = "empty"
    elif char_count >= MIN_DIGITAL_CHARS and image_coverage < SCANNED_IMAGE_COVERAGE_THRESHOLD:
        kind = "digital"
    elif image_coverage >= SCANNED_IMAGE_COVERAGE_THRESHOLD and char_count < MIN_DIGITAL_CHARS:
        kind = "scanned"
    elif char_count >= MIN_DIGITAL_CHARS and image_coverage >= SCANNED_IMAGE_COVERAGE_THRESHOLD:
        kind = "mixed"
    else:
        kind = "scanned" if image_coverage >= EMPTY_IMAGE_COVERAGE_THRESHOLD else "digital"
    return {
        "page_number": page_number,
        "char_count": char_count,
        "image_coverage": round(image_coverage, 4),
        "classification": kind,
    }


def decide_document_route(page_classifications: list[dict[str, Any]]) -> str:
    """Decide document-level route strictly when all non-empty pages agree."""
    if not page_classifications:
        return "EMPTY_DOCUMENT"
    active = {p["classification"] for p in page_classifications if p["classification"] != "empty"}
    if not active:
        return "EMPTY_DOCUMENT"
    if "mixed" in active or len(active) > 1:
        return "UNSUPPORTED_MIXED_DOCUMENT"
    only = next(iter(active))
    if only == "digital":
        return "docling"
    if only == "scanned":
        return "paddleocr"
    return "UNSUPPORTED_MIXED_DOCUMENT"


def classify_pdf(
    pdf_path: Path,
    *,
    max_pdf_pages: int = DEFAULT_MAX_PDF_PAGES,
) -> dict[str, Any]:
    """Inspect every page via PyMuPDF with encryption and page-count safety guards."""
    import pymupdf

    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception as exc:
        raise DocumentExtractionError("CORRUPT_PDF", f"{type(exc).__name__}: {exc}") from exc

    try:
        if getattr(doc, "is_encrypted", False) or getattr(doc, "needs_pass", False):
            raise DocumentExtractionError("PDF_ENCRYPTED", "Encrypted/password-protected PDFs are not supported.")
        if len(doc) > max_pdf_pages:
            raise DocumentExtractionError(
                "TOO_MANY_PAGES",
                f"PDF has {len(doc)} pages, exceeding max allowed ({max_pdf_pages}).",
            )

        page_metrics: list[dict[str, Any]] = []
        for idx, page in enumerate(doc, start=1):
            text = (page.get_text("text") or "").strip()
            meaningful_chars = sum(1 for ch in text if not ch.isspace())
            rect = page.rect
            page_area = max(float(rect.width * rect.height), 1.0)
            img_area = 0.0
            for img in page.get_images(full=True):
                xref = img[0]
                for img_rect in page.get_image_rects(xref):
                    clipped = img_rect & rect
                    if not clipped.is_empty:
                        img_area += float(clipped.width * clipped.height)
            coverage = min(img_area / page_area, 1.0)
            page_metrics.append(
                classify_page_metrics(
                    page_number=idx,
                    char_count=meaningful_chars,
                    image_coverage=coverage,
                )
            )
        route = decide_document_route(page_metrics)
        return {"page_count": len(page_metrics), "route": route, "pages": page_metrics}
    finally:
        doc.close()


def render_pdf_page_to_png(
    doc: Any,
    page_number_1based: int,
    output_path: Path,
    *,
    dpi: int = DEFAULT_RENDER_DPI,
) -> None:
    """Render a single 1-indexed PDF page to PNG at ``dpi``."""
    import pymupdf

    mat = pymupdf.Matrix(dpi / 72.0, dpi / 72.0)
    doc[page_number_1based - 1].get_pixmap(matrix=mat, alpha=False).save(str(output_path))


def _parse_dec_safe(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        d = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def reconcile_multipage_financials(
    parsed_items: list[dict[str, Any]],
    doc_summary: dict[str, Any],
    *,
    tolerance: Decimal = Decimal("0.01"),
) -> dict[str, Any]:
    """Compute non-mutating page- and document-level financial reconciliation diagnostics."""
    page_counts: dict[str, int] = {}
    page_amounts: dict[str, list[Decimal | None]] = {}
    item_pages: dict[str, set[int]] = {}

    for it in parsed_items:
        pnum = it.get("page_number")
        pkey = str(pnum) if pnum is not None else "unknown"
        page_counts[pkey] = page_counts.get(pkey, 0) + 1
        page_amounts.setdefault(pkey, []).append(_parse_dec_safe(it.get("amount")))
        code = it.get("item")
        if code is not None and isinstance(pnum, int):
            item_pages.setdefault(str(code), set()).add(pnum)

    page_sums: dict[str, str | None] = {}
    for pkey, vals in page_amounts.items():
        if vals and all(v is not None for v in vals):
            page_sums[pkey] = format(
                sum((v for v in vals if v is not None), Decimal("0")).quantize(Decimal("0.01")),
                "f",
            )
        else:
            page_sums[pkey] = None

    dup_items = sorted(code for code, pgs in item_pages.items() if len(pgs) > 1)

    sum_prov = doc_summary.get("provenance") or {}
    label_pages: dict[str, list[int]] = {}
    all_sum_pages: set[int] = set()
    for skey, entries in sum_prov.items():
        if isinstance(entries, list):
            pgs = sorted(
                {
                    int(e["page_number"])
                    for e in entries
                    if isinstance(e, dict) and isinstance(e.get("page_number"), int)
                }
            )
        elif isinstance(entries, dict) and isinstance(entries.get("page_number"), int):
            pgs = [int(entries["page_number"])]
        else:
            pgs = []
        if pgs:
            label_pages[skey] = pgs
            all_sum_pages.update(pgs)

    dup_summary = any(len(pgs) > 1 for pgs in label_pages.values()) or len(all_sum_pages) > 1
    doc_items_sum = _parse_dec_safe(doc_summary.get("items_sum"))
    doc_subtotal = _parse_dec_safe(doc_summary.get("subtotal"))
    warnings: list[str] = []

    if dup_items:
        warnings.append(f"Duplicate item codes detected across pages: {dup_items}.")
    if dup_summary:
        scope_status = "duplicate_summaries_detected"
        warnings.append(f"Summary entries span multiple pages: {sorted(all_sum_pages)}.")
    elif doc_subtotal is None:
        scope_status = "not_found"
    elif doc_items_sum is None:
        scope_status = "incomplete_document_items"
        warnings.append("Document subtotal found, but one or more line items are missing valid amounts.")
    elif abs(doc_items_sum - doc_subtotal) <= tolerance:
        scope_status = "single_page_matches_document"
    else:
        scope_status = "single_page_mismatch_document"
        warnings.append(
            f"Summary subtotal ({doc_subtotal}) does not equal document items sum ({doc_items_sum}); "
            "a page-level summary may not cover all pages."
        )

    return {
        "page_item_counts": page_counts,
        "page_items_sums": page_sums,
        "document_item_count": len(parsed_items),
        "document_items_sum": doc_summary.get("items_sum"),
        "duplicate_item_codes": dup_items,
        "summary_pages_detected": sorted(all_sum_pages),
        "duplicate_summary_detected": dup_summary,
        "summary_scope_status": scope_status,
        "warnings": warnings,
    }
