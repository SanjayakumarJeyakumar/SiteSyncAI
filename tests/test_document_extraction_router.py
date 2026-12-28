import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.document_extraction_router import (
    classify_page_metrics,
    decide_document_route,
    map_to_common_schema,
    reconcile_multipage_financials,
    route_and_extract_pdf,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLES = [
    ("Sample01", REPO_ROOT / "tests/ocr_samples/SiteSyncAI_Sample_01_BOQ.pdf", 5, True),
    ("DOC_A", REPO_ROOT / "tests/ocr_samples/generalization/doc_a_different_layout.pdf", 5, None),
    ("DOC_B", REPO_ROOT / "tests/ocr_samples/generalization/doc_b_complex_descriptions.pdf", 5, None),
    ("DOC_C", REPO_ROOT / "tests/ocr_samples/generalization/doc_c_multipage_boq.pdf", 6, True),
]


class TestDocumentExtractionRouter(unittest.TestCase):
    def test_classification_and_mixed_document_rejection(self):
        p_dig = classify_page_metrics(page_number=1, char_count=400, image_coverage=0.0)
        p_scan = classify_page_metrics(page_number=2, char_count=0, image_coverage=0.92)
        p_empty = classify_page_metrics(page_number=3, char_count=0, image_coverage=0.0)
        self.assertEqual(decide_document_route([p_dig]), "docling")
        self.assertEqual(decide_document_route([p_scan]), "paddleocr")
        self.assertEqual(decide_document_route([p_empty]), "EMPTY_DOCUMENT")
        self.assertEqual(decide_document_route([p_dig, p_scan]), "UNSUPPORTED_MIXED_DOCUMENT")
        # Digital page with single stray header text + full-page scan image -> scanned
        p_stray = classify_page_metrics(page_number=1, char_count=8, image_coverage=0.95)
        self.assertEqual(p_stray["classification"], "scanned")

    def test_error_handling_missing_empty_corrupt_and_missing_env(self):
        miss = route_and_extract_pdf(REPO_ROOT / "tests/does_not_exist.pdf")
        self.assertEqual(miss["document"]["extraction_status"], "FAILED")
        self.assertEqual(miss["error"]["code"], "FILE_NOT_FOUND")

        with tempfile.TemporaryDirectory() as tmp:
            empty_pdf = Path(tmp) / "empty.pdf"
            empty_pdf.write_bytes(b"")
            res_empty = route_and_extract_pdf(empty_pdf)
            self.assertEqual(res_empty["document"]["extraction_status"], "EMPTY_DOCUMENT")

            bad_pdf = Path(tmp) / "bad.pdf"
            bad_pdf.write_bytes(b"NOT A PDF")
            res_bad = route_and_extract_pdf(bad_pdf)
            self.assertEqual(res_bad["document"]["extraction_status"], "FAILED")
            self.assertEqual(res_bad["error"]["code"], "CORRUPT_PDF")

        res_env = route_and_extract_pdf(
            SAMPLES[0][1],
            docling_python=Path(r"C:\nonexistent\python.exe"),
        )
        self.assertEqual(res_env["document"]["extraction_status"], "FAILED")
        self.assertEqual(res_env["error"]["code"], "MISSING_PYTHON_ENV")

    def test_routes_all_four_digital_samples_end_to_end(self):
        for label, pdf_path, expected_items, expected_subtotal_ok in SAMPLES:
            with self.subTest(sample=label):
                res = route_and_extract_pdf(pdf_path, timeout_seconds=120)
                self.assertEqual(res["document"]["extraction_engine"], "docling")
                self.assertEqual(res["document"]["extraction_status"], "SUCCESS")
                self.assertEqual(len(res["items"]), expected_items)
                self.assertTrue(
                    all(c["valid"] is True for c in res["validation"]["quantity_rate_check"])
                )
                self.assertEqual(res["validation"]["subtotal_check"], expected_subtotal_ok)
                # Ensure every non-null item field carries provenance
                for it in res["items"]:
                    self.assertIsNotNone(it["provenance"]["amount"]["source_page"])
                    self.assertIsNotNone(it["provenance"]["amount"]["bbox"])
                    self.assertIn("regions", it["provenance"]["amount"])
                self.assertIn("summary_provenance", res["validation"])
                self.assertIn("page_results", res["validation"])

    def test_backward_compatible_schema_preserves_ocr_confidence_flags_and_polygons(self):
        raw = {
            "items": [
                {
                    "item": "1.1",
                    "description": "Line one line two",
                    "grade": "M25",
                    "unit": "Cum",
                    "quantity": "10.00",
                    "rate": "500.00",
                    "amount": "5000.00",
                    "calculated_amount": "5000.00",
                    "amount_difference": "0.00",
                    "amount_valid": True,
                    "average_ocr_confidence": 0.9912,
                    "heuristic_flags": ["wrapped_continuation"],
                    "needs_review": False,
                    "provenance": {
                        "description": [
                            {"region_id": 0, "page_number": 1, "text": "Line one", "confidence": 0.99, "bbox": [10, 20, 80, 35], "row_index": 2, "heuristic_flags": []},
                            {"region_id": 1, "page_number": 1, "text": "line two", "confidence": 0.98, "bbox": [10, 40, 75, 55], "row_index": 3, "heuristic_flags": ["wrapped_continuation"]},
                        ],
                        "amount": [
                            {"region_id": 2, "page_number": 1, "text": "5000.00", "confidence": 0.995, "bbox": [200, 20, 260, 35], "row_index": 2, "heuristic_flags": []},
                        ],
                    },
                }
            ],
            "summary": {
                "items_sum": "5000.00",
                "subtotal": "5000.00",
                "subtotal_valid": True,
                "gst_rate_pct": None,
                "gst_amount": None,
                "gst_valid": None,
                "grand_total": None,
                "grand_total_valid": None,
                "provenance": {"subtotal": [{"region_id": 9, "text": "5000.00"}]},
            },
            "warnings": [],
        }
        # Identity inverse matrix for deterministic check
        inv_m = [[1.0, 0.0, 5.0], [0.0, 1.0, 10.0]]
        polys = {1: [[[10, 20], [80, 20], [80, 35], [10, 35]], [[10, 40], [75, 40], [75, 55], [10, 55]], [[200, 20], [260, 20], [260, 35], [200, 35]]]}
        mapped = map_to_common_schema(
            raw,
            document_id="doc-1",
            filename="scan.pdf",
            page_count=1,
            engine="paddleocr",
            classification={"page_count": 1, "route": "paddleocr", "pages": [{"page_number": 1, "classification": "scanned", "deskew": {"applied": True}}]},
            page_polys_by_num=polys,
            page_inv_matrices={1: inv_m},
            page_results=[{"page_number": 1, "status": "ok"}],
        )
        it = mapped["items"][0]
        self.assertEqual(it["confidence"], {"average_ocr_confidence": 0.9912})
        self.assertEqual(it["flags"], ["wrapped_continuation"])
        self.assertEqual(len(it["provenance"]["description"]["regions"]), 2)
        self.assertEqual(it["provenance"]["description"]["regions"][0]["confidence"], 0.99)
        self.assertEqual(it["provenance"]["description"]["regions"][0]["original_polygon"][0], [15.0, 30.0])
        self.assertIn("subtotal", mapped["validation"]["summary_provenance"])
        self.assertEqual(mapped["validation"]["page_results"], [{"page_number": 1, "status": "ok"}])

    def test_scanned_page_error_isolation_and_no_false_empty_success(self):
        import pymupdf

        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "two_page_scan.pdf"
            doc = pymupdf.open()
            # Embed 1x1 white image covering each page so classify_pdf marks both scanned
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 10, 10), False)
            pix.clear_with(255)
            png_bytes = pix.tobytes("png")
            for _ in range(2):
                p = doc.new_page(width=595, height=842)
                p.insert_image(p.rect, stream=png_bytes)
            doc.save(str(pdf_path))
            doc.close()

            fake_py = Path(tmp) / "fake_python.exe"
            fake_py.write_bytes(b"")

            def _mock_run_partial(cmd, **kwargs):
                out_json = Path(cmd[5])
                img_name = Path(cmd[4]).name
                if img_name == "page_1.png":
                    payload = {
                        "ok": True,
                        "result": {"res": {"rec_texts": [], "rec_boxes": [], "rec_scores": []}},
                        "deskew": {"applied": False, "reason": "disabled"},
                        "deskew_seconds": 0.0,
                        "init_seconds": 0.1,
                        "ocr_seconds": 0.2,
                        "raw_region_count": 0,
                        "rss_mb": 100.0,
                    }
                    out_json.write_text(json.dumps(payload), encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                # Simulate invalid JSON on page 2
                out_json.write_text("{not valid json", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch("tests.document_extraction_router.subprocess.run", side_effect=_mock_run_partial):
                res = route_and_extract_pdf(pdf_path, paddle_python=fake_py, enable_deskew=False)
            self.assertEqual(res["document"]["extraction_status"], "PARTIAL_SUCCESS")
            self.assertEqual(res["error"]["code"], "PARTIAL_PAGE_FAILURE")
            self.assertEqual(res["error"]["failed_pages"], [2])
            self.assertEqual([p["status"] for p in res["validation"]["page_results"]], ["ok", "failed"])
            self.assertEqual(res["validation"]["page_results"][1]["error"]["code"], "INVALID_JSON")

            # All pages failing must return FAILED (never EMPTY_EXTRACTION)
            with mock.patch(
                "tests.document_extraction_router.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["fake"], timeout=5),
            ):
                res_all_fail = route_and_extract_pdf(pdf_path, paddle_python=fake_py, page_timeout_seconds=5)
            self.assertEqual(res_all_fail["document"]["extraction_status"], "FAILED")
            self.assertEqual(res_all_fail["document"]["outcome_code"], "SUBPROCESS_TIMEOUT")
            self.assertEqual(res_all_fail["error"]["code"], "SUBPROCESS_TIMEOUT")

            # Page 1 fails, Page 2 succeeds -> PARTIAL_SUCCESS with failed_pages=[1]
            def _mock_p1_fail_p2_ok(cmd, **kwargs):
                out_json = Path(cmd[5])
                if Path(cmd[4]).name == "page_1.png":
                    return subprocess.CompletedProcess(cmd, 1, "", "boom page 1")
                payload = {
                    "ok": True,
                    "result": {"res": {"rec_texts": ["random text"], "rec_boxes": [[10, 10, 100, 30]], "rec_scores": [0.95]}},
                    "deskew": {"applied": False, "reason": "below_threshold"},
                    "raw_region_count": 1,
                }
                out_json.write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch("tests.document_extraction_router.subprocess.run", side_effect=_mock_p1_fail_p2_ok):
                res_p1_fail = route_and_extract_pdf(pdf_path, paddle_python=fake_py)
            self.assertEqual(res_p1_fail["document"]["extraction_status"], "PARTIAL_SUCCESS")
            self.assertEqual(res_p1_fail["document"]["outcome_code"], "PARTIAL_EXTRACTION")
            self.assertEqual(res_p1_fail["error"]["failed_pages"], [1])
            self.assertEqual([p["status"] for p in res_p1_fail["validation"]["page_results"]], ["failed", "ok"])

            # Distinct zero-item outcome codes: OCR_NO_READABLE_TEXT vs BOQ_NOT_DETECTED
            def _mock_zero_regions(cmd, **kwargs):
                out_json = Path(cmd[5])
                out_json.write_text(
                    json.dumps({"ok": True, "result": {"res": {"rec_texts": [], "rec_boxes": [], "rec_scores": []}}, "deskew": {"applied": False, "reason": "below_threshold"}, "raw_region_count": 0}),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch("tests.document_extraction_router.subprocess.run", side_effect=_mock_zero_regions):
                r_no_text = route_and_extract_pdf(pdf_path, paddle_python=fake_py)
            self.assertEqual(r_no_text["document"]["extraction_status"], "EMPTY_EXTRACTION")
            self.assertEqual(r_no_text["document"]["outcome_code"], "OCR_NO_READABLE_TEXT")

            def _mock_unparsed_regions(cmd, **kwargs):
                out_json = Path(cmd[5])
                out_json.write_text(
                    json.dumps({"ok": True, "result": {"res": {"rec_texts": ["Memo"], "rec_boxes": [[10, 10, 50, 30]], "rec_scores": [0.99]}}, "deskew": {"applied": False, "reason": "below_threshold"}, "raw_region_count": 1}),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch("tests.document_extraction_router.subprocess.run", side_effect=_mock_unparsed_regions):
                r_no_boq = route_and_extract_pdf(pdf_path, paddle_python=fake_py)
            self.assertEqual(r_no_boq["document"]["extraction_status"], "EMPTY_EXTRACTION")
            self.assertEqual(r_no_boq["document"]["outcome_code"], "BOQ_NOT_DETECTED")

    def test_multipage_financial_reconciliation_diagnostics(self):
        # 1. Clean 2-page split BOQ with summary only on page 2 -> matches
        split_items = [
            {"item": "1.1", "page_number": 1, "amount": "100.00"},
            {"item": "1.2", "page_number": 2, "amount": "200.00"},
        ]
        split_sum = {"items_sum": "300.00", "subtotal": "300.00", "provenance": {"subtotal": [{"page_number": 2, "text": "300.00"}]}}
        rec_ok = reconcile_multipage_financials(split_items, split_sum)
        self.assertEqual(rec_ok["duplicate_item_codes"], [])
        self.assertFalse(rec_ok["duplicate_summary_detected"])
        self.assertEqual(rec_ok["summary_scope_status"], "single_page_matches_document")

        # 2. Stacked duplicate BOQ across 2 pages -> flags duplicate items & mismatch
        dup_items = [
            {"item": "1.1", "page_number": 1, "amount": "100.00"},
            {"item": "1.1", "page_number": 2, "amount": "100.00"},
        ]
        dup_sum = {"items_sum": "200.00", "subtotal": "100.00", "provenance": {"subtotal": [{"page_number": 1}, {"page_number": 2}]}}
        rec_dup = reconcile_multipage_financials(dup_items, dup_sum)
        self.assertEqual(rec_dup["duplicate_item_codes"], ["1.1"])
        self.assertTrue(rec_dup["duplicate_summary_detected"])
        self.assertEqual(rec_dup["summary_scope_status"], "duplicate_summaries_detected")

        # 3. Single-page summary does not match multi-page items sum -> mismatch warning
        mm_sum = {"items_sum": "300.00", "subtotal": "100.00", "provenance": {"subtotal": [{"page_number": 1}]}}
        rec_mm = reconcile_multipage_financials(split_items, mm_sum)
        self.assertEqual(rec_mm["summary_scope_status"], "single_page_mismatch_document")
        self.assertTrue(any("does not equal" in w for w in rec_mm["warnings"]))


if __name__ == "__main__":
    unittest.main()
