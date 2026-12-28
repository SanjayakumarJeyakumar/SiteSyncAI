"""Unit tests for Lesson 5.4 annotation validator and evaluation metrics framework."""

from __future__ import annotations

import copy
from pathlib import Path
import tempfile
import unittest

from tests.ocr_validation_framework import (
    bbox_localization_metrics,
    character_error_rate,
    evaluate_boq_prediction,
    load_annotation_json,
    validate_annotation,
    word_error_rate,
)


def _field(orig: str | None, norm: str | None, bbox: list[float] | None = None) -> dict:
    return {
        "original_text": orig,
        "normalized_value": norm,
        "bbox": bbox,
        "annotation_confidence": 1.0,
        "review_status": "reviewed",
    }


def _valid_annotation(*, origin: str = "synthetic_rasterized") -> dict:
    return {
        "schema_version": "1.0.0",
        "document_id": "UNIT-TEST-001",
        "document_origin": origin,
        "document_type": "BOQ",
        "page_count": 1,
        "review_status": "reviewed",
        "pages": [{"page_number": 1, "width_px": 1000, "height_px": 1400, "dpi": 300, "rotation_deg": 0.0, "scan_quality": "clean"}],
        "items": [
            {
                "page_number": 1,
                "item_code": _field("1.1", "1.1", [50, 200, 100, 230]),
                "description": _field("PCC bedding", "PCC bedding", [120, 200, 400, 230]),
                "grade": _field("M15", "M15", [410, 200, 470, 230]),
                "unit": _field("Cum", "Cum", [480, 200, 530, 230]),
                "quantity": _field("10.00", "10.00", [550, 200, 620, 230]),
                "rate": _field("₹5,000.00", "5000.00", [650, 200, 760, 230]),
                "amount": _field("₹50,000.00", "50000.00", [790, 200, 920, 230]),
                "review_status": "reviewed",
            }
        ],
        "summary": {
            "subtotal": _field("50,000.00", "50000.00", [790, 300, 920, 330]),
            "gst_rate_pct": _field("18%", "18", None),
            "gst_amount": _field("9,000.00", "9000.00", [790, 340, 920, 370]),
            "grand_total": _field("59,000.00", "59000.00", [790, 380, 920, 410]),
        },
    }


class TestOCRValidationFramework(unittest.TestCase):
    def test_valid_annotation_and_original_vs_normalized_separation(self):
        ann = _valid_annotation()
        res = validate_annotation(ann)
        self.assertTrue(res["valid"], res["errors"])
        self.assertEqual(ann["items"][0]["rate"]["original_text"], "₹5,000.00")
        self.assertEqual(ann["items"][0]["rate"]["normalized_value"], "5000.00")

    def test_invalid_json_file_handled(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{broken", encoding="utf-8")
            data, errs = load_annotation_json(bad)
            self.assertIsNone(data)
            self.assertTrue(errs)

    def test_validation_catches_all_required_defect_classes(self):
        # Missing required top-level field
        miss = _valid_annotation()
        del miss["summary"]
        self.assertFalse(validate_annotation(miss)["valid"])

        # Duplicate item code
        dup = _valid_annotation()
        dup["items"].append(copy.deepcopy(dup["items"][0]))
        self.assertTrue(any("duplicate item_code" in e for e in validate_annotation(dup)["errors"]))

        # Invalid numeric value
        bad_num = _valid_annotation()
        bad_num["items"][0]["rate"]["normalized_value"] = "NOT_A_NUMBER"
        self.assertTrue(any("invalid numeric" in e for e in validate_annotation(bad_num)["errors"]))

        # Incorrect page reference
        bad_pg = _valid_annotation()
        bad_pg["items"][0]["page_number"] = 3
        self.assertTrue(any("invalid page_number" in e for e in validate_annotation(bad_pg)["errors"]))

        # Out-of-bounds / inverted bbox
        bad_box = _valid_annotation()
        bad_box["items"][0]["amount"]["bbox"] = [900, 200, 1200, 230]
        self.assertTrue(any("exceeds page bounds" in e for e in validate_annotation(bad_box)["errors"]))
        bad_box2 = _valid_annotation()
        bad_box2["items"][0]["amount"]["bbox"] = [500, 200, 400, 230]
        self.assertTrue(any("invalid bbox" in e for e in validate_annotation(bad_box2)["errors"]))

        # Inconsistent financial totals (qty*rate != amount & grand total mismatch)
        bad_fin = _valid_annotation()
        bad_fin["items"][0]["amount"]["normalized_value"] = "49000.00"
        bad_fin["summary"]["grand_total"]["normalized_value"] = "60000.00"
        errs = validate_annotation(bad_fin)["errors"]
        self.assertTrue(any("qty*rate" in e for e in errs))
        self.assertTrue(any("subtotal" in e for e in errs))
        self.assertTrue(any("grand_total" in e for e in errs))

    def test_text_and_bbox_metrics(self):
        self.assertEqual(character_error_rate("concrete", "concrete"), 0.0)
        self.assertAlmostEqual(character_error_rate("cat", "cut"), 1 / 3, places=5)
        self.assertAlmostEqual(word_error_rate("plain cement concrete", "plain cement sand"), 1 / 3, places=5)
        bm = bbox_localization_metrics([0, 0, 100, 100], [0, 0, 100, 100])
        self.assertEqual(bm["iou"], 1.0)
        self.assertEqual(bm["center_error_px"], 0.0)
        bm2 = bbox_localization_metrics([0, 0, 100, 100], [50, 0, 150, 100])
        self.assertAlmostEqual(bm2["iou"], 5000 / 15000, places=5)
        self.assertEqual(bm2["center_error_px"], 50.0)

    def test_refuses_real_world_metrics_on_synthetic_data_by_default(self):
        ann = _valid_annotation(origin="synthetic_rasterized")
        pred = {"items": [], "summary": {}}
        with self.assertRaises(ValueError):
            evaluate_boq_prediction(ann, pred)

    def test_evaluate_boq_prediction_with_explicit_synthetic_opt_in(self):
        ann = _valid_annotation(origin="synthetic_rasterized")
        pred = {
            "items": [
                {
                    "item": "1.1",
                    "description": "PCC bedding",
                    "grade": "M15",
                    "unit": "Cum",
                    "quantity": "10.00",
                    "rate": "5000.00",
                    "amount": "50000.00",
                    "provenance": {"description": {"bbox": [120, 200, 400, 230]}},
                }
            ],
            "summary": {
                "subtotal": "50000.00",
                "gst_rate_pct": "18",
                "gst_amount": "9000.00",
                "grand_total": "59000.00",
            },
        }
        res = evaluate_boq_prediction(ann, pred, runtime_seconds=40.0, allow_synthetic=True)
        self.assertEqual(res["item_extraction"]["precision"], 1.0)
        self.assertEqual(res["item_extraction"]["recall"], 1.0)
        self.assertEqual(res["text_metrics"]["mean_cer"], 0.0)
        self.assertEqual(res["bbox_metrics"]["mean_iou"], 1.0)
        self.assertTrue(all(v is True for v in res["financial_reconciliation"].values()))
        self.assertEqual(res["runtime_seconds_per_page"], 40.0)


if __name__ == "__main__":
    unittest.main()
