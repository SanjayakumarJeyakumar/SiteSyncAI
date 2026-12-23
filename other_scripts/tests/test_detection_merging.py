"""Synthetic unit tests for detection coordinate restoration and cross-tile merging."""

from __future__ import annotations

import math
import unittest

from other_scripts.detection_merging import (
    compute_io_min,
    compute_iou,
    evaluate_clusters_against_truth,
    match_class_aware_iou,
    match_confidence_nms,
    match_conservative,
    match_iou_only,
    restore_detection,
    restore_tile_detections,
    run_all_strategies,
)
from other_scripts.image_tiling import Tile

IMG_W = 5472
IMG_H = 3648


class TestCoordinateRestoration(unittest.TestCase):
    def setUp(self) -> None:
        self.tile_00 = Tile("tile_r00_c00", 0, 0, 1024, 1024)
        self.tile_01 = Tile("tile_r00_c01", 890, 0, 1024, 1024)
        self.tile_edge = Tile("tile_r03_c05", 4448, 2624, 1024, 1024)

    def test_xyxy_abs_grounding_dino_schema(self) -> None:
        det = {
            "object_id": 1,
            "label": "Excavator",
            "confidence": 0.82,
            "box": {"x1": 900.0, "y1": 100.5, "x2": 1000.0, "y2": 220.5},
        }
        g = restore_detection(det, self.tile_01, IMG_W, IMG_H, coordinate_format="xyxy_abs")
        self.assertEqual(g.box, {"x1": 1790.0, "y1": 100.5, "x2": 1890.0, "y2": 220.5})
        self.assertEqual(g.source_tile_id, "tile_r00_c01")
        self.assertEqual(g.source_object_id, 1)
        self.assertEqual(g.label, "Excavator")
        self.assertEqual(g.normalized_label, "excavator")
        self.assertAlmostEqual(g.confidence, 0.82)
        self.assertFalse(g.was_clipped)

    def test_results_json_schema_supported(self) -> None:
        det = {
            "object_id": "object_004",
            "label": "construction worker",
            "detection_confidence": 0.67,
            "bounding_box": {"x1": 50.0, "y1": 60.0, "x2": 120.0, "y2": 180.0},
        }
        g = restore_detection(det, self.tile_01, IMG_W, IMG_H)
        self.assertEqual(g.box, {"x1": 940.0, "y1": 60.0, "x2": 1010.0, "y2": 180.0})
        self.assertAlmostEqual(g.confidence, 0.67)
        self.assertEqual(g.source_object_id, "object_004")

    def test_cxcywh_norm_and_xyxy_norm(self) -> None:
        det_cxcywh = {
            "object_id": 2,
            "label": "truck",
            "confidence": 0.75,
            "box": [0.5, 0.5, 0.25, 0.5],
        }
        g1 = restore_detection(det_cxcywh, self.tile_01, IMG_W, IMG_H, coordinate_format="cxcywh_norm")
        self.assertEqual(g1.box, {"x1": 1274.0, "y1": 256.0, "x2": 1530.0, "y2": 768.0})

        det_xyxy_norm = {
            "object_id": 3,
            "label": "truck",
            "confidence": 0.74,
            "box": [0.375, 0.25, 0.625, 0.75],
        }
        g2 = restore_detection(det_xyxy_norm, self.tile_01, IMG_W, IMG_H, coordinate_format="xyxy_norm")
        self.assertEqual(g2.box, g1.box)

    def test_detection_touching_image_boundaries_and_clipping(self) -> None:
        det = {
            "object_id": 1,
            "label": "building",
            "confidence": 0.90,
            "box": {"x1": 920.0, "y1": 800.0, "x2": 1040.0, "y2": 1030.0},
        }
        g = restore_detection(det, self.tile_edge, IMG_W, IMG_H)
        self.assertEqual(g.box, {"x1": 5368.0, "y1": 3424.0, "x2": float(IMG_W), "y2": float(IMG_H)})
        self.assertTrue(g.was_clipped)
        self.assertTrue(g.touches_image_boundary)
        self.assertFalse(g.touches_tile_boundary)

    def test_invalid_coordinates_rejected(self) -> None:
        bad_cases = [
            # inverted x
            {"object_id": 1, "label": "worker", "confidence": 0.5, "box": {"x1": 100, "y1": 10, "x2": 50, "y2": 80}},
            # zero height
            {"object_id": 2, "label": "worker", "confidence": 0.5, "box": {"x1": 10, "y1": 50, "x2": 80, "y2": 50}},
            # NaN coordinate
            {"object_id": 3, "label": "worker", "confidence": 0.5, "box": {"x1": math.nan, "y1": 10, "x2": 80, "y2": 50}},
            # missing key
            {"object_id": 4, "label": "worker", "confidence": 0.5, "box": {"x1": 10, "y1": 10, "x2": 80}},
            # out-of-range confidence
            {"object_id": 5, "label": "worker", "confidence": 1.2, "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 80}},
            # empty label
            {"object_id": 6, "label": "   ", "confidence": 0.5, "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 80}},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    restore_detection(bad, self.tile_00, IMG_W, IMG_H)

        # skip_invalid collects errors without aborting valid detections
        valid = {"object_id": 7, "label": "worker", "confidence": 0.6, "box": {"x1": 10, "y1": 10, "x2": 80, "y2": 80}}
        restored, errors = restore_tile_detections(
            [bad_cases[0], valid],
            self.tile_00,
            IMG_W,
            IMG_H,
            skip_invalid=True,
        )
        self.assertEqual(len(restored), 1)
        self.assertEqual(len(errors), 1)


class TestDuplicateMatchingStrategies(unittest.TestCase):
    def setUp(self) -> None:
        self.t00 = Tile("tile_r00_c00", 0, 0, 1024, 1024)
        self.t01 = Tile("tile_r00_c01", 890, 0, 1024, 1024)
        self.t10 = Tile("tile_r01_c00", 0, 875, 1024, 1024)
        self.t11 = Tile("tile_r01_c01", 890, 875, 1024, 1024)

    def _r(self, tile: Tile, oid: int, label: str, conf: float, x1: float, y1: float, x2: float, y2: float):
        return restore_detection(
            {"object_id": oid, "label": label, "confidence": conf, "box": {"x1": x1, "y1": y1, "x2": x2, "y2": y2}},
            tile=tile,
            image_width=IMG_W,
            image_height=IMG_H,
        )

    def test_case_1_same_object_in_two_overlapping_tiles(self) -> None:
        # Global object at (910, 200, 990, 320) seen in both t00 and t01
        d1 = self._r(self.t00, 1, "excavator", 0.88, 910, 200, 990, 320)
        d2 = self._r(self.t01, 1, "excavator", 0.79, 22, 203, 102, 322)
        truth = {d1.detection_id: "gt_exc_1", d2.detection_id: "gt_exc_1"}

        for name, merged in run_all_strategies([d1, d2]).items():
            ev = evaluate_clusters_against_truth(merged, truth)
            with self.subTest(strategy=name):
                self.assertEqual(ev["output_count"], 1)
                self.assertEqual(ev["false_merges"], 0)
                self.assertEqual(ev["missed_duplicates"], 0)
                self.assertEqual(set(merged[0].source_tile_ids), {"tile_r00_c00", "tile_r00_c01"})

    def test_case_2_two_distinct_nearby_objects(self) -> None:
        # Two workers side-by-side inside the same tile with slight box overlap (IoU ~0.27)
        d1 = self._r(self.t00, 1, "construction worker", 0.85, 200, 200, 280, 360)
        d2 = self._r(self.t00, 2, "construction worker", 0.81, 250, 205, 330, 365)
        self.assertLess(compute_iou(d1.box, d2.box), 0.50)

        for name, merged in run_all_strategies([d1, d2]).items():
            with self.subTest(strategy=name):
                self.assertEqual(len(merged), 2)

        # Even if two distinct nearby objects overlap heavily (IoU >= 0.50) in the SAME tile,
        # conservative strategy preserves both because per-tile NMS already ran.
        d3 = self._r(self.t00, 3, "construction worker", 0.84, 400, 200, 500, 360)
        d4 = self._r(self.t00, 4, "construction worker", 0.80, 420, 202, 520, 362)
        self.assertGreaterEqual(compute_iou(d3.box, d4.box), 0.50)
        self.assertEqual(len(match_class_aware_iou([d3, d4])), 1)  # false merge
        self.assertEqual(len(match_conservative([d3, d4])), 2)  # preserved

    def test_case_3_same_box_different_labels(self) -> None:
        d1 = self._r(self.t00, 1, "excavator", 0.86, 910, 300, 1000, 420)
        d2 = self._r(self.t01, 1, "truck", 0.72, 20, 300, 110, 420)
        truth = {d1.detection_id: "gt_exc", d2.detection_id: "gt_truck"}

        iou_only_ev = evaluate_clusters_against_truth(match_iou_only([d1, d2]), truth)
        self.assertEqual(iou_only_ev["false_merges"], 1)

        cons_ev = evaluate_clusters_against_truth(match_conservative([d1, d2]), truth)
        self.assertEqual(cons_ev["output_count"], 2)
        self.assertEqual(cons_ev["false_merges"], 0)

    def test_case_4_partially_overlapping_detections_preserved(self) -> None:
        # IoU ~ 0.35 (insufficient evidence for duplication without boundary truncation)
        d1 = self._r(self.t00, 1, "crane", 0.77, 895, 100, 995, 220)
        d2 = self._r(self.t01, 1, "crane", 0.73, 45, 100, 145, 220)
        iou = compute_iou(d1.box, d2.box)
        self.assertGreater(iou, 0.20)
        self.assertLess(iou, 0.50)

        merged = match_conservative([d1, d2])
        self.assertEqual(len(merged), 2)

    def test_case_7_different_confidence_scores_selects_highest(self) -> None:
        d_low = self._r(self.t00, 1, "truck", 0.41, 910, 400, 1000, 500)
        d_high = self._r(self.t01, 1, "truck", 0.91, 20, 400, 110, 500)

        merged = match_conservative([d_low, d_high])
        self.assertEqual(len(merged), 1)
        self.assertAlmostEqual(merged[0].confidence, 0.91)
        self.assertEqual(merged[0].box, d_high.box)
        self.assertEqual(merged[0].member_confidences, (0.91, 0.41))

    def test_case_8_three_or_more_duplicates_across_corner_overlap(self) -> None:
        # Object near (940, 920) appears in all 4 overlapping corner tiles
        d1 = self._r(self.t00, 1, "excavator", 0.88, 910, 900, 1010, 990)
        d2 = self._r(self.t01, 1, "excavator", 0.84, 22, 902, 120, 992)
        d3 = self._r(self.t10, 1, "excavator", 0.80, 912, 26, 1009, 115)
        d4 = self._r(self.t11, 1, "excavator", 0.76, 21, 25, 119, 116)
        truth = {d.detection_id: "gt_corner_exc" for d in (d1, d2, d3, d4)}

        merged = match_conservative([d1, d2, d3, d4])
        ev = evaluate_clusters_against_truth(merged, truth)
        self.assertEqual(ev["output_count"], 1)
        self.assertEqual(ev["false_merges"], 0)
        self.assertEqual(ev["missed_duplicates"], 0)
        self.assertEqual(merged[0].merged_from_count, 4)

    def test_case_9_object_crossing_tile_boundary_truncated_fragment(self) -> None:
        # Full truck in t01: global (950, 200, 1250, 340) -> t01 (60, 200, 360, 340)
        # Truncated fragment in t00 touching right edge x=1024: global (950, 200, 1024, 340)
        d_full = self._r(self.t01, 1, "truck", 0.89, 60, 200, 360, 340)
        d_frag = self._r(self.t00, 1, "truck", 0.71, 950, 200, 1024, 340)
        self.assertTrue(d_frag.touches_tile_boundary)
        self.assertLess(compute_iou(d_full.box, d_frag.box), 0.30)
        self.assertAlmostEqual(compute_io_min(d_full.box, d_frag.box), 1.0, places=3)

        # Standard IoU-only / class-aware IoU / NMS miss this duplicate!
        self.assertEqual(len(match_iou_only([d_full, d_frag])), 2)
        self.assertEqual(len(match_class_aware_iou([d_full, d_frag])), 2)
        self.assertEqual(len(match_confidence_nms([d_full, d_frag])), 2)

        # Conservative strategy merges the truncated boundary fragment with the full box
        merged = match_conservative([d_full, d_frag])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].box, d_full.box)
        self.assertIn("truncated fragment", merged[0].merge_reason)


if __name__ == "__main__":
    unittest.main()
