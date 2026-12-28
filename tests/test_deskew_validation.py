"""Dedicated unit tests for Lesson 4.1 conditional Hough deskewing."""

from __future__ import annotations

import unittest

import cv2
import numpy as np

from tests.deskew_validation import (
    DEFAULT_DESKEW_THRESHOLD_DEG,
    DEFAULT_MAX_WEIGHTED_MAD_DEG,
    DEFAULT_MIN_LINE_COUNT,
    apply_deskew,
    estimate_skew_angle_hough,
    map_point_to_original,
    map_polygon_to_original,
    polygon_signed_area,
)


def _make_ruled_page(angle_deg: float = 0.0, *, w: int = 1200, h: int = 1600) -> np.ndarray:
    img = np.full((h, w, 3), 255, dtype=np.uint8)
    for y in range(250, 1200, 90):
        cv2.line(img, (150, y), (w - 150, y), (20, 20, 20), 3)
    if angle_deg != 0.0:
        M = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle_deg, 1.0)
        img = cv2.warpAffine(
            img,
            M,
            (w, h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(255, 255, 255),
        )
    return img


class TestDeskewValidation(unittest.TestCase):
    def test_positive_and_negative_rotation_recovery(self):
        for applied_ccw in (2.0, -2.0, 5.0, -5.0):
            with self.subTest(applied_ccw=applied_ccw):
                img = _make_ruled_page(applied_ccw)
                corrected, meta = apply_deskew(img)
                self.assertTrue(meta["applied"])
                # OpenCV CCW rotation by +alpha yields image slope angle -alpha
                self.assertAlmostEqual(meta["estimated_angle_deg"], -applied_ccw, delta=0.45)
                res_angle, _ = estimate_skew_angle_hough(corrected)
                self.assertLessEqual(abs(res_angle), 0.5)

    def test_near_zero_skew_not_rotated(self):
        img = _make_ruled_page(0.0)
        out, meta = apply_deskew(img)
        self.assertFalse(meta["applied"])
        self.assertEqual(meta["reason"], "below_threshold")
        self.assertIs(out, img)

    def test_threshold_boundary(self):
        # 0.3 deg below 0.5 threshold -> not applied; 1.0 deg above 0.5 threshold -> applied
        img_small = _make_ruled_page(0.2)
        _, meta_small = apply_deskew(img_small, threshold_deg=DEFAULT_DESKEW_THRESHOLD_DEG)
        self.assertFalse(meta_small["applied"])
        img_big = _make_ruled_page(1.0)
        _, meta_big = apply_deskew(img_big, threshold_deg=DEFAULT_DESKEW_THRESHOLD_DEG)
        self.assertTrue(meta_big["applied"])

    def test_invalid_image_input_raises(self):
        with self.assertRaises(TypeError):
            apply_deskew(None)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            apply_deskew(np.array([]))
        with self.assertRaises(ValueError):
            apply_deskew(np.zeros((10, 10, 5), dtype=np.uint8))

    def test_hough_detection_failure_on_blank_image(self):
        blank = np.full((800, 600, 3), 255, dtype=np.uint8)
        ang, meta = estimate_skew_angle_hough(blank)
        self.assertEqual(ang, 0.0)
        self.assertEqual(meta["line_count"], 0)
        self.assertEqual(meta["status"], "blank_or_constant")
        out, dmeta = apply_deskew(blank)
        self.assertFalse(dmeta["applied"])
        self.assertIs(out, blank)

    def test_excessive_angle_rejected(self):
        img = _make_ruled_page(10.0)
        out, meta = apply_deskew(img, max_correction_deg=8.0)
        self.assertFalse(meta["applied"])
        self.assertEqual(meta["reason"], "exceeds_max_correction")
        self.assertIs(out, img)

    def test_expand_canvas_preserves_image_borders_and_coordinates(self):
        img = _make_ruled_page(5.0)
        h, w = img.shape[:2]
        out, meta = apply_deskew(img, expand_canvas=True)
        self.assertTrue(meta["applied"])
        self.assertGreater(out.shape[0], h)
        self.assertGreater(out.shape[1], w)
        # Forward + inverse affine roundtrip check on a known pixel
        M = meta["transform_matrix_2x3"]
        M_inv = meta["inverse_matrix_2x3"]
        px, py = 300.0, 500.0
        tx = M[0][0] * px + M[0][1] * py + M[0][2]
        ty = M[1][0] * px + M[1][1] * py + M[1][2]
        rx, ry = map_point_to_original(tx, ty, M_inv)
        self.assertAlmostEqual(rx, px, delta=0.05)
        self.assertAlmostEqual(ry, py, delta=0.05)

    def test_high_angle_spread_rejected_and_preserves_original(self):
        # Mix horizontal lines with tilted lines to produce spread > 0.45 deg
        img = np.full((1200, 1200, 3), 255, dtype=np.uint8)
        for y in (200, 300, 400, 500):
            cv2.line(img, (120, y), (1080, y), (20, 20, 20), 4)
        for y in (650, 750, 850, 950):
            cv2.line(img, (120, y), (1080, y - 180), (20, 20, 20), 4)
        out, meta = apply_deskew(img, max_weighted_mad_deg=DEFAULT_MAX_WEIGHTED_MAD_DEG)
        self.assertFalse(meta["applied"])
        self.assertEqual(meta["reason"], "high_angle_spread")
        self.assertGreater(meta["weighted_mad_deg"], DEFAULT_MAX_WEIGHTED_MAD_DEG)
        self.assertIs(out, img)
        # Disabling the gate permits rotation with the exact same estimated angle
        _, meta_off = apply_deskew(img, max_weighted_mad_deg=None)
        self.assertTrue(meta_off["applied"])
        self.assertEqual(meta_off["estimated_angle_deg"], meta["estimated_angle_deg"])

    def test_polygon_corner_inverse_mapping_and_ordering(self):
        img = _make_ruled_page(3.5)
        _, meta = apply_deskew(img, expand_canvas=True)
        self.assertTrue(meta["applied"])
        corners = [(200.0, 300.0), (500.0, 300.0), (500.0, 360.0), (200.0, 360.0)]
        orig_poly = map_polygon_to_original(corners, meta["inverse_matrix_2x3"])
        self.assertEqual(len(orig_poly), 4)
        # Proper rotation preserves signed orientation (positive area in image coords)
        self.assertGreater(polygon_signed_area(corners), 0.0)
        self.assertGreater(polygon_signed_area(orig_poly), 0.0)
        # Forward transform roundtrip recovers all 4 corners closely
        M = meta["transform_matrix_2x3"]
        for (cx, cy), (ox, oy) in zip(corners, orig_poly):
            rx = M[0][0] * ox + M[0][1] * oy + M[0][2]
            ry = M[1][0] * ox + M[1][1] * oy + M[1][2]
            self.assertAlmostEqual(rx, cx, delta=0.05)
            self.assertAlmostEqual(ry, cy, delta=0.05)

    def test_insufficient_line_support_rejected_and_preserves_original(self):
        # Short single tilted line (line_count=5) should be rejected at min_line_count=10
        img = np.full((1200, 1200, 3), 255, dtype=np.uint8)
        cv2.line(img, (150, 600), (330, 588), (20, 20, 20), 1)
        out, meta = apply_deskew(img, min_line_count=DEFAULT_MIN_LINE_COUNT)
        self.assertFalse(meta["applied"])
        self.assertEqual(meta["reason"], "insufficient_line_support")
        self.assertGreater(abs(meta["estimated_angle_deg"]), DEFAULT_DESKEW_THRESHOLD_DEG)
        self.assertLess(meta["line_count"], DEFAULT_MIN_LINE_COUNT)
        self.assertIsNotNone(meta.get("hough_seconds"))
        self.assertIs(out, img)
        # Lowering min_line_count to 1 allows correction with identical angle
        _, meta_allow = apply_deskew(img, min_line_count=1)
        self.assertTrue(meta_allow["applied"])
        self.assertEqual(meta_allow["estimated_angle_deg"], meta["estimated_angle_deg"])


if __name__ == "__main__":
    unittest.main()
