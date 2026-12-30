"""Phase 7F.9 regression tests for shared multi-category evidence architecture (rules-v2.0.0).

All fixtures are anonymized / synthetic — they verify classifier logic and regressions
without claiming real-world accuracy.
"""

from __future__ import annotations

import unittest

from backend.services.document_processing.page_classifier import (
    CLASSIFIER_VERSION,
    PageDocumentCategory,
    classify_page,
    dedupe_faux_bold_text,
    extract_page_features,
)


def _page(
    pnum: int,
    raw_text: str,
    *,
    headings: list[str] | None = None,
    tables: list[dict] | None = None,
    orientation: str = "portrait",
    page_width_pt: float = 612.0,
    page_height_pt: float = 792.0,
    vector_path_count: int = 0,
    extraction_method: str = "digital_text",
) -> dict:
    return {
        "page_number": pnum,
        "status": "ok",
        "extraction_method": extraction_method,
        "raw_text": raw_text,
        "text_blocks": [{"label": "section_header", "text": h} for h in (headings or [])],
        "tables": tables or [],
        "orientation": orientation,
        "page_width_pt": page_width_pt,
        "page_height_pt": page_height_pt,
        "vector_path_count": vector_path_count,
    }


class TestPhase7F9SharedEvidence(unittest.TestCase):
    def test_version_bumped_and_score_uncalibrated(self):
        self.assertRegex(CLASSIFIER_VERSION, r"^rules-v2\.\d+\.\d+$")
        res = classify_page(_page(1, "Plain memo"))
        self.assertFalse(res["score_is_calibrated"])

    def test_faux_bold_deduplication(self):
        rep = "PROFORMA OF CERTIFICATE OF PAYMENT PROFORMA OF CERTIFICATE OF PAYMENT PROFORMA OF CERTIFICATE OF PAYMENT"
        self.assertEqual(dedupe_faux_bold_text(rep), "PROFORMA OF CERTIFICATE OF PAYMENT")

    def test_quotation_p02_portrait_table_vectors_not_mep(self):
        pg = _page(
            2,
            "Subtotal: $11,500\nTax (8%): $920\nTotal Estimated Cost: $12,420\nTerms and Conditions\n"
            "Quotation valid for 30 days from the date issued.\nIncludes electrical and plumbing scope.",
            headings=["Terms and Conditions", "Authorized Signature:"],
            tables=[
                {
                    "headers": ["02", "Reinforcing Steel Rods", "2", "$600", "$1,200"],
                    "col_count": 5,
                    "row_count": 7,
                    "rows": [["02", "Steel", "2", "$600", "$1,200"], ["03", "Cement", "10", "$8", "$80"]],
                }
            ],
            orientation="portrait",
            vector_path_count=16,
        )
        res = classify_page(pg)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.QUOTATION.value)
        self.assertFalse(res["evidence_channels_summary"]["strict_drawing_layout"])

    def test_tezpur_p06_p07_tender_invoice_prose_not_invoice(self):
        p6 = _page(
            6,
            "the contractor and the EMD amount will be forfeited as per the general condition of contract. "
            "Invoice submission and GST compliance instructions apply.",
            tables=[
                {
                    "headers": ["", "", "", "", "the contractor and the EMD amount will be forfeited as per the general condition of contract. Moreover, the contractor may also be de-barred from participation in the future tender."],
                    "col_count": 5,
                    "row_count": 3,
                    "rows": [["", "", "", "", "long paragraph " * 20], ["1", "", "", "", "text"]],
                }
            ],
            vector_path_count=89,
        )
        p7 = _page(
            7,
            "ii. Invoice should specifically disclose the amount of GST levied. "
            "Contractor should file GST return timely. IFSC code SBIN0001234 for EMD.",
            tables=[
                {
                    "headers": ["", "", "", "ii. Invoice should specifically/separately disclose the amount of GST levied at applicable rate as per GST provision. Contractor should submit fresh invoice."],
                    "col_count": 4,
                    "row_count": 5,
                    "rows": [["", "", "", "long paragraph " * 20], ["1", "", "", "note"]],
                }
            ],
            vector_path_count=139,
        )
        for pg in (p6, p7):
            res = classify_page(pg)
            self.assertNotEqual(res["predicted_category"], PageDocumentCategory.INVOICE.value)
            self.assertEqual(res["evidence_channels_summary"]["rejected_tables"], 1)

    def test_tezpur_p11_mixed_purpose_boq_preamble_needs_review(self):
        pg = _page(
            11,
            "LOG IN NAME & PASSWORD: Each Bidder is assigned a Unique User Name & Password.\n"
            "12. OTHER TERMS & CONDITIONS:\n"
            "PREAMBLE TO BILL OF QUANTITIES & RATES\n"
            "The quantities given in the Bill of Quantities are estimated.",
            headings=[
                "12. OTHER TERMS & CONDITIONS:",
                "PREAMBLE TO BILL OF QUANTITIES & RATES PREAMBLE TO BILL OF QUANTITIES & RATES",
            ],
        )
        res = classify_page(pg)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.NEEDS_REVIEW.value)
        self.assertEqual(res["review_status"], "needs_review")
        self.assertEqual(res["boq_subtype"], "BOQ_PREAMBLE")
        self.assertEqual(res["decision_reason"], "mixed_purpose_boq_preamble")

    def test_tezpur_p16_p37_p38_contract_clauses_not_payment_certificate(self):
        p16 = _page(
            16,
            "4.0 Earnest Money\nThe tenderer is requested to submit Earnest Money. Retention may be adjusted from running account bill of the contractor.",
            headings=["4.0 Earnest Money", "5.0 Initial Security Deposit"],
        )
        p37 = _page(
            37,
            "It is a term of this contract that the party invoking arbitration shall list claims. "
            "Retention money held from contractor until defect liability period ends.",
            headings=["36.0 Certificate of Payment"],
        )
        p38 = _page(
            38,
            "37.0 Water Supply\nThe contractor shall make his arrangements for water required. Deductions from running account bill.",
            headings=["37.0 Water Supply", "38.0 Power Supply"],
        )
        for pg in (p16, p37, p38):
            res = classify_page(pg)
            self.assertNotEqual(res["predicted_category"], PageDocumentCategory.PAYMENT_CERTIFICATE.value)

    def test_tezpur_p52_p54_genuine_payment_certificate_forms(self):
        p52 = _page(
            52,
            "IV - - MEMORANDUM FOR PAYMENT\nR. BILL NO 04\nTotal amount due since previous bill\n"
            "2. Secured Advance paid\n3. Deductions: Retention money",
            headings=["IV - - MEMORANDUM FOR PAYMENT", "3. Deductions:"],
        )
        p54 = _page(
            54,
            "PROFORMA OF CERTIFICATE OF PAYMENT BY ARCHITECTS\nCertificate No.: Interim/04\n"
            "Client: Sample Bank\nContractor: Demo Civil\nThis is to certify that the certified amount is payable.\nRetention 5%",
            headings=["PROFORMA OF CERTIFICATE OF PAYMENT BY ARCHITECTS PROFORMA OF CERTIFICATE OF PAYMENT BY ARCHITECTS"],
            vector_path_count=49,
        )
        for pg in (p52, p54):
            res = classify_page(pg)
            self.assertEqual(res["predicted_category"], PageDocumentCategory.PAYMENT_CERTIFICATE.value)
            self.assertEqual(res["review_status"], "auto")

    def test_tezpur_p48_safety_ppe_prose_not_mep(self):
        pg = _page(
            48,
            "Workers employed on mixing asphaltic materials shall be provided protective footwear and protective goggles. "
            "Safety precautions apply for electrical and mechanical hazards.",
            orientation="portrait",
            vector_path_count=3,
        )
        res = classify_page(pg)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.MEP.value)
        self.assertIn("worker_safety_ppe", res["evidence_channels_summary"]["negative_context_signals"])

    def test_genuine_table_preserved_in_validation(self):
        pg = _page(
            1,
            "BILL OF QUANTITIES",
            headings=["BILL OF QUANTITIES"],
            tables=[
                {
                    "headers": ["Item No", "Description", "Unit", "Qty", "Rate", "Amount"],
                    "col_count": 6,
                    "row_count": 3,
                    "rows": [
                        ["Item No", "Description", "Unit", "Qty", "Rate", "Amount"],
                        ["1.1", "Excavation", "Cum", "50", "400", "20000"],
                        ["1.2", "PCC M15", "Cum", "10", "4500", "45000"],
                    ],
                }
            ],
        )
        feats = extract_page_features(pg)
        self.assertEqual(len(feats.validated_tables), 1)
        self.assertEqual(feats.rejected_table_count, 0)


if __name__ == "__main__":
    unittest.main()
