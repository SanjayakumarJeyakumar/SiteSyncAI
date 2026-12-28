from decimal import Decimal
import json
from pathlib import Path
import unittest

from tests.docling_boq_normalizer import normalize_docling_boq, parse_decimal

DOCLING_GEN = Path(__file__).resolve().parent / "ocr_samples" / "docling_generalization"
GEN_GT = Path(__file__).resolve().parent / "ocr_samples" / "generalization"


def _cell(text: str, col: int, row: int = 0) -> dict:
    return {
        "text": text,
        "start_row_offset_idx": row,
        "end_row_offset_idx": row + 1,
        "start_col_offset_idx": col,
        "end_col_offset_idx": col + 1,
        "bbox": {"l": col * 50.0, "t": row * 20.0, "r": (col + 1) * 50.0, "b": (row + 1) * 20.0, "coord_origin": "TOPLEFT"},
    }


def _make_table(ref: str, page_no: int, rows: list[list[str]]) -> dict:
    return {
        "self_ref": ref,
        "prov": [{"page_no": page_no, "bbox": {"l": 10.0, "t": 700.0, "r": 500.0, "b": 500.0, "coord_origin": "BOTTOMLEFT"}}],
        "data": {
            "num_rows": len(rows),
            "num_cols": len(rows[0]) if rows else 0,
            "grid": [[_cell(txt, c, r) for c, txt in enumerate(row)] for r, row in enumerate(rows)],
        },
    }


class TestDoclingBOQNormalizer(unittest.TestCase):
    def _assert_matches_gt(self, doc_id: str, gt_name: str):
        doc_dict = json.loads((DOCLING_GEN / f"{doc_id}.json").read_text(encoding="utf-8"))
        gt = json.loads((GEN_GT / gt_name).read_text(encoding="utf-8"))
        res = normalize_docling_boq(doc_dict)
        self.assertEqual(res["item_count"], len(gt["items"]))
        for exp, got in zip(gt["items"], res["items"]):
            self.assertEqual(got["item"], exp["item"])
            self.assertEqual(got["description"], exp["description"])
            self.assertEqual(got["grade"], exp["grade"])
            self.assertEqual(got["unit"], exp["unit"])
            self.assertEqual(Decimal(got["quantity"]), Decimal(exp["quantity"]))
            self.assertEqual(Decimal(got["rate"]), Decimal(exp["rate"]))
            self.assertEqual(Decimal(got["amount"]), Decimal(exp["amount"]))
            self.assertTrue(got["amount_valid"])
            self.assertIsNotNone(got["provenance"]["amount"]["bbox"])
        return res

    @unittest.skipUnless((DOCLING_GEN / "DOC_A.json").is_file(), "DOC_A.json missing")
    def test_doc_a_different_headers(self):
        res = self._assert_matches_gt("DOC_A", "doc_a_ground_truth.json")
        self.assertEqual(res["items"][0]["provenance"]["item"]["original_text"], "01.01")

    @unittest.skipUnless((DOCLING_GEN / "DOC_B.json").is_file(), "DOC_B.json missing")
    def test_doc_b_wrapped_descriptions_and_missing_grades(self):
        res = self._assert_matches_gt("DOC_B", "doc_b_ground_truth.json")
        self.assertIsNone(res["items"][1]["grade"])
        self.assertIn("missing_grade", res["items"][1]["validation_flags"])
        self.assertIsNone(res["items"][3]["grade"])

    @unittest.skipUnless((DOCLING_GEN / "DOC_C.json").is_file(), "DOC_C.json missing")
    def test_doc_c_multipage_merge_and_borderless_summary(self):
        res = self._assert_matches_gt("DOC_C", "doc_c_ground_truth.json")
        actions = [d["action"] for d in res["merge_decisions"]]
        self.assertEqual(actions, ["new_group", "merged"])
        self.assertEqual([i["page_number"] for i in res["items"]], [1, 1, 1, 2, 2, 2])
        s = res["summary"]
        self.assertEqual(s["items_sum"], "1410000.00")
        self.assertEqual(s["subtotal"], "1410000.00")
        self.assertTrue(s["subtotal_valid"])
        self.assertEqual(s["gst_rate_pct"], "12")
        self.assertEqual(s["gst_amount"], "169200.00")
        self.assertTrue(s["gst_valid"])
        self.assertEqual(s["grand_total"], "1579200.00")
        self.assertTrue(s["grand_total_valid"])
        self.assertEqual(s["provenance"]["subtotal"]["extraction_method"], "docling_text_same_line")

    def test_duplicate_header_row_skipped(self):
        hdr = ["Item", "Description", "Grade", "Unit", "Quantity", "Rate", "Amount"]
        doc = {
            "name": "dup_hdr",
            "pages": {"1": {}},
            "tables": [
                _make_table("#/tables/0", 1, [
                    hdr,
                    ["01.01", "Concrete", "M25", "m3", "10", "100", "1000"],
                    hdr,
                    ["01.02", "Steel", "Fe500", "kg", "20", "50", "1000"],
                ])
            ],
            "texts": [],
        }
        res = normalize_docling_boq(doc)
        self.assertEqual(res["item_count"], 2)
        self.assertTrue(any("repeated header" in w.lower() for w in res["warnings"]))

    def test_unrelated_tables_not_merged(self):
        doc = {
            "name": "unrel",
            "pages": {"1": {}},
            "tables": [
                _make_table("#/tables/0", 1, [
                    ["Item", "Description", "Grade", "Unit", "Quantity", "Rate", "Amount"],
                    ["01.01", "Concrete", "M25", "m3", "10", "100", "1000"],
                ]),
                _make_table("#/tables/1", 1, [
                    ["Drawing No", "Revision", "Date"],
                    ["A-101", "R2", "2026-12-01"],
                ]),
            ],
            "texts": [],
        }
        res = normalize_docling_boq(doc)
        self.assertEqual(res["item_count"], 1)
        actions = [d["action"] for d in res["merge_decisions"]]
        self.assertEqual(actions, ["new_group", "skipped_unrelated"])

    def test_missing_and_invalid_numeric_values(self):
        doc = {
            "name": "bad_nums",
            "pages": {"1": {}},
            "tables": [
                _make_table("#/tables/0", 1, [
                    ["Item", "Description", "Grade", "Unit", "Quantity", "Rate", "Amount"],
                    ["01.01", "Item A", "", "m3", "", "100", "1000"],
                    ["01.02", "Item B", "M25", "m3", "abc", "100", "1000"],
                ])
            ],
            "texts": [],
        }
        res = normalize_docling_boq(doc)
        self.assertEqual(res["item_count"], 2)
        self.assertIsNone(res["items"][0]["quantity"])
        self.assertIsNone(res["items"][0]["amount_valid"])
        self.assertIn("missing_quantity", res["items"][0]["validation_flags"])
        self.assertTrue(res["items"][0]["needs_review"])
        self.assertIsNone(res["items"][1]["quantity"])
        self.assertIn("invalid_number_quantity", res["items"][1]["validation_flags"])
        self.assertTrue(res["items"][1]["needs_review"])
        self.assertEqual(res["summary"]["items_sum"], "2000.00")

        # When any item lacks a valid amount, items_sum must be None (never treat missing as 0).
        doc["tables"][0]["data"]["grid"].append(
            [_cell(t, c, 3) for c, t in enumerate(["01.03", "Item C", "M25", "m3", "5", "100", ""])]
        )
        res2 = normalize_docling_boq(doc)
        self.assertIsNone(res2["summary"]["items_sum"])

    def test_decimal_rounding_and_financial_mismatch(self):
        doc = {
            "name": "mismatch",
            "pages": {"1": {}},
            "tables": [
                _make_table("#/tables/0", 1, [
                    ["Item", "Description", "Grade", "Unit", "Quantity", "Rate", "Amount"],
                    ["01.01", "Rounding", "Std", "ea", "0.10", "3.00", "0.30"],
                    ["01.02", "Bad Amt", "Std", "ea", "10.00", "100.00", "1005.00"],
                ]),
                _make_table("#/tables/1", 1, [
                    ["Description", "Amount"],
                    ["Subtotal", "1000.00"],
                    ["GST (18%)", "180.00"],
                    ["Grand Total", "1200.00"],
                ]),
            ],
            "texts": [],
        }
        res = normalize_docling_boq(doc)
        self.assertTrue(res["items"][0]["amount_valid"])
        self.assertEqual(res["items"][0]["calculated_amount"], "0.30")
        self.assertFalse(res["items"][1]["amount_valid"])
        self.assertEqual(res["items"][1]["amount_difference"], "5.00")
        self.assertFalse(res["summary"]["subtotal_valid"])
        self.assertTrue(res["summary"]["gst_valid"])
        self.assertFalse(res["summary"]["grand_total_valid"])
        self.assertIsNone(parse_decimal("NaN"))


if __name__ == "__main__":
    unittest.main()
