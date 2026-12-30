"""Phase 7F.6 BOQ precision regression tests (anonymized / synthetic fixtures only).

Covers all 7 false-positive/preamble page patterns from Phase 7F.5A plus genuine
structured BOQ schedules, OCR flat-text schedules, headerless continuations,
and correlated-signal deduplication. Does NOT claim real-world accuracy.
"""

from __future__ import annotations

import unittest

from backend.services.document_processing.page_classifier import (
    CLASSIFIER_VERSION,
    PageDocumentCategory,
    classify_page,
)


def _page(
    pnum: int,
    raw_text: str,
    *,
    headings: list[str] | None = None,
    tables: list[dict] | None = None,
    extraction_method: str = "digital_text",
) -> dict:
    blocks = [{"label": "section_header", "text": h} for h in (headings or [])]
    return {
        "page_number": pnum,
        "status": "ok",
        "extraction_method": extraction_method,
        "raw_text": raw_text,
        "text_blocks": blocks,
        "tables": tables or [],
        "orientation": "portrait",
        "vector_path_count": 0,
    }


class TestPhase7F6BOQPrecision(unittest.TestCase):
    def test_classifier_version_bumped(self):
        self.assertRegex(CLASSIFIER_VERSION, r"^rules-v\d+\.\d+\.\d+$")

    def test_page2_table_of_contents_not_boq(self):
        pg = _page(
            2,
            "TABLE OF CONTENTS\nStandard Bidding Document\nSection 5 | Bill of Quantities | 22",
            headings=["TABLE OF CONTENTS", "Standard Bidding Document"],
            tables=[
                {
                    "headers": ["Section", "Description", "Page"],
                    "col_count": 3,
                    "row_count": 8,
                    "rows": [
                        ["Section", "Description", "Page"],
                        ["Section 1", "List of Important Dates", "3"],
                        ["Section 5", "Bill of Quantities", "22"],
                    ],
                }
            ],
        )
        res = classify_page(pg)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_REFERENCE")

    def test_page10_itb_work_experience_not_boq(self):
        pg = _page(
            10,
            "6.3 Financial Proposal\nThe financial proposal contains the Bill of Quantities (BoQ). Quote rate in the BoQ.\n6.4 Eligibility Criteria\n6.4.1 Completion Certificate",
            headings=["6.3 Financial Proposal", "6.4 Eligibility Criteria", "6.4.1 Completion Certificate"],
            tables=[
                {
                    "headers": [
                        "Sl No", "Name of work", "Name of the Deptt", "Amount put to Tender",
                        "Work Order No & Dt", "Accepted Rate", "Stipulated Date of completion",
                        "Actual Date of completion", "Present status", "Payment received so far",
                    ],
                    "col_count": 10,
                    "row_count": 4,
                    "rows": [
                        ["Sl No", "Name of work", "Name of the Deptt", "Amount put to Tender", "Work Order No & Dt", "Accepted Rate", "Stipulated Date", "Actual Date", "Status", "Payment received so far"],
                        ["1", "", "", "", "", "", "", "", "", ""],
                        ["2", "", "", "", "", "", "", "", "", ""],
                    ],
                }
            ],
        )
        res = classify_page(pg)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_REFERENCE")

    def test_page11_eligibility_criteria_not_boq(self):
        pg = _page(
            11,
            "6.4.2 Particulars requirement for similar nature of work.\nRefer to BoQ amount and rate guidelines.",
            headings=["6.4.2 Particulars requirement for similar nature of work", "6.4.3 Eligibility criteria"],
            tables=[
                {
                    "headers": ["Sl. No.", "Description of item", "Physical requirement", "Physical requirement"],
                    "col_count": 4,
                    "row_count": 4,
                    "rows": [
                        ["Sl. No.", "Description of item", "Physical requirement", "Physical requirement"],
                        ["1", "Similar works", "40% value", "last 5 years"],
                        ["2", "Annual turnover", "30% value", "last 3 years"],
                    ],
                }
            ],
        )
        res = classify_page(pg)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_REFERENCE")

    def test_page13_contract_prose_not_boq(self):
        pg = _page(
            13,
            "8 Correction of Errors\n9 Acceptance of Tender\nRates and unit quantity mentioned in prose shall be verified before payment.",
            headings=["8 Correction of Errors", "9 Acceptance of Tender", "12 Payment"],
        )
        res = classify_page(pg)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)

    def test_page15_conditions_of_contract_not_boq(self):
        pg = _page(
            15,
            "SECTION: 3\nCONDITIONS OF CONTRACT\n1. Short Title and Definitions\nA Bid or the Rate is offered as per the Bill of Quantities.",
            headings=["SECTION: 3", "CONDITIONS OF CONTRACT", "1. Short Title and Definitions"],
        )
        res = classify_page(pg)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_REFERENCE")

    def test_page21_form_of_bid_not_boq(self):
        pg = _page(
            21,
            "SECTION: 5\nFORM OF BID BILL OF QUANTITIES FORM OF BID\nDescription of the Works\nEstimated Amount put to tender\nIn conformity with the Bill of Quantities and BoQ.",
            headings=["SECTION: 5", "FORM OF BID BILL OF QUANTITIES FORM OF BID"],
        )
        res = classify_page(pg)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_REFERENCE")

    def test_page22_standalone_boq_preamble_classified_with_subtype(self):
        pg = _page(
            22,
            "BILL OF QUANTITIES\nPreamble\nThe Bill of Quantities shall be read in conjunction with the Conditions of Contract.\nThe quantities given are estimated. The basis of payment will be actual quantities measured.",
            headings=["BILL OF QUANTITIES", "Preamble"],
        )
        res = classify_page(pg)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_PREAMBLE")
        self.assertEqual(res["review_status"], "auto")

    def test_genuine_six_column_boq_schedule(self):
        pg = _page(
            1,
            "BILL OF QUANTITIES\nItem No Description Unit Quantity Rate Amount",
            headings=["BILL OF QUANTITIES"],
            tables=[
                {
                    "headers": ["Item No", "Description", "Unit", "Quantity", "Rate", "Amount"],
                    "col_count": 6,
                    "row_count": 3,
                    "rows": [
                        ["Item No", "Description", "Unit", "Quantity", "Rate", "Amount"],
                        ["1.1", "Earthwork excavation", "Cum", "120.00", "450.00", "54000.00"],
                        ["1.2", "PCC M15 bed", "Cum", "35.00", "4200.00", "147000.00"],
                    ],
                }
            ],
        )
        res = classify_page(pg)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_SCHEDULE")
        self.assertEqual(res["review_status"], "auto")

    def test_genuine_partial_column_boq_schedule(self):
        pg = _page(
            1,
            "SCHEDULE OF QUANTITIES",
            headings=["SCHEDULE OF QUANTITIES"],
            tables=[
                {
                    "headers": ["Item", "Description", "Unit", "Qty"],
                    "col_count": 4,
                    "row_count": 3,
                    "rows": [
                        ["Item", "Description", "Unit", "Qty"],
                        ["1.1", "Brickwork in CM 1:6", "Cum", "45.00"],
                        ["1.2", "Plastering 12mm", "Sqm", "180.00"],
                    ],
                }
            ],
        )
        res = classify_page(pg)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_SCHEDULE")

    def test_ocr_boq_schedule_without_structured_tables(self):
        ocr_text = (
            "BILL OF QUANTITIES\n"
            "Item No  Description                 Unit  Qty     Rate     Amount\n"
            "1.1      Excavation in foundation    Cum   120.00  450.00   54000.00\n"
            "1.2      RCC M25 structural concrete Cum   80.00   7500.00  600000.00"
        )
        pg = _page(1, ocr_text, extraction_method="ocr", tables=[])
        res = classify_page(pg)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_SCHEDULE")

    def test_headerless_boq_continuation_page(self):
        pg = _page(
            4,
            "Continuation of items",
            tables=[
                {
                    "headers": [],
                    "col_count": 6,
                    "row_count": 3,
                    "rows": [
                        ["2.1", "Steel reinforcement Fe500", "MT", "12.50", "68000.00", "850000.00"],
                        ["2.2", "Centering and shuttering", "Sqm", "240.00", "550.00", "132000.00"],
                        ["2.3", "RCC M25 slab", "Cum", "45.00", "7600.00", "342000.00"],
                    ],
                }
            ],
        )
        res = classify_page(pg)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_SCHEDULE")

    def test_generic_financial_table_not_boq(self):
        pg = _page(
            1,
            "Annual Turnover Summary",
            headings=["Annual Turnover Summary"],
            tables=[
                {
                    "headers": ["Year", "Turnover", "Profit", "Audit Status"],
                    "col_count": 4,
                    "row_count": 3,
                    "rows": [
                        ["Year", "Turnover", "Profit", "Audit Status"],
                        ["2024", "1000000", "120000", "Audited"],
                        ["2025", "1400000", "180000", "Audited"],
                    ],
                }
            ],
        )
        res = classify_page(pg)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)

    def test_correlated_boq_keywords_deduplicated(self):
        # "Bill of Quantities" and "BoQ" in prose share signal_group="boq_term" -> never auto-BOQ!
        pg = _page(1, "Please review the Bill of Quantities (BoQ) referenced in annexure.")
        res = classify_page(pg)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.BOQ.value)
        self.assertEqual(res["boq_subtype"], "BOQ_REFERENCE")


if __name__ == "__main__":
    unittest.main()
