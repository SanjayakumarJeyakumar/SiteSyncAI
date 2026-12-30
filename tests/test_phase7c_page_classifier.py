"""Phase 7C synthetic evaluation and unit tests for deterministic page classifier.

All fixtures below are SYNTHETIC software test cases. Metrics reported here validate
rule behavior only and MUST NOT be reported as real-world document accuracy.
"""

from __future__ import annotations

from collections import Counter
import subprocess
import sys
import unittest
from pathlib import Path

from backend.services.document_processing.page_classifier import (
    CLASSIFICATION_METHOD,
    CLASSIFIER_VERSION,
    TARGET_CATEGORIES,
    ClassifierConfig,
    PageDocumentCategory,
    classify_document_pages,
    classify_page,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _page(
    *,
    page_number: int = 1,
    raw_text: str | None = "",
    status: str = "ok",
    text_blocks: list[dict] | None = None,
    tables: list[dict] | None = None,
    page_width_pt: float = 595.0,
    page_height_pt: float = 842.0,
    orientation: str = "portrait",
    vector_path_count: int = 0,
    image_coverage: float = 0.0,
) -> dict:
    return {
        "page_number": page_number,
        "status": status,
        "raw_text": raw_text,
        "text_blocks": text_blocks or [],
        "tables": tables or [],
        "page_width_pt": page_width_pt,
        "page_height_pt": page_height_pt,
        "orientation": orientation,
        "vector_path_count": vector_path_count,
        "image_coverage": image_coverage,
    }


SYNTHETIC_CASES: list[tuple[str, str, dict]] = [
    (
        "boq_strong",
        "BOQ",
        _page(
            raw_text="BILL OF QUANTITIES\nEarthwork in excavation, PCC M15, RCC M25 brickwork and plastering.\nSubtotal 125000.00",
            tables=[{"headers": ["Item No", "Description", "Unit", "Quantity", "Rate", "Amount"], "col_count": 6, "row_count": 5}],
        ),
    ),
    (
        "boq_vs_invoice_table",
        "BOQ",
        _page(
            raw_text="Schedule of Quantities\nWork Item 1.1 Excavation in foundation trench. Qty 50 Cum Rate 450 Amount 22500.",
            tables=[{"headers": ["Item Code", "Description", "Qty", "Unit", "Rate", "Amount"], "col_count": 6, "row_count": 4}],
        ),
    ),
    (
        "invoice_strong",
        "INVOICE",
        _page(
            raw_text="TAX INVOICE\nInvoice No: INV-2026-104\nInvoice Date: 12-12-2026\nSupplier: ABC Cement Ltd\nGSTIN: 29ABCDE1234F1Z5\nCGST 9% SGST 9% Total Due: 118000.00\nIFSC: SBIN0001234",
            tables=[{"headers": ["HSN/SAC", "Description", "Qty", "Rate", "Taxable Value"], "col_count": 5, "row_count": 3}],
        ),
    ),
    (
        "invoice_similar_boq_table",
        "INVOICE",
        _page(
            raw_text="Tax Invoice\nInvoice Number: INV-99\nVendor: BuildTech Supplies\nBill To: SiteSync Tower\nTaxable Value: 50000 GST 18% Total Due: 59000",
            tables=[{"headers": ["Description", "Qty", "Rate", "Amount", "Taxable Value"], "col_count": 5, "row_count": 4}],
        ),
    ),
    (
        "payment_cert_strong",
        "PAYMENT_CERTIFICATE",
        _page(
            raw_text="INTERIM PAYMENT CERTIFICATE\nCertificate No: IPC-04\nContractor: Apex Builders\nWork Completed to Date: 4500000\nRetention 5%: 225000\nAdvance Recovery: 100000\nCertified Amount: 1200000\nPayment Due: 1075000",
            tables=[{"headers": ["Item", "Previous Certified", "This Certificate", "Retention"], "col_count": 4, "row_count": 4}],
        ),
    ),
    (
        "payment_cert_vs_invoice",
        "PAYMENT_CERTIFICATE",
        _page(
            raw_text="Running Account Bill (RA Bill No. 03)\nCertificate Number: RA-03\nContractor: Delta Civil\nPrevious Certified: 800000 This Certificate: 400000 Retention: 20000 Payment Due: 380000",
            tables=[{"headers": ["Description", "Previous Certified", "This Certificate", "Amount"], "col_count": 4, "row_count": 3}],
        ),
    ),
    (
        "quotation_strong",
        "QUOTATION",
        _page(
            raw_text="QUOTATION\nQuotation No: QT-2026-077\nQuote Ref: RFQ-12\nValidity: 30 days (Valid Until 25-01-2027)\nProposed Rate and Offer Terms as attached.\nDelivery Period: 14 days. Terms and Conditions apply.",
            tables=[{"headers": ["Item", "Description", "Qty", "Unit Price", "Amount"], "col_count": 5, "row_count": 4}],
        ),
    ),
    (
        "quotation_short",
        "QUOTATION",
        _page(
            raw_text="Price Offer\nQuotation Number: Q-55\nLead Time: 2 weeks. Valid Until: 31-01-2027.\nProposed Rate applies to supply only.",
        ),
    ),
    (
        "architectural_strong",
        "ARCHITECTURAL",
        _page(
            raw_text="ARCHITECTURAL DRAWING\nGROUND FLOOR PLAN\nDoor Schedule & Window Schedule\nCorridor and Staircase layout, FFL +0.45m\nDWG NO: A-101  SCALE 1:100",
            page_width_pt=1190.0,
            page_height_pt=842.0,
            orientation="landscape",
            vector_path_count=120,
        ),
    ),
    (
        "architectural_vs_structural",
        "ARCHITECTURAL",
        _page(
            raw_text="Typical Floor Plan & North Elevation\nRoom Layout with Finish Schedule and Architectural details\nDWG NO: AR-204  SCALE 1:50",
            page_width_pt=1190.0,
            page_height_pt=842.0,
            orientation="landscape",
            vector_path_count=85,
        ),
    ),
    (
        "structural_strong",
        "STRUCTURAL",
        _page(
            raw_text="STRUCTURAL DRAWING\nFoundation Footing Layout & Column Beam Schedule\nSlab Reinforcement Details Fe500D\nStirrup spacing 150 c/c\nDWG NO: S-201  SCALE 1:50",
            page_width_pt=1190.0,
            page_height_pt=842.0,
            orientation="landscape",
            vector_path_count=140,
        ),
    ),
    (
        "structural_vs_mep",
        "STRUCTURAL",
        _page(
            raw_text="Bar Bending Schedule (BBS)\nBeam B1 & Column C4 Rebar Reinforcement Fe550\nSheet No: ST-105  SCALE 1:25",
            page_width_pt=1190.0,
            page_height_pt=842.0,
            orientation="landscape",
            vector_path_count=60,
        ),
    ),
    (
        "mep_strong",
        "MEP",
        _page(
            raw_text="MEP SERVICES DRAWING\nHVAC Duct & AHU Layout with Electrical Lighting and Cable Tray\nDistribution Board DB-1 Single Line Diagram\nDWG NO: MEP-101  SCALE 1:100",
            page_width_pt=1190.0,
            page_height_pt=842.0,
            orientation="landscape",
            vector_path_count=110,
        ),
    ),
    (
        "mep_plumbing_electrical",
        "MEP",
        _page(
            raw_text="Plumbing Pipe Layout & Conduit Routing\nFire Fighting Sprinkler Header Mechanical Room\nDWG NO: P-301  SCALE 1:100",
            page_width_pt=1190.0,
            page_height_pt=842.0,
            orientation="landscape",
            vector_path_count=75,
        ),
    ),
    (
        "specification_strong",
        "SPECIFICATION",
        _page(
            raw_text="TECHNICAL SPECIFICATION\nClause 3.2 Material Requirements\nAll cement shall conform to IS 456 and ASTM C150.\nInstallation Method, Workmanship and Quality Assurance.\nTesting and Acceptance Criteria apply.",
        ),
    ),
    (
        "specification_standards",
        "SPECIFICATION",
        _page(
            raw_text="Section 4 Specification\nTechnical Standard: BS EN 206\nPerformance Requirement and Material Requirement for structural grout.\nAcceptance Criteria per clause 4.4.",
        ),
    ),
    (
        "empty_page",
        "UNKNOWN",
        _page(page_number=2, raw_text=None, status="skipped_empty"),
    ),
    (
        "unknown_offer_letter",
        "UNKNOWN",
        _page(
            raw_text="Internship Offer Letter\nDear Candidate, we are pleased to offer you an internship position starting Monday. Please sign and return.",
        ),
    ),
    (
        "weak_single_keyword",
        "UNKNOWN",
        _page(
            raw_text="Tax Invoice only mentioned in passing with no other details or numbers.",
        ),
    ),
    (
        "ambiguous_invoice_vs_pc",
        "NEEDS_REVIEW",
        _page(
            raw_text="TAX INVOICE & INTERIM PAYMENT CERTIFICATE\nInvoice No: 12 Supplier: BuildCo GSTIN: 29ABCDE1234F1Z5\nCertificate No: IPC-2 Contractor: BuildCo Retention: 50000 Certified Amount: 200000",
        ),
    ),
    (
        "ambiguous_arch_vs_struct",
        "NEEDS_REVIEW",
        _page(
            raw_text="Floor Plan & Column Foundation Layout\nArchitectural Elevation and Structural Beam Slab Reinforcement\nDWG NO: A-102 / S-102  SCALE 1:100",
            page_width_pt=1190.0,
            page_height_pt=842.0,
            orientation="landscape",
            vector_path_count=90,
        ),
    ),
]


class TestPhase7CPageClassifier(unittest.TestCase):
    def test_clean_imports_no_heavy_or_api_deps(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, backend.services.document_processing.page_classifier; "
                "bad=[m for m in ('docling','paddle','paddleocr','paddlex','cv2','openai','anthropic','requests','httpx') if m in sys.modules]; "
                "assert not bad, f'Unexpected imports: {bad}'; print('CLEAN')",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("CLEAN", proc.stdout)

    def test_output_contract_and_reproducibility(self):
        res1 = classify_page(SYNTHETIC_CASES[0][2])
        res2 = classify_page(SYNTHETIC_CASES[0][2])
        self.assertEqual(res1, res2)
        for key in (
            "page_number",
            "predicted_category",
            "raw_score",
            "score_is_calibrated",
            "runner_up_category",
            "evidence",
            "classifier_version",
            "review_status",
            "classification_method",
        ):
            self.assertIn(key, res1)
        self.assertFalse(res1["score_is_calibrated"])
        self.assertEqual(res1["classifier_version"], CLASSIFIER_VERSION)
        self.assertEqual(res1["classification_method"], CLASSIFICATION_METHOD)
        self.assertTrue(len(res1["evidence"]) >= 2)

    def test_single_keyword_never_classifies(self):
        single = _page(raw_text="Bill of Quantities")
        res = classify_page(single)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.UNKNOWN.value)
        self.assertEqual(res["decision_reason"], "single_signal_only")
        self.assertEqual(res["review_status"], "needs_review")

    def test_configurable_weights_override_behavior(self):
        cfg = ClassifierConfig(min_category_score=50.0)
        res = classify_page(SYNTHETIC_CASES[0][2], config=cfg)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.UNKNOWN.value)

    def test_synthetic_suite_precision_recall_f1_and_confusion_matrix(self):
        preds = classify_document_pages([c[2] for c in SYNTHETIC_CASES])
        confusion: dict[str, Counter[str]] = {}
        labels = [c.value for c in TARGET_CATEGORIES] + ["UNKNOWN", "NEEDS_REVIEW"]

        mismatches = []
        for (name, expected, _), pred in zip(SYNTHETIC_CASES, preds):
            got = pred["predicted_category"]
            confusion.setdefault(expected, Counter())[got] += 1
            if got != expected:
                mismatches.append((name, expected, got, pred["raw_score"], pred["runner_up_category"], pred["runner_up_score"]))

        # Report per-class precision, recall, F1 for the 8 target categories + abstentions
        print("\n=== Synthetic Per-Class Metrics (NOT real-world accuracy) ===")
        for lbl in labels:
            tp = confusion.get(lbl, Counter())[lbl]
            fp = sum(confusion.get(other, Counter())[lbl] for other in labels if other != lbl)
            fn = sum(v for k, v in confusion.get(lbl, Counter()).items() if k != lbl)
            prec = tp / (tp + fp) if (tp + fp) else 0.0
            rec = tp / (tp + fn) if (tp + fn) else 0.0
            f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
            print(f"{lbl:20s} TP={tp} FP={fp} FN={fn}  P={prec:.2f} R={rec:.2f} F1={f1:.2f}")

        self.assertEqual(mismatches, [], f"Synthetic misclassifications: {mismatches}")


if __name__ == "__main__":
    unittest.main()
