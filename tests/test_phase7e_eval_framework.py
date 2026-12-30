"""Phase 7E tests verifying the document classification evaluation framework.

All test inputs here are SYNTHETIC software test fixtures — they verify metric
calculations, leakage detection, abstention vs misclassification separation, and
anti-contamination safeguards. They MUST NOT be cited as real-world accuracy.
"""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from tests.doc_classification_eval import (
    evaluate_classification,
    split_by_document_id,
    validate_page_annotation,
    verify_no_split_leakage,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _ann(doc_id: str, pnum: int, true_cat: str, text: str, *, origin: str = "synthetic", status: str = "reviewed", **extra_page) -> dict:
    return {
        "dataset_version": "1.0.0",
        "document_id": doc_id,
        "page_number": pnum,
        "origin": origin,
        "true_category": true_cat,
        "review_status": status,
        "annotation_notes": "synthetic test case",
        "page_payload": {
            "page_number": pnum,
            "status": "ok",
            "raw_text": text,
            "text_blocks": [],
            "tables": extra_page.get("tables", []),
            "orientation": extra_page.get("orientation", "portrait"),
            "vector_path_count": extra_page.get("vector_path_count", 0),
            "extraction_method": extra_page.get("extraction_method", "digital_text"),
            "ocr_confidence": extra_page.get("ocr_confidence"),
        },
    }


class TestPhase7EEvalFramework(unittest.TestCase):
    def test_document_id_splitting_is_deterministic_and_disjoint(self):
        docs = [f"DOC_{i:02d}" for i in range(10)]
        s1 = split_by_document_id(docs, seed=42)
        s2 = split_by_document_id(docs, seed=42)
        self.assertEqual(s1, s2)
        verify_no_split_leakage(s1)
        self.assertEqual(len(s1["dev"]) + len(s1["val"]) + len(s1["test"]), 10)
        with self.assertRaises(ValueError):
            verify_no_split_leakage({"dev": ["DOC_01"], "test": ["DOC_01"]})

    def test_annotation_validation_rejects_needs_review_as_ground_truth(self):
        bad = _ann("D1", 1, "NEEDS_REVIEW", "text")
        errs = validate_page_annotation(bad)
        self.assertTrue(any("NEEDS_REVIEW" in e for e in errs))

    def test_anti_contamination_blocks_synthetic_and_unreviewed_by_default(self):
        syn = [_ann("D1", 1, "BOQ", "Bill of Quantities\nQuantity Rate Amount", origin="synthetic")]
        with self.assertRaises(ValueError):
            evaluate_classification(syn, allow_synthetic=False)

        unrev = [_ann("D1", 1, "BOQ", "Bill of Quantities\nQuantity Rate Amount", origin="genuine_digital", status="draft")]
        with self.assertRaises(ValueError):
            evaluate_classification(unrev, allow_synthetic=False)

    def test_metrics_separate_abstention_from_misclassification_and_capture_errors(self):
        dataset = [
            _ann("D1", 1, "BOQ", "BILL OF QUANTITIES\nItem No Description Quantity Rate Amount Excavation", tables=[{"headers": ["Item No", "Description", "Quantity", "Rate", "Amount"], "col_count": 5, "row_count": 3}]),
            _ann("D2", 1, "INVOICE", "TAX INVOICE\nInvoice No INV-1 Supplier ABC GSTIN 29ABCDE1234F1Z5 Total Due 5000"),
            # Deliberately ambiguous -> NEEDS_REVIEW (abstention, NOT wrong class)
            _ann(
                "D3", 1, "PAYMENT_CERTIFICATE",
                "TAX INVOICE & INTERIM PAYMENT CERTIFICATE\nInvoice No 12 Supplier BuildCo GSTIN 29ABCDE1234F1Z5\nCertificate No IPC-2 Contractor BuildCo Retention 50000 Certified Amount 200000",
            ),
            # Sparse OCR drawing -> UNKNOWN (captured in sparse_drawing_failures + ocr_noise_failures)
            _ann(
                "D4", 1, "STRUCTURAL",
                "S",
                orientation="landscape",
                vector_path_count=50,
                extraction_method="ocr",
                ocr_confidence=0.45,
            ),
            _ann("D5", 1, "UNKNOWN", "Internship Offer Letter\nWelcome to the team."),
        ]
        rep = evaluate_classification(dataset, allow_synthetic=True)
        self.assertFalse(rep["is_genuine_evaluation"])
        sm = rep["summary_metrics"]
        self.assertEqual(rep["dataset_stats"]["total_pages"], 5)
        self.assertEqual(sm["needs_review_count"], 1)
        self.assertEqual(sm["auto_coverage"], 0.8)
        self.assertEqual(sm["misclassified_count"], 1)
        self.assertEqual(sm["selective_accuracy_auto_only"], 0.75)
        self.assertEqual(rep["unknown_detection"]["tp"], 1)
        self.assertEqual(len(rep["error_analysis"]["ocr_noise_failures"]), 1)
        self.assertEqual(len(rep["error_analysis"]["sparse_drawing_failures"]), 1)
        self.assertEqual(rep["error_analysis"]["most_confused_pairs"][0]["true"], "STRUCTURAL")
        self.assertEqual(rep["error_analysis"]["most_confused_pairs"][0]["predicted"], "UNKNOWN")

    def test_gitignore_protects_raw_and_sanitized_only(self):
        p_raw = subprocess.run(
            ["git", "check-ignore", "-q", "datasets/doc_classification/raw/sample.pdf"],
            cwd=str(REPO_ROOT),
            check=False,
        )
        p_san = subprocess.run(
            ["git", "check-ignore", "-q", "datasets/doc_classification/sanitized/sample.pdf"],
            cwd=str(REPO_ROOT),
            check=False,
        )
        p_readme = subprocess.run(
            ["git", "check-ignore", "-q", "datasets/doc_classification/README.md"],
            cwd=str(REPO_ROOT),
            check=False,
        )
        self.assertEqual(p_raw.returncode, 0, "raw/ must be git-ignored")
        self.assertEqual(p_san.returncode, 0, "sanitized/ must be git-ignored")
        self.assertNotEqual(p_readme.returncode, 0, "README.md must remain trackable")


if __name__ == "__main__":
    unittest.main()
