"""Generate clearly labeled SYNTHETIC rasterized BOQ PDF fixtures for Stage 2D.

IMPORTANT:
These are synthetic software test fixtures created by rendering fictional
digital BOQ PDFs to raster images and rebuilding image-only PDFs.
They must NEVER be described as genuine real-world scanned documents.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import cv2
import numpy as np
import pymupdf

OUT_DIR = Path(__file__).resolve().parent / "ocr_samples" / "synthetic_scanned_boq"
DIGITAL_SRC_DIR = OUT_DIR / "digital_source"

PAGE_W, PAGE_H = 595.0, 842.0  # A4 portrait in points

CLEAN_ITEMS = [
    {
        "item": "1.1",
        "description": "Excavation in hard soil for foundation trenches",
        "grade": "IS 1200",
        "unit": "Cum",
        "quantity": "120.00",
        "rate": "450.00",
        "amount": "54000.00",
    },
    {
        "item": "1.2",
        "description": "Plain Cement Concrete bedding below footings",
        "grade": "M15",
        "unit": "Cum",
        "quantity": "25.50",
        "rate": "5200.00",
        "amount": "132600.00",
    },
    {
        "item": "1.3",
        "description": "Reinforced Cement Concrete for columns and beams",
        "grade": "M25",
        "unit": "Cum",
        "quantity": "48.00",
        "rate": "7850.00",
        "amount": "376800.00",
    },
    {
        "item": "1.4",
        "description": "TMT reinforcement steel bars including bending and binding",
        "grade": "Fe500D",
        "unit": "MT",
        "quantity": "6.25",
        "rate": "64000.00",
        "amount": "400000.00",
    },
    {
        "item": "1.5",
        "description": "Brick masonry in cement mortar 1:6 for superstructure walls",
        "grade": "Class A",
        "unit": "Cum",
        "quantity": "30.00",
        "rate": "6100.00",
        "amount": "183000.00",
    },
]

EDGE_ITEMS = [
    {
        "item": "1.1",
        "description": "Excavation in soil (missing quantity test)",
        "grade": "IS 1200",
        "unit": "Cum",
        "quantity": None,
        "rate": "450.00",
        "amount": "54000.00",
    },
    {
        "item": "1.2",
        "description": "PCC bedding (missing rate test)",
        "grade": "M15",
        "unit": "Cum",
        "quantity": "20.00",
        "rate": None,
        "amount": "104000.00",
    },
    {
        "item": "1.3",
        "description": "RCC slab casting (invalid numeric rate test)",
        "grade": "M25",
        "unit": "Cum",
        "quantity": "10.00",
        "rate": "TBD",
        "amount": "78500.00",
    },
    {
        "item": "1.4",
        "description": "Shuttering and centering (valid control row)",
        "grade": "IS 14687",
        "unit": "Sqm",
        "quantity": "100.00",
        "rate": "320.00",
        "amount": "32000.00",
    },
]

COLS = [
    ("Item", 30, 68, "left"),
    ("Description", 68, 255, "left"),
    ("Grade", 255, 315, "left"),
    ("Unit", 315, 355, "left"),
    ("Quantity", 355, 420, "right"),
    ("Rate", 420, 490, "right"),
    ("Amount", 490, 565, "right"),
]


def _wrap_text(text: str, max_chars: int = 34) -> list[str]:
    words = text.split()
    lines: list[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if len(cand) <= max_chars:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines or [""]


def _draw_boq_digital_pdf(
    pdf_path: Path,
    *,
    title: str,
    items: list[dict],
    subtotal: str | None,
    gst_rate_pct: str | None,
    gst_amount: str | None,
    grand_total: str | None,
) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)

    # Synthetic banner
    page.draw_rect(pymupdf.Rect(30, 26, 565, 48), color=(0.75, 0.2, 0.2), fill=(1.0, 0.94, 0.94), width=0.8)
    page.insert_text(
        (40, 40),
        "SYNTHETIC TEST FIXTURE — NOT A GENUINE REAL-WORLD SCAN",
        fontsize=9,
        fontname="helv",
        color=(0.65, 0.1, 0.1),
    )

    # Title & project metadata
    page.insert_text((30, 74), title, fontsize=15, fontname="hebo", color=(0.1, 0.1, 0.1))
    page.insert_text((30, 96), "Project: Fictional SiteSyncAI Test Tower — Phase A", fontsize=9.5, fontname="helv")
    page.insert_text((30, 112), "Document Ref: SYN-BOQ-2D-001   |   Date: 2026-12-28   |   Currency: INR", fontsize=9.5, fontname="helv")

    # Table header
    y = 140.0
    hdr_h = 24.0
    page.draw_rect(pymupdf.Rect(30, y, 565, y + hdr_h), color=(0.2, 0.2, 0.2), fill=(0.90, 0.92, 0.95), width=0.8)
    for label, x1, x2, align in COLS:
        page.draw_line((x1, y), (x1, y + hdr_h), color=(0.2, 0.2, 0.2), width=0.5)
        if align == "right":
            tw = pymupdf.get_text_length(label, fontname="hebo", fontsize=9.5)
            page.insert_text((x2 - 6 - tw, y + 15.5), label, fontsize=9.5, fontname="hebo")
        else:
            page.insert_text((x1 + 5, y + 15.5), label, fontsize=9.5, fontname="hebo")
    page.draw_line((565, y), (565, y + hdr_h), color=(0.2, 0.2, 0.2), width=0.5)
    y += hdr_h

    # Line items
    for row in items:
        desc_lines = _wrap_text(row["description"], max_chars=34)
        row_h = max(24.0, 10.0 + 13.0 * len(desc_lines))
        page.draw_rect(pymupdf.Rect(30, y, 565, y + row_h), color=(0.45, 0.45, 0.45), width=0.5)
        for _, x1, _, _ in COLS:
            page.draw_line((x1, y), (x1, y + row_h), color=(0.65, 0.65, 0.65), width=0.4)

        values = [
            row["item"],
            desc_lines,
            row["grade"] or "",
            row["unit"] or "",
            row["quantity"] or "",
            row["rate"] or "",
            row["amount"] or "",
        ]
        for (label, x1, x2, align), val in zip(COLS, values):
            if isinstance(val, list):
                for li, line in enumerate(val):
                    page.insert_text((x1 + 5, y + 15.0 + li * 12.5), line, fontsize=9.0, fontname="helv")
            else:
                if not val:
                    continue
                if align == "right":
                    tw = pymupdf.get_text_length(val, fontname="helv", fontsize=9.0)
                    page.insert_text((x2 - 6 - tw, y + 15.0), val, fontsize=9.0, fontname="helv")
                else:
                    page.insert_text((x1 + 5, y + 15.0), val, fontsize=9.0, fontname="helv")
        y += row_h

    # Commercial Summary
    if subtotal is not None:
        y += 28.0
        page.insert_text((355, y), "Commercial Summary", fontsize=11, fontname="hebo")
        y += 10.0
        sum_rows = [
            ("Subtotal", subtotal),
            (f"GST ({gst_rate_pct}%)", gst_amount or ""),
            ("Grand Total", grand_total or ""),
        ]
        for idx, (slabel, sval) in enumerate(sum_rows):
            rh = 22.0
            fill = (0.93, 0.95, 0.98) if idx == 2 else (1.0, 1.0, 1.0)
            fn = "hebo" if idx == 2 else "helv"
            page.draw_rect(pymupdf.Rect(355, y, 565, y + rh), color=(0.35, 0.35, 0.35), fill=fill, width=0.6)
            page.insert_text((363, y + 14.5), slabel, fontsize=9.5, fontname=fn)
            tw = pymupdf.get_text_length(sval, fontname=fn, fontsize=9.5)
            page.insert_text((559 - tw, y + 14.5), sval, fontsize=9.5, fontname=fn)
            y += rh

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(pdf_path))
    doc.close()


def _rasterize_to_image_only_pdf(
    src_pdf: Path,
    dst_pdf: Path,
    *,
    dpi: int = 200,
    degrade: bool = False,
    skew_deg: float = 0.0,
) -> None:
    """Render every page of ``src_pdf`` to an image and save a brand-new image-only PDF."""
    src = pymupdf.open(str(src_pdf))
    dst = pymupdf.open()
    mat = pymupdf.Matrix(dpi / 72.0, dpi / 72.0)

    try:
        for page in src:
            pix = page.get_pixmap(matrix=mat, alpha=False)
            img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
            img_bgr = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)

            if skew_deg != 0.0:
                h, w = img_bgr.shape[:2]
                center = (w / 2.0, h / 2.0)
                rot = cv2.getRotationMatrix2D(center, skew_deg, 1.0)
                img_bgr = cv2.warpAffine(
                    img_bgr,
                    rot,
                    (w, h),
                    flags=cv2.INTER_CUBIC,
                    borderMode=cv2.BORDER_CONSTANT,
                    borderValue=(255, 255, 255),
                )

            if degrade:
                # Simulate low-quality scan: downsample, Gaussian blur, noise, low JPEG quality
                h, w = img_bgr.shape[:2]
                small = cv2.resize(img_bgr, (w // 2, h // 2), interpolation=cv2.INTER_AREA)
                blurred = cv2.GaussianBlur(small, (3, 3), 0.9)
                rng = np.random.default_rng(42)
                noise = rng.normal(0, 14, blurred.shape).astype(np.int16)
                noisy = np.clip(blurred.astype(np.int16) + noise, 0, 255).astype(np.uint8)
                ok, buf = cv2.imencode(".jpg", noisy, [int(cv2.IMWRITE_JPEG_QUALITY), 32])
                if not ok:
                    raise RuntimeError("JPEG encode failed")
                img_bytes = buf.tobytes()
            else:
                ok, buf = cv2.imencode(".png", img_bgr)
                if not ok:
                    raise RuntimeError("PNG encode failed")
                img_bytes = buf.tobytes()

            new_page = dst.new_page(width=page.rect.width, height=page.rect.height)
            new_page.insert_image(new_page.rect, stream=img_bytes)

        dst_pdf.parent.mkdir(parents=True, exist_ok=True)
        dst.save(str(dst_pdf), garbage=4, deflate=True)
    finally:
        src.close()
        dst.close()


def _create_blank_pdf(dst_pdf: Path) -> None:
    doc = pymupdf.open()
    doc.new_page(width=PAGE_W, height=PAGE_H)
    dst_pdf.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(dst_pdf))
    doc.close()


def _create_noise_unreadable_pdf(dst_pdf: Path) -> None:
    rng = np.random.default_rng(123)
    noise = rng.integers(0, 256, size=(1169, 827, 3), dtype=np.uint8)
    ok, buf = cv2.imencode(".png", noise)
    if not ok:
        raise RuntimeError("PNG encode failed")
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    page.insert_image(page.rect, stream=buf.tobytes())
    dst_pdf.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(dst_pdf))
    doc.close()


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    DIGITAL_SRC_DIR.mkdir(parents=True, exist_ok=True)

    # Verify exact Decimal ground truth for clean fixture
    subtotal = sum((Decimal(it["quantity"]) * Decimal(it["rate"]) for it in CLEAN_ITEMS), Decimal("0"))
    gst_rate = Decimal("18")
    gst_amount = (subtotal * gst_rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    grand_total = subtotal + gst_amount
    assert subtotal == Decimal("1146400.00")
    assert gst_amount == Decimal("206352.00")
    assert grand_total == Decimal("1352752.00")

    clean_src = DIGITAL_SRC_DIR / "synthetic_boq_clean_digital_source.pdf"
    _draw_boq_digital_pdf(
        clean_src,
        title="BILL OF QUANTITIES (SYNTHETIC)",
        items=CLEAN_ITEMS,
        subtotal="1146400.00",
        gst_rate_pct="18",
        gst_amount="206352.00",
        grand_total="1352752.00",
    )

    edge_src = DIGITAL_SRC_DIR / "synthetic_boq_missing_invalid_digital_source.pdf"
    _draw_boq_digital_pdf(
        edge_src,
        title="BILL OF QUANTITIES — EDGE CASES (SYNTHETIC)",
        items=EDGE_ITEMS,
        subtotal=None,
        gst_rate_pct=None,
        gst_amount=None,
        grand_total=None,
    )

    # Image-only synthetic rasterized PDFs
    _rasterize_to_image_only_pdf(clean_src, OUT_DIR / "synthetic_boq_clean.pdf", dpi=200)
    _rasterize_to_image_only_pdf(clean_src, OUT_DIR / "synthetic_boq_low_quality.pdf", dpi=150, degrade=True)
    _rasterize_to_image_only_pdf(clean_src, OUT_DIR / "synthetic_boq_skewed.pdf", dpi=200, skew_deg=3.5)
    _rasterize_to_image_only_pdf(edge_src, OUT_DIR / "synthetic_boq_missing_invalid_fields.pdf", dpi=200)
    _create_blank_pdf(OUT_DIR / "synthetic_blank_page.pdf")
    _create_noise_unreadable_pdf(OUT_DIR / "synthetic_noise_unreadable.pdf")

    # Ground truth JSONs
    clean_gt = {
        "is_synthetic": True,
        "fixture_label": "synthetic_boq_clean",
        "note": "Synthetic rasterized software test data — NOT a genuine real-world scanned document.",
        "expected_route": "paddleocr",
        "expected_item_count": len(CLEAN_ITEMS),
        "items": CLEAN_ITEMS,
        "summary": {
            "subtotal": "1146400.00",
            "gst_rate_pct": "18",
            "gst_amount": "206352.00",
            "grand_total": "1352752.00",
        },
    }
    _write_json(OUT_DIR / "synthetic_boq_clean.ground_truth.json", clean_gt)
    _write_json(
        OUT_DIR / "synthetic_boq_low_quality.ground_truth.json",
        {**clean_gt, "fixture_label": "synthetic_boq_low_quality", "degradation": "150dpi->half-res, blur(3x3,0.9), gaussian_noise(sigma=14), jpeg_q32"},
    )
    _write_json(
        OUT_DIR / "synthetic_boq_skewed.ground_truth.json",
        {**clean_gt, "fixture_label": "synthetic_boq_skewed", "skew_degrees": 3.5},
    )
    _write_json(
        OUT_DIR / "synthetic_boq_missing_invalid_fields.ground_truth.json",
        {
            "is_synthetic": True,
            "fixture_label": "synthetic_boq_missing_invalid_fields",
            "note": "Synthetic rasterized edge-case fixture — NOT a genuine real-world scanned document.",
            "expected_route": "paddleocr",
            "expected_item_count": len(EDGE_ITEMS),
            "items": EDGE_ITEMS,
            "expected_null_fields": {
                "1.1": ["quantity"],
                "1.2": ["rate"],
                "1.3": ["rate"],
            },
            "expected_needs_review_items": ["1.1", "1.2", "1.3"],
            "summary": {
                "subtotal": None,
                "gst_rate_pct": None,
                "gst_amount": None,
                "grand_total": None,
            },
        },
    )
    _write_json(
        OUT_DIR / "synthetic_blank_page.ground_truth.json",
        {
            "is_synthetic": True,
            "fixture_label": "synthetic_blank_page",
            "expected_route": "EMPTY_DOCUMENT",
            "expected_item_count": 0,
        },
    )
    _write_json(
        OUT_DIR / "synthetic_noise_unreadable.ground_truth.json",
        {
            "is_synthetic": True,
            "fixture_label": "synthetic_noise_unreadable",
            "expected_route": "paddleocr",
            "expected_extraction_status": "EMPTY_EXTRACTION",
            "expected_item_count": 0,
        },
    )
    print(f"Generated synthetic fixtures under: {OUT_DIR}")


if __name__ == "__main__":
    main()
