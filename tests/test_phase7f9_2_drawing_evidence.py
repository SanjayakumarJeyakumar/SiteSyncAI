"""Phase 7F.9.2 regression tests for drawing evidence validation and conflict abstention."""

from __future__ import annotations

import unittest

from backend.services.document_processing.hybrid_classifier import HybridFusionPolicy
from backend.services.document_processing.page_classifier import (
    CLASSIFIER_VERSION,
    PageDocumentCategory,
    classify_page,
    extract_page_features,
)


def _page(
    *,
    page_number: int = 1,
    raw_text: str,
    orientation: str = "portrait",
    width: float = 595.0,
    height: float = 842.0,
    vectors: int = 0,
    image_coverage: float = 0.0,
    text_blocks: list[dict] | None = None,
    tables: list[dict] | None = None,
) -> dict:
    return {
        "page_number": page_number,
        "status": "ok",
        "raw_text": raw_text,
        "text_blocks": text_blocks or [],
        "tables": tables or [],
        "orientation": orientation,
        "page_width_pt": width,
        "page_height_pt": height,
        "vector_path_count": vectors,
        "image_coverage": image_coverage,
    }


class TestPhase7F92DrawingEvidence(unittest.TestCase):
    def test_version_and_safe_defaults(self) -> None:
        self.assertEqual(CLASSIFIER_VERSION, "rules-v2.1.0")
        self.assertFalse(HybridFusionPolicy().accept_vlm_on_rule_unknown)

    def test_a_contract_mep_prose_with_approved_by_not_mep(self) -> None:
        page = _page(
            page_number=16,
            raw_text=(
                "Conditions of Contract — Definitions\n"
                "The works comprise mechanical, electrical and associated installations.\n"
                "All materials and drawings shall be approved by the Engineer prior to execution.\n"
                "Any dispute shall be referred to arbitration."
            ),
            orientation="portrait",
            vectors=0,
            image_coverage=0.0,
        )
        features = extract_page_features(page)
        self.assertFalse(features.has_strong_title_block)
        self.assertFalse(features.has_weak_title_block)
        self.assertFalse(features.has_title_block_indicator)
        self.assertFalse(features.has_strict_drawing_layout)

        res = classify_page(page)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.MEP.value)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.UNKNOWN.value)
        self.assertFalse(res["score_is_calibrated"])
        self.assertFalse(res["evidence_channels_summary"]["strict_drawing_layout"])

    def test_b_contract_structural_prose_with_checked_by_not_structural(self) -> None:
        page = _page(
            raw_text=(
                "General Conditions of Contract\n"
                "Excavation for foundation and column works shall be checked by the Engineer.\n"
                "Payment for beam and slab items shall follow the schedule."
            ),
            orientation="portrait",
            vectors=0,
        )
        features = extract_page_features(page)
        self.assertFalse(features.has_strict_drawing_layout)
        res = classify_page(page)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.STRUCTURAL.value)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.UNKNOWN.value)

    def test_c_contract_architectural_prose_with_approved_by_not_architectural(self) -> None:
        page = _page(
            raw_text=(
                "Special Conditions of Contract\n"
                "The elevation and section details shall be approved by the Architect.\n"
                "Floor plan changes require written authorization."
            ),
            orientation="portrait",
            vectors=0,
        )
        features = extract_page_features(page)
        self.assertFalse(features.has_strict_drawing_layout)
        res = classify_page(page)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.ARCHITECTURAL.value)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.UNKNOWN.value)

    def test_d_genuine_mep_drawing_classified_as_mep_auto(self) -> None:
        page = _page(
            raw_text=(
                "ELECTRICAL LIGHTING AND CABLE LAYOUT\n"
                "Distribution board DB-1, conduit and lighting circuit.\n"
                "SCALE 1:100\n"
                "DWG NO: E-101\n"
                "DRAWN BY: R.K.\n"
                "APPROVED BY: Chief Engineer"
            ),
            orientation="landscape",
            width=1191.0,
            height=842.0,
            vectors=110,
            text_blocks=[
                {"label": "section_header", "text": "ELECTRICAL LIGHTING AND CABLE LAYOUT", "bbox": [40, 40, 500, 70]},
                {"label": "text", "text": "DWG NO: E-101", "bbox": [820, 700, 1120, 730]},
                {"label": "text", "text": "DRAWN BY: R.K.", "bbox": [820, 735, 1120, 760]},
                {"label": "text", "text": "APPROVED BY: Chief Engineer", "bbox": [820, 765, 1120, 795]},
            ],
        )
        features = extract_page_features(page)
        self.assertTrue(features.has_strong_title_block)
        self.assertTrue(features.has_weak_title_block)
        self.assertTrue(features.has_drawing_id)
        self.assertTrue(features.has_scale_indicator)
        self.assertTrue(features.has_strict_drawing_layout)

        res = classify_page(page)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.MEP.value)
        self.assertEqual(res["review_status"], "auto")
        self.assertFalse(res["score_is_calibrated"])

    def test_e_weak_title_block_metadata_alone_never_enables_drawing_layout(self) -> None:
        page = _page(
            raw_text=(
                "Mechanical and electrical installation summary.\n"
                "Drawn by: A.B.\n"
                "Checked by: C.D.\n"
                "Approved by: E.F.\n"
                "Rev: 02"
            ),
            orientation="portrait",
            vectors=0,
        )
        features = extract_page_features(page)
        self.assertFalse(features.has_strong_title_block)
        self.assertTrue(features.has_weak_title_block)
        self.assertFalse(features.has_title_block_indicator)
        self.assertFalse(features.has_strict_drawing_layout)

        res = classify_page(page)
        self.assertNotEqual(res["predicted_category"], PageDocumentCategory.MEP.value)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.UNKNOWN.value)

    def test_drawing_evidence_conflicting_with_contract_context_needs_review(self) -> None:
        page = _page(
            raw_text=(
                "Conditions of Contract\n"
                "Mechanical and electrical conduit works subject to arbitration.\n"
                "DWG NO: E-101\n"
                "SCALE 1:100"
            ),
            orientation="landscape",
            width=1191.0,
            height=842.0,
            vectors=60,
        )
        res = classify_page(page)
        self.assertEqual(res["predicted_category"], PageDocumentCategory.NEEDS_REVIEW.value)
        self.assertEqual(res["review_status"], "needs_review")
        self.assertEqual(res["decision_reason"], "drawing_conflicts_with_contract_context")
        self.assertEqual(res["runner_up_category"], PageDocumentCategory.MEP.value)

    def test_bare_sheet_no_in_prose_does_not_trigger_strong_title_block(self) -> None:
        page = _page(
            raw_text=(
                "The sheet no is given in the annexure.\n"
                "Mechanical and electrical works shall conform to tender requirements."
            ),
            orientation="portrait",
            vectors=0,
        )
        features = extract_page_features(page)
        self.assertFalse(features.has_strong_title_block)
        self.assertFalse(features.has_strict_drawing_layout)

    def test_scale_alone_on_portrait_text_page_does_not_trigger_drawing_layout(self) -> None:
        page = _page(
            raw_text=(
                "Note: prepare electrical and plumbing layout at scale 1:100 for submission."
            ),
            orientation="portrait",
            vectors=0,
        )
        features = extract_page_features(page)
        self.assertTrue(features.has_scale_indicator)
        self.assertFalse(features.has_strict_drawing_layout)


if __name__ == "__main__":
    unittest.main()
