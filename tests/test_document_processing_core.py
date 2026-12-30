"""Phase 2 verification tests for `backend.services.document_processing` and CLI runners."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import pymupdf

from backend.services.document_processing import (
    ExtractionConfig,
    extract_document,
    run_json_subprocess,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DIGITAL_SAMPLES = [
    ("Sample01", REPO_ROOT / "tests/ocr_samples/SiteSyncAI_Sample_01_BOQ.pdf", 5, "2252450.00", True),
    ("DOC_A", REPO_ROOT / "tests/ocr_samples/generalization/doc_a_different_layout.pdf", 5, "1326032.50", None),
    ("DOC_B", REPO_ROOT / "tests/ocr_samples/generalization/doc_b_complex_descriptions.pdf", 5, "2609600.00", None),
    ("DOC_C", REPO_ROOT / "tests/ocr_samples/generalization/doc_c_multipage_boq.pdf", 6, "1410000.00", True),
]


def _pid_alive(pid: int) -> bool:
    try:
        import psutil

        if not psutil.pid_exists(pid):
            return False
        p = psutil.Process(pid)
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


class TestDocumentProcessingCore(unittest.TestCase):
    def test_clean_imports_without_heavy_cross_env_deps(self):
        # Fresh check ensures importing extraction core pulls in zero Docling/PaddleOCR modules.
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, backend.services.document_processing; "
                "bad=[m for m in ('docling','paddle','paddleocr','paddlex','cv2') if m in sys.modules]; "
                "assert not bad, f'Unexpected imports: {bad}'; print('CLEAN')",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("CLEAN", proc.stdout)

    def test_process_tree_termination_on_timeout_kills_descendant(self):
        parent_code = (
            "import pathlib, subprocess, sys, time\n"
            "pid_file = pathlib.Path(sys.argv[1])\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "pid_file.write_text(str(child.pid), encoding='utf-8')\n"
            "time.sleep(60)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "child.pid"
            out_json = Path(tmp) / "out.json"
            t0 = time.perf_counter()
            outcome = run_json_subprocess(
                [sys.executable, "-c", parent_code, str(pid_file)],
                output_json_path=out_json,
                timeout_seconds=1.5,
            )
            elapsed = time.perf_counter() - t0
            self.assertFalse(outcome.ok)
            self.assertTrue(outcome.timed_out)
            self.assertEqual(outcome.error_code, "SUBPROCESS_TIMEOUT")
            self.assertLess(elapsed, 15.0)
            self.assertTrue(pid_file.is_file(), "Child PID file was not written before timeout.")
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # Give OS a brief beat to finish reaping after taskkill /T /F.
            deadline = time.perf_counter() + 3.0
            while time.perf_counter() < deadline and _pid_alive(child_pid):
                time.sleep(0.1)
            self.assertFalse(_pid_alive(child_pid), f"Child PID {child_pid} survived process-tree kill!")

    def test_cancel_event_terminates_running_process_tree(self):
        code = "import pathlib, subprocess, sys, time; c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); pathlib.Path(sys.argv[1]).write_text(str(c.pid)); time.sleep(60)"
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "child.pid"
            cancel = threading.Event()

            def _trigger() -> None:
                deadline = time.perf_counter() + 5.0
                while time.perf_counter() < deadline and not pid_file.is_file():
                    time.sleep(0.05)
                cancel.set()

            t = threading.Thread(target=_trigger, daemon=True)
            t.start()
            outcome = run_json_subprocess(
                [sys.executable, "-c", code, str(pid_file)],
                output_json_path=Path(tmp) / "out.json",
                timeout_seconds=30.0,
                cancel_event=cancel,
            )
            t.join(timeout=2.0)
            self.assertFalse(outcome.ok)
            self.assertTrue(outcome.cancelled)
            self.assertEqual(outcome.error_code, "SUBPROCESS_CANCELLED")
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            self.assertFalse(_pid_alive(child_pid))

    def test_pdf_safety_guards_corrupt_blank_encrypted_limits_and_mixed(self):
        miss = extract_document(REPO_ROOT / "tests/missing_file.pdf")
        self.assertEqual(miss["document"]["extraction_status"], "FAILED")
        self.assertEqual(miss["error"]["code"], "FILE_NOT_FOUND")

        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.pdf"
            empty.write_bytes(b"")
            self.assertEqual(extract_document(empty)["document"]["extraction_status"], "EMPTY_DOCUMENT")

            bad = Path(tmp) / "bad.pdf"
            bad.write_bytes(b"NOT_A_PDF")
            self.assertEqual(extract_document(bad)["error"]["code"], "CORRUPT_PDF")

            # Encrypted PDF rejected before spawning any runner
            enc = Path(tmp) / "encrypted.pdf"
            d = pymupdf.open()
            d.new_page(width=595, height=842).insert_text((50, 50), "Secret " * 20)
            d.save(str(enc), encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
            d.close()
            self.assertEqual(extract_document(enc)["error"]["code"], "PDF_ENCRYPTED")

            # Max bytes guard
            res_big = extract_document(DIGITAL_SAMPLES[0][1], config=ExtractionConfig(max_pdf_bytes=100))
            self.assertEqual(res_big["error"]["code"], "PDF_TOO_LARGE")

            # Max pages guard
            res_pgs = extract_document(DIGITAL_SAMPLES[3][1], config=ExtractionConfig(max_pdf_pages=1))
            self.assertEqual(res_pgs["error"]["code"], "TOO_MANY_PAGES")

            # Mixed digital + scanned routed via hybrid per-page pipeline (Phase 7B)
            mx = Path(tmp) / "mixed.pdf"
            dm = pymupdf.open()
            s1 = pymupdf.open(str(DIGITAL_SAMPLES[0][1]))
            dm.insert_pdf(s1)
            s1.close()
            s2 = pymupdf.open(str(REPO_ROOT / "tests/ocr_samples/synthetic_scanned_boq/synthetic_boq_clean.pdf"))
            dm.insert_pdf(s2)
            s2.close()
            dm.save(str(mx))
            dm.close()
            from backend.services.document_processing.pdf_inspector import classify_pdf
            cls_mx = classify_pdf(mx)
            self.assertEqual(cls_mx["route"], "hybrid")
            self.assertEqual(cls_mx["page_count"], 2)
            self.assertEqual(cls_mx["pages"][0]["classification"], "digital")
            self.assertEqual(cls_mx["pages"][1]["classification"], "scanned")

    def test_partial_page_failure_and_outcome_codes_mocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "two_page_scan.pdf"
            doc = pymupdf.open()
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 10, 10), False)
            pix.clear_with(255)
            png_bytes = pix.tobytes("png")
            for _ in range(2):
                p = doc.new_page(width=595, height=842)
                p.insert_image(p.rect, stream=png_bytes)
            doc.save(str(pdf_path))
            doc.close()

            fake_py = Path(tmp) / "fake_paddle.exe"
            fake_py.write_bytes(b"")
            cfg = ExtractionConfig(paddle_python=fake_py)

            from backend.services.document_processing.subprocess_runner import SubprocessOutcome

            calls = {"n": 0}

            def _p1_fail_p2_ok(cmd, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    return SubprocessOutcome(ok=False, error_code="SUBPROCESS_FAILED", error_message="boom", returncode=1)
                return SubprocessOutcome(
                    ok=True,
                    payload={
                        "ok": True,
                        "result": {"res": {"rec_texts": ["Memo"], "rec_boxes": [[10, 10, 50, 30]], "rec_scores": [0.99]}},
                        "deskew": {"applied": False, "reason": "below_threshold"},
                        "raw_region_count": 1,
                    },
                )

            with mock.patch("backend.services.document_processing.extraction_service.run_json_subprocess", side_effect=_p1_fail_p2_ok):
                r = extract_document(pdf_path, config=cfg)
            self.assertEqual(r["document"]["extraction_status"], "PARTIAL_SUCCESS")
            self.assertEqual(r["document"]["outcome_code"], "PARTIAL_EXTRACTION")
            self.assertEqual(r["error"]["failed_pages"], [1])

            # All fail -> FAILED (never EMPTY_EXTRACTION)
            with mock.patch(
                "backend.services.document_processing.extraction_service.run_json_subprocess",
                return_value=SubprocessOutcome(ok=False, error_code="SUBPROCESS_TIMEOUT", timed_out=True, error_message="timeout"),
            ):
                r_all = extract_document(pdf_path, config=cfg)
            self.assertEqual(r_all["document"]["extraction_status"], "FAILED")
            self.assertEqual(r_all["document"]["outcome_code"], "SUBPROCESS_TIMEOUT")

    def test_digital_samples_end_to_end_parity_via_docling_runner(self):
        for label, pdf_path, exp_items, exp_sum, exp_sub_ok in DIGITAL_SAMPLES:
            with self.subTest(sample=label):
                res = extract_document(pdf_path, config=ExtractionConfig(digital_timeout_seconds=120))
                self.assertEqual(res["document"]["extraction_engine"], "docling")
                self.assertEqual(res["document"]["extraction_status"], "SUCCESS")
                self.assertEqual(res["document"]["outcome_code"], "BOQ_EXTRACTED")
                self.assertEqual(len(res["items"]), exp_items)
                self.assertEqual(res["summary"]["items_sum"], exp_sum)
                self.assertEqual(res["validation"]["subtotal_check"], exp_sub_ok)
                self.assertTrue(all(c["valid"] is True for c in res["validation"]["quantity_rate_check"]))
                self.assertTrue(len(res["validation"]["page_results"]) >= 1)
                for p in res["validation"]["page_results"]:
                    self.assertNotIn("raw_region_count", p)
                    self.assertIn("has_readable_content", p)
                self.assertTrue(any(p["has_readable_content"] for p in res["validation"]["page_results"]))
                for it in res["items"]:
                    self.assertIsNotNone(it["provenance"]["amount"]["source_page"])
                    self.assertIsNotNone(it["provenance"]["amount"]["bbox"])

    def test_digital_outcome_classification_and_zero_ocr_regions(self):
        from backend.services.document_processing.subprocess_runner import SubprocessOutcome

        with tempfile.TemporaryDirectory() as tmp:
            # Digital PDF fixture (enough embedded text to classify as digital)
            dig_pdf = Path(tmp) / "spec.pdf"
            d = pymupdf.open()
            p = d.new_page(width=595, height=842)
            p.insert_text((50, 72), "Concrete specification per IS 456 M25 grade cement. " * 4)
            d.save(str(dig_pdf))
            d.close()

            fake_docling = Path(tmp) / "fake_docling.exe"
            fake_docling.write_bytes(b"")
            cfg_dig = ExtractionConfig(docling_python=fake_docling)

            # 1. Digital spec with readable text (no BOQ items) -> BOQ_NOT_DETECTED
            spec_payload = {
                "ok": True,
                "document": {
                    "texts": [{"text": "Concrete specification per IS 456.", "prov": [{"page_no": 1}]}],
                    "tables": [],
                },
            }
            with mock.patch(
                "backend.services.document_processing.extraction_service.run_json_subprocess",
                return_value=SubprocessOutcome(ok=True, payload=spec_payload),
            ):
                r_spec = extract_document(dig_pdf, config=cfg_dig)
            self.assertEqual(r_spec["document"]["extraction_engine"], "docling")
            self.assertEqual(r_spec["document"]["extraction_status"], "EMPTY_EXTRACTION")
            self.assertEqual(r_spec["document"]["outcome_code"], "BOQ_NOT_DETECTED")
            self.assertEqual(len(r_spec["items"]), 0)
            pr = r_spec["validation"]["page_results"]
            self.assertEqual(len(pr), 1)
            self.assertNotIn("raw_region_count", pr[0])
            self.assertEqual(pr[0]["text_element_count"], 1)
            self.assertGreater(pr[0]["text_char_count"], 0)
            self.assertTrue(pr[0]["has_readable_content"])

            # 2. Digital doc with non-BOQ table only (no texts) -> BOQ_NOT_DETECTED
            tbl_only_payload = {
                "ok": True,
                "document": {
                    "texts": [],
                    "tables": [
                        {
                            "prov": [{"page_no": 1}],
                            "data": {"table_cells": [{"text": "Clause"}, {"text": "Requirement"}]},
                        }
                    ],
                },
            }
            with mock.patch(
                "backend.services.document_processing.extraction_service.run_json_subprocess",
                return_value=SubprocessOutcome(ok=True, payload=tbl_only_payload),
            ):
                r_tbl = extract_document(dig_pdf, config=cfg_dig)
            self.assertEqual(r_tbl["document"]["extraction_status"], "EMPTY_EXTRACTION")
            self.assertEqual(r_tbl["document"]["outcome_code"], "BOQ_NOT_DETECTED")
            self.assertEqual(r_tbl["validation"]["page_results"][0]["table_count"], 1)
            self.assertEqual(r_tbl["validation"]["page_results"][0]["table_cell_count"], 2)
            self.assertTrue(r_tbl["validation"]["page_results"][0]["has_readable_content"])

            # 3. Digital doc with zero extractable text and zero tables -> NO_EXTRACTABLE_TEXT
            empty_docling_payload = {"ok": True, "document": {"texts": [], "tables": []}}
            with mock.patch(
                "backend.services.document_processing.extraction_service.run_json_subprocess",
                return_value=SubprocessOutcome(ok=True, payload=empty_docling_payload),
            ):
                r_empty = extract_document(dig_pdf, config=cfg_dig)
            self.assertEqual(r_empty["document"]["extraction_status"], "EMPTY_EXTRACTION")
            self.assertEqual(r_empty["document"]["outcome_code"], "NO_EXTRACTABLE_TEXT")
            self.assertNotIn("raw_region_count", r_empty["validation"]["page_results"][0])
            self.assertFalse(r_empty["validation"]["page_results"][0]["has_readable_content"])

            # 4. Scanned PDF with zero OCR regions -> OCR_NO_READABLE_TEXT
            scan_pdf = Path(tmp) / "blank_scan.pdf"
            sd = pymupdf.open()
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 10, 10), False)
            pix.clear_with(255)
            sp = sd.new_page(width=595, height=842)
            sp.insert_image(sp.rect, stream=pix.tobytes("png"))
            sd.save(str(scan_pdf))
            sd.close()

            fake_paddle = Path(tmp) / "fake_paddle.exe"
            fake_paddle.write_bytes(b"")
            cfg_scan = ExtractionConfig(paddle_python=fake_paddle)
            zero_ocr_payload = {
                "ok": True,
                "result": {"res": {"rec_texts": [], "rec_boxes": [], "rec_scores": []}},
                "deskew": {"applied": False, "reason": "insufficient_lines"},
                "raw_region_count": 0,
            }
            with mock.patch(
                "backend.services.document_processing.extraction_service.run_json_subprocess",
                return_value=SubprocessOutcome(ok=True, payload=zero_ocr_payload),
            ):
                r_scan = extract_document(scan_pdf, config=cfg_scan)
            self.assertEqual(r_scan["document"]["extraction_engine"], "paddleocr")
            self.assertEqual(r_scan["document"]["extraction_status"], "EMPTY_EXTRACTION")
            self.assertEqual(r_scan["document"]["outcome_code"], "OCR_NO_READABLE_TEXT")
            self.assertEqual(r_scan["validation"]["page_results"][0]["raw_region_count"], 0)


if __name__ == "__main__":
    unittest.main()
