"""Phase 7F.5 tests for real-world page classification evaluation & dataset readiness.

All fixtures below are SYNTHETIC software test cases used strictly to validate the
evaluation harness, leakage prevention, duplicate detection, and A/B/C comparison logic.
They MUST NOT be reported as real-world construction-document accuracy.
"""

from __future__ import annotations

import json
import threading
import unittest

from backend.services.document_processing.hybrid_classifier import HybridFusionPolicy
from backend.services.document_processing.vlm_adapter import OllamaVLMAdapter
from tests.doc_classification_eval import (
    GROUND_TRUTH_LABELS,
    PREDICTED_LABELS,
    compare_classification_modes,
    detect_duplicate_document_hashes,
    evaluate_classification,
    split_by_document_id,
    validate_page_annotation,
    verify_no_split_leakage,
)


def _ann(
    doc_id: str,
    pnum: int,
    true_cat: str,
    text: str,
    *,
    origin: str = "synthetic",
    status: str = "reviewed",
    **extra_page,
) -> dict:
    return {
        "dataset_version": "1.0.0",
        "document_id": doc_id,
        "page_id": f"{doc_id}:p{pnum}",
        "page_number": pnum,
        "origin": origin,
        "true_category": true_cat,
        "review_status": status,
        "annotation_notes": "synthetic test record",
        "reviewer_id": "reviewer_anon_1",
        "annotated_at": "2026-12-29T00:00:00Z",
        "page_payload": {
            "page_number": pnum,
            "status": "ok",
            "raw_text": text,
            "text_blocks": [],
            "tables": extra_page.get("tables", []),
            "orientation": "portrait",
            "vector_path_count": 0,
            "extraction_method": "digital_text",
        },
    }


def _mock_vlm(cat: str = "BOQ", *, fail: bool = False) -> OllamaVLMAdapter:
    def _http(url, *, payload, timeout):
        if fail:
            raise TimeoutError("mock timeout")
        return (
            200,
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "predicted_category": cat,
                            "evidence": [f"Seen {cat}"],
                            "reason": "Mock diagnostic.",
                            "needs_review": False,
                        }
                    ),
                },
                "done_reason": "stop",
            },
        )

    return OllamaVLMAdapter(http_fn=_http, concurrency_semaphore=threading.BoundedSemaphore(1))


class TestPhase7F5EvalReadiness(unittest.TestCase):
    def test_duplicate_document_ids_and_missing_ids_rejected(self):
        with self.assertRaises(ValueError):
            split_by_document_id(["DOC_1", "DOC_1", "DOC_2"])
        with self.assertRaises(ValueError):
            split_by_document_id(["DOC_1", "   "])
        with self.assertRaises(ValueError):
            verify_no_split_leakage({"dev": ["DOC_1", "DOC_1"], "val": [], "test": []})
        with self.assertRaises(ValueError):
            verify_no_split_leakage({"dev": ["DOC_1"], "val": ["DOC_1"], "test": []})
        self.assertTrue(any("document_id" in e for e in validate_page_annotation(_ann("", 1, "BOQ", "x"))))

    def test_duplicate_sha256_detection_is_read_only_report(self):
        docs = [
            {"document_id": "DOC_A", "sha256": "abc123"},
            {"document_id": "DOC_B", "sha256": "ABC123"},
            {"document_id": "DOC_C", "sha256": "def456"},
        ]
        dups = detect_duplicate_document_hashes(docs)
        self.assertEqual(dups, [{"sha256": "abc123", "document_ids": ["DOC_A", "DOC_B"]}])

    def test_empty_and_single_class_datasets_handled_safely(self):
        with self.assertRaises(ValueError):
            evaluate_classification([], allow_synthetic=True)

        single = [_ann("D1", 1, "BOQ", "BILL OF QUANTITIES\nItem No Description Quantity Rate Amount Excavation", tables=[{"headers": ["Item No", "Description", "Quantity", "Rate", "Amount"], "col_count": 5, "row_count": 3}])]
        rep = evaluate_classification(single, allow_synthetic=True)
        self.assertEqual(rep["dataset_stats"]["total_pages"], 1)
        self.assertEqual(rep["dataset_stats"]["pages_per_category"], {"BOQ": 1})
        self.assertEqual(rep["dataset_stats"]["documents_per_category"], {"BOQ": 1})
        self.assertEqual(rep["summary_metrics"]["macro_f1"], 1.0)
        self.assertEqual(set(rep["confusion_matrix"].keys()), set(GROUND_TRUTH_LABELS))
        self.assertEqual(set(rep["confusion_matrix"]["BOQ"].keys()), set(PREDICTED_LABELS))

    def test_abstention_vs_unknown_vs_misclassification_counts(self):
        dataset = [
            # Rule UNKNOWN (weak) -> correct prediction on UNKNOWN ground truth
            _ann("D1", 1, "UNKNOWN", "Dear Candidate, internship offer letter."),
            # Ambiguous overlap -> NEEDS_REVIEW (abstention on target class = incorrect_abstention)
            _ann(
                "D2", 1, "INVOICE",
                "TAX INVOICE & INTERIM PAYMENT CERTIFICATE\nInvoice No 12 Supplier BuildCo GSTIN 29ABCDE1234F1Z5\nCertificate No IPC-2 Contractor BuildCo Retention 50000 Certified Amount 200000",
            ),
            # Strong BOQ -> correct_auto
            _ann("D3", 1, "BOQ", "BILL OF QUANTITIES\nItem No Description Quantity Rate Amount Excavation", tables=[{"headers": ["Item No", "Description", "Quantity", "Rate", "Amount"], "col_count": 5, "row_count": 3}]),
        ]
        rep = evaluate_classification(dataset, allow_synthetic=True)
        sm = rep["summary_metrics"]
        self.assertEqual(sm["correct_auto_count"], 2)
        self.assertEqual(sm["incorrect_auto_count"], 0)
        self.assertEqual(sm["needs_review_count"], 1)
        self.assertEqual(sm["incorrect_abstention_count"], 1)
        self.assertEqual(sm["correct_abstention_count"], 0)
        self.assertEqual(sm["unknown_predicted_count"], 1)
        self.assertAlmostEqual(sm["unknown_rate"], round(1 / 3, 4))

    def test_compare_rule_only_hybrid_and_experimental_vlm_only(self):
        dataset = [
            _ann("D1", 1, "BOQ", "BILL OF QUANTITIES\nItem No Description Quantity Rate Amount Excavation", tables=[{"headers": ["Item No", "Description", "Quantity", "Rate", "Amount"], "col_count": 5, "row_count": 3}]),
            _ann("D2", 1, "UNKNOWN", "Unrelated memo with no keywords."),
        ]
        # Safe default remains False before & after comparison
        self.assertFalse(HybridFusionPolicy().accept_vlm_on_rule_unknown)
        cmp_res = compare_classification_modes(
            dataset,
            vlm_adapter=_mock_vlm("BOQ"),
            include_experimental_vlm_only=True,
            allow_synthetic=True,
        )
        self.assertTrue(cmp_res["safe_default_preserved"])
        self.assertEqual(cmp_res["page_count"], 2)
        self.assertEqual(cmp_res["experiment_a_rule_only"]["dataset_stats"]["total_pages"], 2)
        self.assertEqual(cmp_res["experiment_b_hybrid"]["dataset_stats"]["total_pages"], 2)
        # Safe hybrid MUST NOT auto-accept VLM "BOQ" on rule UNKNOWN page D2
        self.assertEqual(cmp_res["experiment_b_hybrid"]["summary_metrics"]["needs_review_count"], 1)
        # Experimental VLM-only diagnostic is cleanly segregated
        exp_c = cmp_res["experiment_c_vlm_only_diagnostic"]
        self.assertTrue(exp_c["is_experimental_diagnostic"])
        self.assertEqual(exp_c["summary_metrics"]["incorrect_auto_count"], 1)
        self.assertFalse(HybridFusionPolicy().accept_vlm_on_rule_unknown)

    def test_vlm_timeout_represented_in_comparison(self):
        dataset = [_ann("D1", 1, "UNKNOWN", "Unrelated text.")]
        cmp_res = compare_classification_modes(
            dataset,
            vlm_adapter=_mock_vlm(fail=True),
            allow_synthetic=True,
        )
        outcomes = cmp_res["experiment_b_hybrid"]["runtime_outcomes"]
        self.assertEqual(outcomes["vlm_statuses"], {"timeout": 1})
        self.assertEqual(outcomes["classification_methods"], {"rules_fallback_vlm_unavailable": 1})


if __name__ == "__main__":
    unittest.main()
