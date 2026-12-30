"""Phase 7B unit tests: full-page content retention and mixed digital/scanned PDF routing."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock
from uuid import uuid4

import pymupdf

from backend.models.document import DocumentExtractionMethod
from backend.services.document_job_service import build_document_pages_from_extraction
from backend.services.document_processing import ExtractionConfig, extract_document
from backend.services.document_processing.page_content import (
    extract_docling_page_contents,
    extract_paddleocr_page_content,
    remap_docling_page_numbers,
)
from backend.services.document_processing.pdf_inspector import classify_pdf
from backend.services.document_processing.subprocess_runner import SubprocessOutcome


def _make_blank_png_bytes() -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 12, 12), False)
    pix.clear_with(255)
    return pix.tobytes("png")


def _make_mixed_pdf(path: Path) -> None:
    """Create a 4-page PDF: p1=digital, p2=empty, p3=scanned, p4=digital."""
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((50, 72), "Technical Specification Clause 1.1 Concrete Grade M25. " * 3)
    p1.draw_rect(pymupdf.Rect(40, 40, 550, 200))

    doc.new_page(width=595, height=842)  # p2: empty

    p3 = doc.new_page(width=842, height=595)  # landscape scanned
    p3.insert_image(p3.rect, stream=_make_blank_png_bytes())

    p4 = doc.new_page(width=595, height=842)
    p4.insert_text((50, 72), "Invoice No INV-2026-01 GSTIN 29ABCDE1234F1Z5 Total Due. " * 3)

    doc.save(str(path))
    doc.close()


class TestPhase7BContentRetention(unittest.TestCase):
    def test_classify_pdf_retains_dimensions_orientation_and_vectors(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "mixed.pdf"
            _make_mixed_pdf(pdf)
            cls = classify_pdf(pdf)
            self.assertEqual(cls["route"], "hybrid")
            self.assertEqual(cls["page_count"], 4)
            self.assertEqual(cls["pages"][0]["classification"], "digital")
            self.assertEqual(cls["pages"][0]["orientation"], "portrait")
            self.assertGreaterEqual(cls["pages"][0]["vector_path_count"], 1)
            self.assertEqual(cls["pages"][1]["classification"], "empty")
            self.assertEqual(cls["pages"][2]["classification"], "scanned")
            self.assertEqual(cls["pages"][2]["orientation"], "landscape")
            self.assertEqual(cls["pages"][3]["classification"], "digital")

    def test_remap_docling_page_numbers_preserves_original_pages(self):
        doc_dict = {
            "texts": [
                {"text": "Header A", "label": "title", "prov": [{"page_no": 1, "bbox": {"l": 10, "t": 10, "r": 100, "b": 30}}]},
                {"text": "Header B", "label": "title", "prov": [{"page_no": 2, "bbox": {"l": 10, "t": 10, "r": 100, "b": 30}}]},
            ],
            "tables": [
                {
                    "self_ref": "#/tables/0",
                    "prov": [{"page_no": 2, "bbox": {"l": 10, "t": 50, "r": 400, "b": 200}}],
                    "data": {
                        "grid": [
                            [{"text": "Item", "column_header": True}, {"text": "Amount", "column_header": True}],
                            [{"text": "Concrete", "column_header": False}, {"text": "5000.00", "column_header": False}],
                        ]
                    },
                }
            ],
        }
        remapped = remap_docling_page_numbers(doc_dict, {1: 1, 2: 4})
        cls_pages = [
            {"page_number": 1, "char_count": 100, "image_coverage": 0.0, "page_width_pt": 595, "page_height_pt": 842, "orientation": "portrait"},
            {"page_number": 4, "char_count": 120, "image_coverage": 0.0, "page_width_pt": 595, "page_height_pt": 842, "orientation": "portrait"},
        ]
        out = extract_docling_page_contents(remapped, cls_pages, target_page_numbers={1, 4})
        self.assertEqual(sorted(out.keys()), [1, 4])
        self.assertIn("Header A", out[1]["raw_text"])
        self.assertIn("Header B", out[4]["raw_text"])
        self.assertIn("Concrete | 5000.00", out[4]["raw_text"])
        self.assertEqual(out[4]["tables"][0]["headers"], ["Item", "Amount"])
        self.assertEqual(out[4]["tables"][0]["rows"], [["Item", "Amount"], ["Concrete", "5000.00"]])
        self.assertEqual(out[4]["tables"][0]["row_count"], 2)
        self.assertEqual(out[4]["tables"][0]["col_count"], 2)

    def test_paddleocr_page_content_preserves_full_text_conf_and_polygons(self):
        cls_page = {
            "page_number": 3,
            "char_count": 0,
            "image_coverage": 0.99,
            "page_width_pt": 842.0,
            "page_height_pt": 595.0,
            "orientation": "landscape",
            "rotation_deg": 0,
        }
        res_json = {
            "res": {
                "rec_texts": ["DRAWING A-101", "GROUND FLOOR PLAN"],
                "rec_scores": [0.95, 0.85],
                "rec_boxes": [[100, 50, 300, 80], [100, 90, 400, 120]],
                "rec_polys": [[[100, 50], [300, 50], [300, 80], [100, 80]], [[100, 90], [400, 90], [400, 120], [100, 120]]],
            }
        }
        rec = extract_paddleocr_page_content(
            cls_page,
            res_json,
            deskew_meta={"applied": True, "inverse_matrix_2x3": [[1.0, 0.0, 5.0], [0.0, 1.0, -2.0]]},
            render_dpi=300,
        )
        self.assertEqual(rec["page_number"], 3)
        self.assertEqual(rec["extraction_method"], "ocr")
        self.assertEqual(rec["raw_text"], "DRAWING A-101\nGROUND FLOOR PLAN")
        self.assertEqual(rec["ocr_confidence"], 0.9)
        self.assertEqual(len(rec["text_blocks"]), 2)
        self.assertEqual(rec["text_blocks"][0]["original_polygon"][0], [105.0, 48.0])
        self.assertEqual(rec["render_metadata"]["render_dpi"], 300)

    def test_hybrid_routing_preserves_page_numbers_and_handles_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "mixed.pdf"
            _make_mixed_pdf(pdf)
            fake_docling = Path(tmp) / "fake_docling.exe"
            fake_paddle = Path(tmp) / "fake_paddle.exe"
            fake_docling.write_bytes(b"")
            fake_paddle.write_bytes(b"")
            cfg = ExtractionConfig(docling_python=fake_docling, paddle_python=fake_paddle)

            def _mock_runner(cmd, **kwargs):
                if "docling_runner" in str(cmd[1]):
                    return SubprocessOutcome(
                        ok=True,
                        payload={
                            "ok": True,
                            "document": {
                                "texts": [
                                    {"text": "Spec text p1", "label": "text", "prov": [{"page_no": 1}]},
                                    {"text": "Invoice text p4", "label": "text", "prov": [{"page_no": 2}]},
                                ],
                                "tables": [],
                            },
                        },
                    )
                return SubprocessOutcome(
                    ok=True,
                    payload={
                        "ok": True,
                        "result": {"res": {"rec_texts": ["Scanned drawing A-102"], "rec_scores": [0.92], "rec_boxes": [[1, 2, 30, 40]]}},
                        "deskew": {"applied": False, "reason": "below_threshold"},
                        "raw_region_count": 1,
                    },
                )

            with mock.patch(
                "backend.services.document_processing.extraction_service.run_json_subprocess",
                side_effect=_mock_runner,
            ):
                res = extract_document(pdf, config=cfg)

            self.assertEqual(res["document"]["extraction_engine"], "hybrid")
            self.assertEqual(res["document"]["outcome_code"], "BOQ_NOT_DETECTED")
            self.assertEqual([p["page_number"] for p in res["pages"]], [1, 2, 3, 4])
            self.assertEqual(res["pages"][0]["raw_text"], "Spec text p1")
            self.assertEqual(res["pages"][0]["extraction_method"], "digital_text")
            self.assertEqual(res["pages"][1]["status"], "skipped_empty")
            self.assertIsNone(res["pages"][1]["raw_text"])
            self.assertEqual(res["pages"][2]["raw_text"], "Scanned drawing A-102")
            self.assertEqual(res["pages"][2]["extraction_method"], "ocr")
            self.assertEqual(res["pages"][2]["ocr_confidence"], 0.92)
            self.assertEqual(res["pages"][3]["raw_text"], "Invoice text p4")

            # Verify DocumentPage ORM builder keeps full non-BOQ text and layout metadata
            orm_pages = build_document_pages_from_extraction(res, document_version_id=uuid4())
            self.assertEqual([op.unit_index for op in orm_pages], [1, 2, 3, 4])
            self.assertEqual(orm_pages[0].raw_text, "Spec text p1")
            self.assertEqual(orm_pages[0].extraction_method, DocumentExtractionMethod.DIGITAL_TEXT)
            self.assertIsNone(orm_pages[0].extraction_confidence)
            self.assertEqual(orm_pages[1].metadata_json["status"], "skipped_empty")
            self.assertEqual(orm_pages[2].raw_text, "Scanned drawing A-102")
            self.assertEqual(orm_pages[2].extraction_method, DocumentExtractionMethod.OCR)
            self.assertEqual(orm_pages[2].extraction_confidence, 0.92)
            self.assertEqual(orm_pages[2].metadata_json["orientation"], "landscape")
            self.assertEqual(orm_pages[3].raw_text, "Invoice text p4")

    def test_hybrid_partial_failure_keeps_successful_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "mixed.pdf"
            _make_mixed_pdf(pdf)
            fake_docling = Path(tmp) / "fake_docling.exe"
            fake_paddle = Path(tmp) / "fake_paddle.exe"
            fake_docling.write_bytes(b"")
            fake_paddle.write_bytes(b"")
            cfg = ExtractionConfig(docling_python=fake_docling, paddle_python=fake_paddle)

            def _mock_runner(cmd, **kwargs):
                if "docling_runner" in str(cmd[1]):
                    return SubprocessOutcome(
                        ok=True,
                        payload={
                            "ok": True,
                            "document": {
                                "texts": [
                                    {"text": "Spec ok", "label": "text", "prov": [{"page_no": 1}]},
                                    {"text": "Inv ok", "label": "text", "prov": [{"page_no": 2}]},
                                ],
                                "tables": [],
                            },
                        },
                    )
                return SubprocessOutcome(ok=False, error_code="SUBPROCESS_TIMEOUT", timed_out=True, error_message="timeout")

            with mock.patch(
                "backend.services.document_processing.extraction_service.run_json_subprocess",
                side_effect=_mock_runner,
            ):
                res = extract_document(pdf, config=cfg)

            self.assertEqual(res["document"]["extraction_status"], "PARTIAL_SUCCESS")
            self.assertEqual(res["document"]["outcome_code"], "PARTIAL_EXTRACTION")
            self.assertEqual(res["error"]["failed_pages"], [3])
            self.assertEqual(res["pages"][0]["raw_text"], "Spec ok")
            self.assertEqual(res["pages"][2]["status"], "timeout")
            self.assertEqual(res["pages"][3]["raw_text"], "Inv ok")


if __name__ == "__main__":
    unittest.main()
