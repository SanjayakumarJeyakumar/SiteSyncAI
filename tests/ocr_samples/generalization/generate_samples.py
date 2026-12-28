"""Generate 3 fictional generalization BOQ PDFs, ground-truth JSONs, and 300 DPI PNGs.

Uses PyMuPDF (fitz) already installed in .venv — zero extra dependencies.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path

import fitz

OUT_DIR = Path(__file__).resolve().parent
RENDER_DIR = OUT_DIR / "rendered"
RENDER_DIR.mkdir(parents=True, exist_ok=True)

DARK = (0.12, 0.14, 0.16)
MUTED = (0.35, 0.38, 0.42)
HDR_BG = (0.90, 0.93, 0.96)
LINE = (0.70, 0.74, 0.78)


def _money(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _fmt_comma(val: Decimal) -> str:
    return f"{val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f}"


def _draw_header(page: fitz.Page, y: float, cols: list[tuple[str, float, float]], title: str = "") -> float:
    if title:
        page.insert_text((40, y), title, fontsize=11, fontname="hebo", color=DARK)
        y += 18
    page.draw_rect(fitz.Rect(35, y - 13, 560, y + 7), color=LINE, fill=HDR_BG, width=0.6)
    for label, x, _ in cols:
        page.insert_text((x, y), label, fontsize=8.5, fontname="hebo", color=DARK)
    return y + 18


def _draw_wrapped_lines(page: fitz.Page, text: str, x: float, y: float, max_chars: int, line_h: float = 11.5) -> int:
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
    for i, ln in enumerate(lines):
        page.insert_text((x, y + i * line_h), ln, fontsize=8.5, fontname="helv", color=DARK)
    return len(lines)


def _render_pdf_300dpi(pdf_path: Path, prefix: str) -> list[dict]:
    doc = fitz.open(pdf_path)
    rendered = []
    mat = fitz.Matrix(300 / 72, 300 / 72)
    for i, page in enumerate(doc, start=1):
        pix = page.get_pixmap(matrix=mat, alpha=False)
        img_path = RENDER_DIR / f"{prefix}_page_{i}.png"
        pix.save(img_path)
        rendered.append({"page_number": i, "image": str(img_path)})
    doc.close()
    return rendered


def build_doc_a() -> dict:
    """Document A — Different column layout, headers, widths, and formats."""
    pdf_path = OUT_DIR / "doc_a_different_layout.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    page.insert_text((40, 48), "RIVERSIDE TOWER — CIVIL PACKAGE BOQ (LAYOUT A)", fontsize=14, fontname="hebo", color=DARK)
    page.insert_text((40, 66), "Currency: INR | Fictional generalization sample", fontsize=8.5, fontname="helv", color=MUTED)

    cols = [
        ("Sr. No.", 40, 92),
        ("Particulars", 98, 255),
        ("Specification", 262, 338),
        ("UOM", 344, 378),
        ("Qty", 384, 428),
        ("Unit Rate", 434, 492),
        ("Total", 498, 558),
    ]
    rows = [
        ("01.01", "Excavation in hard soil", "IS 3764", "cum", "340.5", "420.00"),
        ("01.02", "Coarse aggregate 20mm", "IS 383", "cum", "95", "1850.50"),
        ("01.03", "OPC 53 grade cement bags", "IS 12269", "bag", "1200", "390.00"),
        ("01.04", "River sand fine aggregate", "Zone II", "cum", "110.25", "2100.00"),
        ("01.05", "TMT bars cutting & bending", "Fe550D", "kg", "4250", "72.40"),
    ]

    y = _draw_header(page, 100, cols, "Package 01 — Earthwork & Materials")
    gt_items = []
    subtotal = Decimal("0")
    for item, desc, spec, uom, qty_s, rate_s in rows:
        qty = Decimal(qty_s)
        rate = Decimal(rate_s)
        amt = (qty * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        subtotal += amt
        page.insert_text((cols[0][1], y), item, fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[1][1], y), desc, fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[2][1], y), spec, fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[3][1], y), uom, fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[4][1], y), qty_s, fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[5][1], y), _fmt_comma(rate), fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[6][1], y), _fmt_comma(amt), fontsize=8.5, fontname="helv", color=DARK)
        page.draw_line((35, y + 6), (560, y + 6), color=LINE, width=0.4)
        y += 28
        gt_items.append({
            "page_number": 1, "item": item, "description": desc, "grade": spec,
            "unit": uom, "quantity": format(qty, "f"), "rate": _money(rate), "amount": _money(amt),
        })

    doc.save(pdf_path)
    doc.close()
    rendered = _render_pdf_300dpi(pdf_path, "doc_a")
    gt = {
        "document_id": "DOC_A",
        "pdf": str(pdf_path),
        "rendered_pages": rendered,
        "items": gt_items,
        "summary": {"subtotal": None, "gst_rate_pct": None, "gst_amount": None, "grand_total": None},
    }
    (OUT_DIR / "doc_a_ground_truth.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def build_doc_b() -> dict:
    """Document B — Multi-line descriptions, missing grades, varied row heights."""
    pdf_path = OUT_DIR / "doc_b_complex_descriptions.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    page.insert_text((40, 48), "METRO DEPOT — SUPERSTRUCTURE BOQ (LAYOUT B)", fontsize=14, fontname="hebo", color=DARK)
    page.insert_text((40, 66), "Complex multi-line descriptions & blank specification cells", fontsize=8.5, fontname="helv", color=MUTED)

    cols = [
        ("Item", 40, 82),
        ("Description", 88, 285),
        ("Grade / Spec.", 292, 360),
        ("Unit", 366, 398),
        ("Quantity", 404, 448),
        ("Rate (INR)", 454, 502),
        ("Amount (INR)", 508, 558),
    ]
    rows = [
        ("02.01", "Pumping and placing ready-mix concrete for raft foundation including mechanical vibration and curing", "M35", "m3", "210.00", "7950.00"),
        ("02.02", "Temporary perimeter site fencing with galvanized mesh panels and lockable gate", None, "m", "185.00", "640.00"),
        ("02.03", "Supply and fixing structural steel hollow section trusses with primer coat two layers", "Fe410W", "kg", "6200.00", "94.50"),
        ("02.04", "General dewatering of foundation trench using submersible pumps during monsoon", None, "day", "30.00", "4500.00"),
        ("02.05", "Crystalline integral waterproofing admixture mixed directly at batching plant prior to dispatch", "IS 2645", "kg", "480.00", "210.00"),
    ]

    y = _draw_header(page, 100, cols, "Section 02 — Complex Superstructure Works")
    gt_items = []
    for item, desc, grade, uom, qty_s, rate_s in rows:
        qty = Decimal(qty_s)
        rate = Decimal(rate_s)
        amt = (qty * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        page.insert_text((cols[0][1], y), item, fontsize=8.5, fontname="helv", color=DARK)
        nlines = _draw_wrapped_lines(page, desc, cols[1][1], y, max_chars=36, line_h=12)
        if grade is not None:
            page.insert_text((cols[2][1], y), grade, fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[3][1], y), uom, fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[4][1], y), qty_s, fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[5][1], y), _fmt_comma(rate), fontsize=8.5, fontname="helv", color=DARK)
        page.insert_text((cols[6][1], y), _fmt_comma(amt), fontsize=8.5, fontname="helv", color=DARK)
        row_h = max(28, nlines * 12 + 12)
        page.draw_line((35, y + row_h - 10), (560, y + row_h - 10), color=LINE, width=0.4)
        y += row_h
        gt_items.append({
            "page_number": 1, "item": item, "description": desc, "grade": grade,
            "unit": uom, "quantity": format(qty, "f"), "rate": _money(rate), "amount": _money(amt),
        })

    doc.save(pdf_path)
    doc.close()
    rendered = _render_pdf_300dpi(pdf_path, "doc_b")
    gt = {
        "document_id": "DOC_B",
        "pdf": str(pdf_path),
        "rendered_pages": rendered,
        "items": gt_items,
        "summary": {"subtotal": None, "gst_rate_pct": None, "gst_amount": None, "grand_total": None},
    }
    (OUT_DIR / "doc_b_ground_truth.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def build_doc_c() -> dict:
    """Document C — 2-page BOQ with repeated headers, subtotal, GST (12%), grand total."""
    pdf_path = OUT_DIR / "doc_c_multipage_boq.pdf"
    doc = fitz.open()
    cols = [
        ("Item", 40, 82),
        ("Description", 88, 260),
        ("Grade / Spec.", 268, 345),
        ("Unit", 352, 388),
        ("Quantity", 394, 442),
        ("Rate (INR)", 448, 498),
        ("Amount (INR)", 504, 558),
    ]
    p1_rows = [
        ("04.01", "AAC block masonry 200mm wall", "IS 2185", "m3", "85.00", "4600.00"),
        ("04.02", "Cement plaster internal 12mm", "CM 1:4", "m2", "640.00", "320.00"),
        ("04.03", "External weatherproof plaster", "CM 1:3", "m2", "410.00", "410.00"),
    ]
    p2_rows = [
        ("04.04", "Vitrified floor tiles 600x600", "PEI 4", "m2", "320.00", "1150.00"),
        ("04.05", "Flush wooden door shutters", "IS 2202", "ea", "24", "4850.00"),
        ("04.06", "Acrylic emulsion wall paint", "Two coat", "m2", "980.00", "165.00"),
    ]

    gt_items = []
    subtotal = Decimal("0")

    def _fill_page(pg: fitz.Page, pnum: int, title: str, rows: list[tuple]):
        nonlocal subtotal
        y = _draw_header(pg, 92, cols, title)
        for item, desc, grade, uom, qty_s, rate_s in rows:
            qty = Decimal(qty_s)
            rate = Decimal(rate_s)
            amt = (qty * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            subtotal += amt
            pg.insert_text((cols[0][1], y), item, fontsize=8.5, fontname="helv", color=DARK)
            pg.insert_text((cols[1][1], y), desc, fontsize=8.5, fontname="helv", color=DARK)
            pg.insert_text((cols[2][1], y), grade, fontsize=8.5, fontname="helv", color=DARK)
            pg.insert_text((cols[3][1], y), uom, fontsize=8.5, fontname="helv", color=DARK)
            pg.insert_text((cols[4][1], y), qty_s, fontsize=8.5, fontname="helv", color=DARK)
            pg.insert_text((cols[5][1], y), _fmt_comma(rate), fontsize=8.5, fontname="helv", color=DARK)
            pg.insert_text((cols[6][1], y), _fmt_comma(amt), fontsize=8.5, fontname="helv", color=DARK)
            pg.draw_line((35, y + 6), (560, y + 6), color=LINE, width=0.4)
            y += 30
            gt_items.append({
                "page_number": pnum, "item": item, "description": desc, "grade": grade,
                "unit": uom, "quantity": format(qty, "f"), "rate": _money(rate), "amount": _money(amt),
            })
        return y

    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((40, 48), "GREENFIELD HOSPITAL — FINISHING BOQ (PAGE 1 OF 2)", fontsize=13.5, fontname="hebo", color=DARK)
    _fill_page(p1, 1, "Section 04 — Masonry & Plastering", p1_rows)

    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((40, 48), "GREENFIELD HOSPITAL — FINISHING BOQ (PAGE 2 OF 2)", fontsize=13.5, fontname="hebo", color=DARK)
    y = _fill_page(p2, 2, "Section 04 — Finishing (Continued)", p2_rows)

    gst_rate = Decimal("12")
    gst_amt = (subtotal * gst_rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    grand = subtotal + gst_amt

    y += 30
    p2.insert_text((40, y), "Commercial Summary", fontsize=11, fontname="hebo", color=DARK)
    y += 22
    for label, val in [
        ("Subtotal", subtotal),
        ("GST (12%)", gst_amt),
        ("Grand Total", grand),
    ]:
        p2.insert_text((40, y), label, fontsize=9.5, fontname="hebo" if "Grand" in label else "helv", color=DARK)
        p2.insert_text((490, y), _fmt_comma(val), fontsize=9.5, fontname="hebo" if "Grand" in label else "helv", color=DARK)
        y += 20

    doc.save(pdf_path)
    doc.close()
    rendered = _render_pdf_300dpi(pdf_path, "doc_c")
    gt = {
        "document_id": "DOC_C",
        "pdf": str(pdf_path),
        "rendered_pages": rendered,
        "items": gt_items,
        "summary": {
            "subtotal": _money(subtotal),
            "gst_rate_pct": "12",
            "gst_amount": _money(gst_amt),
            "grand_total": _money(grand),
        },
    }
    (OUT_DIR / "doc_c_ground_truth.json").write_text(json.dumps(gt, indent=2), encoding="utf-8")
    return gt


def main() -> None:
    for fn in (build_doc_a, build_doc_b, build_doc_c):
        gt = fn()
        print(f"Generated {gt['document_id']}: {len(gt['items'])} items, {len(gt['rendered_pages'])} page(s)")


if __name__ == "__main__":
    main()
