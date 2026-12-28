import json
from pathlib import Path
import unittest
from decimal import Decimal

from tests.boq_ocr_parser import (
    assign_region_to_column,
    detect_header_and_columns,
    group_regions_into_rows,
    normalize_ocr_regions,
    parse_boq_document,
    parse_boq_page,
)

OCR_SAMPLE = Path(__file__).resolve().parent / "ocr_samples" / "rendered" / "boq_ocr_result.json"


def _make_header(y1=100, y2=140):
    return [
        ("Item", [100, y1, 200, y2], 0.99),
        ("Description", [250, y1, 500, y2], 0.99),
        ("Grade / Spec.", [600, y1, 780, y2], 0.98),
        ("Unit", [820, y1, 900, y2], 0.99),
        ("Quantity", [950, y1, 1080, y2], 0.99),
        ("Rate (INR)", [1120, y1, 1260, y2], 0.99),
        ("Amount (INR)", [1320, y1, 1500, y2], 0.99),
    ]


def _page_from_tuples(entries, page_number=1):
    return {
        "page_number": page_number,
        "image": f"page_{page_number}.png",
        "result": {
            "res": {
                "rec_texts": [e[0] for e in entries],
                "rec_boxes": [e[1] for e in entries],
                "rec_scores": [e[2] for e in entries],
            }
        },
    }


class TestBOQOCRParser(unittest.TestCase):
    @unittest.skipUnless(OCR_SAMPLE.is_file(), "boq_ocr_result.json not present")
    def test_existing_five_item_boq_sample_and_summary(self):
        data = json.loads(OCR_SAMPLE.read_text(encoding="utf-8"))
        parsed = parse_boq_document(data)

        self.assertEqual(parsed["item_count"], 5)
        self.assertEqual([i["item"] for i in parsed["items"]], ["03.01", "03.02", "03.03", "03.04", "03.05"])
        self.assertEqual(parsed["items"][0]["amount"], "909875.00")
        self.assertEqual(parsed["items"][0]["quantity"], "125.50")
        self.assertIsInstance(parsed["items"][0]["amount"], str)
        self.assertTrue(all(i["amount_valid"] is True for i in parsed["items"]))
        self.assertTrue(all(i["needs_review"] is False for i in parsed["items"]))
        self.assertTrue(all(i["provenance"]["amount"][0]["bbox"] for i in parsed["items"]))

        summary = parsed["summary"]
        self.assertEqual(summary["items_sum"], "2252450.00")
        self.assertEqual(summary["subtotal"], "2252450.00")
        self.assertTrue(summary["subtotal_valid"])
        self.assertEqual(summary["gst_rate_pct"], "18")
        self.assertEqual(summary["gst_amount"], "405441.00")
        self.assertTrue(summary["gst_valid"])
        self.assertEqual(summary["grand_total"], "2657891.00")
        self.assertTrue(summary["grand_total_valid"])

    def test_variable_row_spacing_and_close_row_centers(self):
        # Tight 28 px row pitch with 22 px text height (fixed 35 px tolerance would merge them!)
        entries = _make_header(y1=10, y2=32) + [
            ("03.01", [100, 40, 200, 62], 0.99),
            ("Concrete", [250, 41, 400, 61], 0.99),
            ("M25", [600, 40, 680, 62], 0.99),
            ("m3", [820, 40, 880, 62], 0.99),
            ("10", [950, 40, 1000, 62], 0.99),
            ("100", [1120, 40, 1180, 62], 0.99),
            ("1000", [1320, 40, 1400, 62], 0.99),
            ("03.02", [100, 68, 200, 90], 0.99),
            ("Steel", [250, 69, 400, 89], 0.99),
            ("Fe500", [600, 68, 680, 90], 0.99),
            ("kg", [820, 68, 880, 90], 0.99),
            ("20", [950, 68, 1000, 90], 0.99),
            ("50", [1120, 68, 1180, 90], 0.99),
            ("1000", [1320, 68, 1400, 90], 0.99),
        ]
        parsed = parse_boq_document([_page_from_tuples(entries)])
        self.assertEqual(parsed["item_count"], 2)
        self.assertEqual([i["item"] for i in parsed["items"]], ["03.01", "03.02"])

    def test_different_box_heights_stable_anchor(self):
        # Tall title box above normal row must not swallow the next row via drift
        entries = _make_header(y1=120, y2=160) + [
            ("Title Banner", [100, 10, 600, 105], 0.99),
            ("03.01", [100, 180, 200, 220], 0.99),
            ("Footings", [250, 186, 400, 216], 0.99),
            ("M20", [600, 182, 680, 220], 0.99),
            ("m3", [820, 185, 880, 218], 0.99),
            ("5", [950, 184, 1000, 218], 0.99),
            ("200", [1120, 184, 1180, 218], 0.99),
            ("1000", [1320, 184, 1400, 218], 0.99),
        ]
        parsed = parse_boq_document([_page_from_tuples(entries)])
        self.assertEqual(parsed["item_count"], 1)
        self.assertEqual(parsed["items"][0]["description"], "Footings")

    def test_missing_fields_never_shift_columns_or_become_zero(self):
        entries = _make_header() + [
            ("03.01", [100, 180, 200, 220], 0.99),
            ("Blinding concrete", [250, 180, 500, 220], 0.99),
            # Grade missing intentionally!
            ("m3", [820, 180, 880, 220], 0.99),
            ("12.50", [950, 180, 1040, 220], 0.99),
            # Rate missing intentionally!
            ("2500.00", [1320, 180, 1450, 220], 0.99),
        ]
        parsed = parse_boq_document([_page_from_tuples(entries)])
        self.assertEqual(parsed["item_count"], 1)
        item = parsed["items"][0]
        self.assertIsNone(item["grade"])
        self.assertEqual(item["unit"], "m3")
        self.assertEqual(item["quantity"], "12.50")
        self.assertIsNone(item["rate"])
        self.assertEqual(item["amount"], "2500.00")
        self.assertIsNone(item["amount_valid"])
        self.assertTrue(item["needs_review"])
        self.assertIn("missing_grade", item["heuristic_flags"])
        self.assertIn("missing_rate", item["heuristic_flags"])

    def test_wrapped_description_continuation(self):
        entries = _make_header() + [
            ("03.01", [100, 180, 200, 220], 0.99),
            ("Ready-mix concrete", [250, 180, 500, 220], 0.99),
            ("M25", [600, 180, 680, 220], 0.99),
            ("m3", [820, 180, 880, 220], 0.99),
            ("10", [950, 180, 1000, 220], 0.99),
            ("100", [1120, 180, 1180, 220], 0.99),
            ("1000", [1320, 180, 1400, 220], 0.99),
            ("for pile caps", [250, 232, 460, 268], 0.97),
        ]
        parsed = parse_boq_document([_page_from_tuples(entries)])
        self.assertEqual(parsed["item_count"], 1)
        self.assertEqual(parsed["items"][0]["description"], "Ready-mix concrete for pile caps")
        self.assertEqual(len(parsed["items"][0]["provenance"]["description"]), 2)
        self.assertIn("wrapped_continuation", parsed["items"][0]["heuristic_flags"])

    def test_ambiguous_column_assignment_flagged(self):
        entries = _make_header() + [
            ("03.01", [100, 180, 200, 220], 0.99),
            ("Wide spanning text across desc and grade", [250, 180, 720, 220], 0.95),
            ("m3", [820, 180, 880, 220], 0.99),
            ("10", [950, 180, 1000, 220], 0.99),
            ("100", [1120, 180, 1180, 220], 0.99),
            ("1000", [1320, 180, 1400, 220], 0.99),
        ]
        parsed = parse_boq_document([_page_from_tuples(entries)])
        item = parsed["items"][0]
        self.assertIn("ambiguous_column_assignment", item["heuristic_flags"])
        self.assertTrue(item["needs_review"])

    def test_decimal_precision_and_mismatch_detection(self):
        entries = _make_header() + [
            ("03.01", [100, 180, 200, 220], 0.99),
            ("Small item", [250, 180, 400, 220], 0.99),
            ("Std", [600, 180, 680, 220], 0.99),
            ("ea", [820, 180, 880, 220], 0.99),
            ("0.10", [950, 180, 1020, 220], 0.99),
            ("3.00", [1120, 180, 1180, 220], 0.99),
            ("0.30", [1320, 180, 1390, 220], 0.99),
            ("03.02", [100, 250, 200, 290], 0.99),
            ("Bad total", [250, 250, 400, 290], 0.99),
            ("Std", [600, 250, 680, 290], 0.99),
            ("ea", [820, 250, 880, 290], 0.99),
            ("10.00", [950, 250, 1020, 290], 0.99),
            ("100.00", [1120, 250, 1200, 290], 0.99),
            ("1005.00", [1320, 250, 1410, 290], 0.99),
        ]
        parsed = parse_boq_document([_page_from_tuples(entries)])
        self.assertEqual(parsed["items"][0]["calculated_amount"], "0.30")
        self.assertTrue(parsed["items"][0]["amount_valid"])
        self.assertFalse(parsed["items"][1]["amount_valid"])
        self.assertEqual(parsed["items"][1]["amount_difference"], "5.00")
        self.assertTrue(parsed["items"][1]["needs_review"])

        # JSON round-trip preserves exact Decimal strings
        reloaded = json.loads(json.dumps(parsed))
        self.assertEqual(Decimal(reloaded["items"][0]["amount"]), Decimal("0.30"))

    def test_malformed_and_empty_ocr_data(self):
        regions, warnings = normalize_ocr_regions(
            ["ok", "", "badbox", "badlen"],
            [[10, 10, 50, 30], [10, 40, 50, 60], [50, 10, 10, 30], [1, 2]],
            [0.9, 0.9, 0.9],  # mismatched length
            page_number=1,
        )
        self.assertEqual(len(regions), 1)
        self.assertGreaterEqual(len(warnings), 3)

        empty = parse_boq_document([_page_from_tuples([])])
        self.assertEqual(empty["item_count"], 0)
        self.assertGreaterEqual(len(empty["warnings"]), 1)

    def test_multipage_boq_reuses_columns_and_reconciles_summary(self):
        p1 = _page_from_tuples(
            _make_header() + [
                ("03.01", [100, 180, 200, 220], 0.99),
                ("P1 Item", [250, 180, 400, 220], 0.99),
                ("M25", [600, 180, 680, 220], 0.99),
                ("m3", [820, 180, 880, 220], 0.99),
                ("10", [950, 180, 1000, 220], 0.99),
                ("100", [1120, 180, 1180, 220], 0.99),
                ("1000", [1320, 180, 1400, 220], 0.99),
            ],
            page_number=1,
        )
        p2 = _page_from_tuples(
            [
                ("03.02", [100, 80, 200, 120], 0.99),
                ("P2 Item", [250, 80, 400, 120], 0.99),
                ("M30", [600, 80, 680, 120], 0.99),
                ("m3", [820, 80, 880, 120], 0.99),
                ("20", [950, 80, 1000, 120], 0.99),
                ("100", [1120, 80, 1180, 120], 0.99),
                ("2000", [1320, 80, 1400, 120], 0.99),
                ("Subtotal", [250, 200, 400, 240], 0.99),
                ("3000.00", [1320, 200, 1450, 240], 0.99),
                ("GST (12%)", [250, 260, 400, 300], 0.99),
                ("360.00", [1320, 260, 1450, 300], 0.99),
                ("Grand Total", [250, 320, 450, 360], 0.99),
                ("3360.00", [1320, 320, 1450, 360], 0.99),
            ],
            page_number=2,
        )
        parsed = parse_boq_document([p1, p2])
        self.assertEqual(parsed["page_count"], 2)
        self.assertEqual(parsed["item_count"], 2)
        self.assertEqual(parsed["items"][0]["page_number"], 1)
        self.assertEqual(parsed["items"][1]["page_number"], 2)
        self.assertEqual(parsed["summary"]["items_sum"], "3000.00")
        self.assertTrue(parsed["summary"]["subtotal_valid"])
        self.assertEqual(parsed["summary"]["gst_rate_pct"], "12")
        self.assertTrue(parsed["summary"]["gst_valid"])
        self.assertTrue(parsed["summary"]["grand_total_valid"])


if __name__ == "__main__":
    unittest.main()
