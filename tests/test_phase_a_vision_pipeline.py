import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
from PIL import Image

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

from backend.main import read_exif_gps
from backend.services.construction_vision_pipeline import (
    DEFAULT_PROMPT_PROFILE,
    PROMPT_PROFILES,
    ConstructionVisionPipeline,
    resolve_prompt_profile,
)
from backend.services.sam2_service import SAM2Service


def _make_fake_exif_image(gps_ifd: dict | None):
    fake_exif = MagicMock()
    fake_exif.get_ifd.return_value = gps_ifd
    fake_image = MagicMock()
    fake_image.getexif.return_value = fake_exif
    return fake_image


class TestPromptProfiles(unittest.TestCase):
    def test_all_expected_profiles_exist(self):
        self.assertEqual(
            set(PROMPT_PROFILES.keys()),
            {"general", "structural", "earthwork", "equipment", "masonry"},
        )
        for name, prompt in PROMPT_PROFILES.items():
            resolved_name, resolved_prompt = resolve_prompt_profile(f"  {name.upper()}  ")
            self.assertEqual(resolved_name, name)
            self.assertEqual(resolved_prompt, prompt)

    def test_default_and_invalid_profile_fallback(self):
        self.assertEqual(
            resolve_prompt_profile(None),
            (DEFAULT_PROMPT_PROFILE, PROMPT_PROFILES[DEFAULT_PROMPT_PROFILE]),
        )
        self.assertEqual(
            resolve_prompt_profile("   "),
            (DEFAULT_PROMPT_PROFILE, PROMPT_PROFILES[DEFAULT_PROMPT_PROFILE]),
        )
        with self.assertLogs("backend.services.construction_vision_pipeline", level="WARNING"):
            resolved_name, resolved_prompt = resolve_prompt_profile("nonexistent_profile")
        self.assertEqual(resolved_name, DEFAULT_PROMPT_PROFILE)
        self.assertEqual(resolved_prompt, PROMPT_PROFILES[DEFAULT_PROMPT_PROFILE])


class TestSAM2SegmentMany(unittest.TestCase):
    def test_empty_boxes_returns_empty_list(self):
        service = SAM2Service()
        service.predictor = MagicMock()
        img = Image.new("RGB", (20, 20), color="white")
        self.assertEqual(service.segment_many(img, []), [])
        service.predictor.set_image.assert_not_called()

    def test_skips_invalid_boxes_and_empty_scores_safely(self):
        service = SAM2Service()
        service.predictor = MagicMock()
        good_mask = np.zeros((20, 20), dtype=np.uint8)
        good_mask[2:10, 2:10] = 1
        service.predictor.predict.side_effect = [
            (np.array([good_mask]), np.array([]), None),  # empty scores
            (np.array([good_mask]), np.array([0.92]), None),  # valid
        ]
        img = Image.new("RGB", (20, 20), color="gray")
        boxes = [
            {"object_id": 1, "label": "bad", "box": {"x1": 15, "y1": 0, "x2": 5, "y2": 10}},
            {"object_id": 2, "label": "empty_scores", "box": {"x1": 1, "y1": 1, "x2": 8, "y2": 8}},
            {"object_id": 3, "label": "column", "box": {"x1": 2, "y1": 2, "x2": 10, "y2": 10}},
        ]

        results = service.segment_many(img, boxes)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["object_id"], 3)
        self.assertEqual(results[0]["label"], "column")
        self.assertAlmostEqual(results[0]["score"], 0.92, places=4)
        self.assertEqual(results[0]["area_pixels"], 64)

    def test_missing_label_wrong_mask_shape_and_prediction_exception(self):
        service = SAM2Service()
        service.predictor = MagicMock()
        wrong_shape_mask = np.zeros((10, 10), dtype=np.uint8)
        good_mask = np.zeros((20, 20), dtype=np.uint8)
        good_mask[2:6, 2:6] = 1
        service.predictor.predict.side_effect = [
            RuntimeError("SAM2 failure"),
            (np.array([wrong_shape_mask]), np.array([0.85]), None),
            (np.array([good_mask]), np.array([0.93]), None),
        ]
        img = Image.new("RGB", (20, 20), color="gray")
        boxes = [
            {"object_id": 1, "box": {"x1": 1, "y1": 1, "x2": 5, "y2": 5}},  # missing label
            {"object_id": 2, "label": "   ", "box": {"x1": 1, "y1": 1, "x2": 5, "y2": 5}},  # blank label
            {"object_id": 3, "label": "beam", "box": {"x1": 1, "y1": 1, "x2": 5, "y2": 5}},  # exception
            {"object_id": 4, "label": "slab", "box": {"x1": 1, "y1": 1, "x2": 5, "y2": 5}},  # wrong mask shape
            {"object_id": 5, "label": "column", "box": {"x1": 2, "y1": 2, "x2": 6, "y2": 6}},  # valid
        ]
        results = service.segment_many(img, boxes)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["object_id"], 5)
        self.assertEqual(results[0]["label"], "column")
        self.assertEqual(results[0]["area_pixels"], 16)


class TestPipelineIntegration(unittest.TestCase):
    def _build_pipeline(self, detections: list[dict], seg_results: list[dict] | None = None):
        pipeline = ConstructionVisionPipeline()
        pipeline.models_loaded = True
        pipeline.grounding_dino = MagicMock()
        pipeline.grounding_dino.detect.return_value = {"detections": detections}
        pipeline.sam2 = MagicMock()
        pipeline.sam2.segment_many.return_value = seg_results if seg_results is not None else []
        return pipeline

    def test_pipeline_reuses_segment_many_and_preserves_response_shape(self):
        mask = np.zeros((10, 20), dtype=bool)
        mask[1:5, 2:8] = True
        detections = [
            {
                "object_id": 1,
                "label": "column",
                "confidence": 0.87,
                "box": {"x1": 2, "y1": 1, "x2": 8, "y2": 5},
            }
        ]
        seg_results = [
            {
                "object_id": 1,
                "label": "column",
                "box": {"x1": 2, "y1": 1, "x2": 8, "y2": 5},
                "mask": mask,
                "score": 0.94,
                "area_pixels": int(np.count_nonzero(mask)),
            }
        ]
        pipeline = self._build_pipeline(detections, seg_results)

        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "site.png"
            out_dir = Path(tmp) / "out"
            Image.new("RGB", (20, 10), color="blue").save(img_path, format="PNG")

            result = pipeline.process_image(
                image_path=img_path,
                output_dir=out_dir,
                prompt_profile="structural",
            )

            pipeline.sam2.segment_many.assert_called_once()
            self.assertEqual(result["prompt_profile"], "structural")
            self.assertEqual(result["prompt"], PROMPT_PROFILES["structural"])
            self.assertEqual(result["image_width"], 20)
            self.assertEqual(result["image_height"], 10)
            self.assertEqual(result["detection_count"], 1)
            self.assertEqual(result["segmentation_count"], 1)
            self.assertEqual(len(result["objects"]), 1)
            obj = result["objects"][0]
            self.assertEqual(obj["object_id"], "object_001")
            self.assertEqual(obj["label"], "column")
            self.assertEqual(obj["detection_confidence"], 0.87)
            self.assertAlmostEqual(obj["segmentation_score"], 0.94, places=4)
            self.assertEqual(obj["mask_area_pixels"], 24)
            self.assertTrue((out_dir / "object_001_mask.png").is_file())
            self.assertTrue((out_dir / "annotated_image.jpg").is_file())
            saved = json.loads((out_dir / "results.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["prompt_profile"], "structural")

    def test_empty_detections_skips_sam2_and_returns_valid_result(self):
        pipeline = self._build_pipeline([], [])
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "empty.png"
            out_dir = Path(tmp) / "out"
            Image.new("RGB", (20, 10), color="white").save(img_path, format="PNG")

            result = pipeline.process_image(
                image_path=img_path,
                output_dir=out_dir,
                prompt_profile="earthwork",
            )
            pipeline.sam2.segment_many.assert_not_called()
            self.assertEqual(result["detection_count"], 0)
            self.assertEqual(result["segmentation_count"], 0)
            self.assertEqual(result["objects"], [])
            self.assertEqual(result["prompt_profile"], "earthwork")
            self.assertTrue((out_dir / "annotated_image.jpg").is_file())

    def test_custom_prompt_remains_backward_compatible(self):
        pipeline = self._build_pipeline([], [])
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "site.png"
            out_dir = Path(tmp) / "out"
            Image.new("RGB", (10, 10), color="white").save(img_path, format="PNG")
            result = pipeline.process_image(
                image_path=img_path,
                prompt="excavator . worker .",
                output_dir=out_dir,
            )
            self.assertEqual(result["prompt"], "excavator . worker .")
            self.assertEqual(result["prompt_profile"], "custom")
            self.assertEqual(result["segmentation_status"], "no_detections")

    def test_mixed_case_profile_preserved_with_explicit_prompt(self):
        for raw_profile in ("STRUCTURAL", "Structural", " structural "):
            pipeline = self._build_pipeline([], [])
            with tempfile.TemporaryDirectory() as tmp:
                img_path = Path(tmp) / "site.png"
                out_dir = Path(tmp) / "out"
                Image.new("RGB", (10, 10), color="white").save(img_path, format="PNG")
                result = pipeline.process_image(
                    image_path=img_path,
                    prompt="column . beam .",
                    prompt_profile=raw_profile,
                    output_dir=out_dir,
                )
                self.assertEqual(result["prompt_profile"], "structural")
                self.assertEqual(result["prompt"], "column . beam .")

    def test_segmentation_status_failed_and_partial(self):
        detections = [
            {"object_id": 1, "label": "column", "confidence": 0.8, "box": {"x1": 1, "y1": 1, "x2": 5, "y2": 5}},
            {"object_id": 2, "label": "beam", "confidence": 0.9, "box": {"x1": 5, "y1": 1, "x2": 9, "y2": 5}},
        ]
        # All failed
        pipeline_failed = self._build_pipeline(detections, [])
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "site.png"
            out_dir = Path(tmp) / "out"
            Image.new("RGB", (10, 10), color="white").save(img_path, format="PNG")
            with self.assertLogs("backend.services.construction_vision_pipeline", level="ERROR"):
                res_failed = pipeline_failed.process_image(image_path=img_path, output_dir=out_dir)
            self.assertEqual(res_failed["detection_count"], 2)
            self.assertEqual(res_failed["segmentation_count"], 0)
            self.assertEqual(res_failed["segmentation_status"], "failed")
            saved = json.loads((out_dir / "results.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["segmentation_status"], "failed")

        # Partial failure
        mask = np.zeros((10, 10), dtype=bool)
        mask[1:5, 5:9] = True
        pipeline_partial = self._build_pipeline(
            detections,
            [
                {
                    "object_id": 2,
                    "label": "beam",
                    "box": {"x1": 5, "y1": 1, "x2": 9, "y2": 5},
                    "mask": mask,
                    "score": 0.91,
                    "area_pixels": int(np.count_nonzero(mask)),
                }
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "site.png"
            out_dir = Path(tmp) / "out"
            Image.new("RGB", (10, 10), color="white").save(img_path, format="PNG")
            with self.assertLogs("backend.services.construction_vision_pipeline", level="WARNING"):
                res_partial = pipeline_partial.process_image(image_path=img_path, output_dir=out_dir)
            self.assertEqual(res_partial["segmentation_status"], "partial_failure")
            self.assertEqual(res_partial["objects"][0]["object_id"], "object_002")
            self.assertEqual(res_partial["objects"][0]["detection_confidence"], 0.9)

    def test_exif_orientation_transposed_once_and_original_bytes_preserved(self):
        observed_dino_sizes = []
        observed_sam_sizes = []

        pipeline = ConstructionVisionPipeline()
        pipeline.models_loaded = True

        def fake_detect(image_path: str, prompt: str):
            with Image.open(image_path) as det_img:
                observed_dino_sizes.append(det_img.size)
            return {
                "detections": [
                    {
                        "object_id": 1,
                        "label": "beam",
                        "confidence": 0.9,
                        "box": {"x1": 1, "y1": 1, "x2": 10, "y2": 20},
                    }
                ]
            }

        def fake_segment_many(image, detections):
            observed_sam_sizes.append(image.size)
            mask = np.zeros((image.height, image.width), dtype=bool)
            mask[1:10, 1:10] = True
            return [
                {
                    "object_id": 1,
                    "label": "beam",
                    "box": detections[0]["box"],
                    "mask": mask,
                    "score": 0.9,
                    "area_pixels": int(np.count_nonzero(mask)),
                }
            ]

        pipeline.grounding_dino = SimpleNamespace(detect=fake_detect)
        pipeline.sam2 = SimpleNamespace(segment_many=fake_segment_many)

        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "rotated.jpg"
            out_dir = Path(tmp) / "out"
            raw = Image.new("RGB", (40, 20), color="red")
            exif = raw.getexif()
            exif[274] = 6  # Rotate 90 CW -> transposed size should be (20, 40)
            raw.save(img_path, format="JPEG", exif=exif)
            original_bytes = img_path.read_bytes()

            result = pipeline.process_image(image_path=img_path, output_dir=out_dir)

            self.assertEqual(observed_dino_sizes, [(20, 40)])
            self.assertEqual(observed_sam_sizes, [(20, 40)])
            self.assertEqual(result["image_width"], 20)
            self.assertEqual(result["image_height"], 40)
            with Image.open(out_dir / "annotated_image.jpg") as ann:
                self.assertEqual(ann.size, (20, 40))
            self.assertEqual(img_path.read_bytes(), original_bytes)


class TestGPSValidation(unittest.TestCase):
    def test_valid_gps_and_bytes_ref(self):
        img = _make_fake_exif_image(
            {1: b"S", 2: (33, 52, 7.68), 3: b"W", 4: (118, 14, 37.32)}
        )
        lat, lng = read_exif_gps(img)
        self.assertAlmostEqual(lat, -(33 + 52 / 60 + 7.68 / 3600), places=5)
        self.assertAlmostEqual(lng, -(118 + 14 / 60 + 37.32 / 3600), places=5)

    def test_gps_boundaries_accepted_and_out_of_range_rejected(self):
        img_valid_edge = _make_fake_exif_image(
            {1: "N", 2: (90, 0, 0), 3: "E", 4: (180, 0, 0)}
        )
        self.assertEqual(read_exif_gps(img_valid_edge), (90.0, 180.0))

        img_bad = _make_fake_exif_image(
            {1: "N", 2: (91, 0, 0), 3: "E", 4: (181, 0, 0)}
        )
        self.assertEqual(read_exif_gps(img_bad), (None, None))

    def test_missing_and_malformed_gps_return_none(self):
        self.assertEqual(read_exif_gps(_make_fake_exif_image(None)), (None, None))
        self.assertEqual(read_exif_gps(_make_fake_exif_image({})), (None, None))
        self.assertEqual(
            read_exif_gps(_make_fake_exif_image({1: "N", 2: (10, 20), 3: "E", 4: ("bad", 0, 0)})),
            (None, None),
        )
        self.assertEqual(
            read_exif_gps(_make_fake_exif_image({1: "N", 2: (float("nan"), 0, 0), 3: "E", 4: (float("inf"), 0, 0)})),
            (None, None),
        )

    def test_independent_latitude_longitude_and_ref_validation(self):
        # Valid latitude preserved when longitude is malformed
        img_good_lat_bad_lng = _make_fake_exif_image(
            {1: "N", 2: (13, 4, 57.72), 3: "E", 4: ("bad", 0, 0)}
        )
        lat, lng = read_exif_gps(img_good_lat_bad_lng)
        self.assertAlmostEqual(lat, 13 + 4 / 60 + 57.72 / 3600, places=5)
        self.assertIsNone(lng)

        # Invalid/missing refs rejected
        self.assertEqual(
            read_exif_gps(_make_fake_exif_image({1: "X", 2: (10, 0, 0), 3: None, 4: (20, 0, 0)})),
            (None, None),
        )
        # Minutes/seconds >= 60 or negative rejected
        self.assertEqual(
            read_exif_gps(_make_fake_exif_image({1: "N", 2: (10, 60, 0), 3: "E", 4: (20, 0, -1)})),
            (None, None),
        )
        # Zero-division rational handled safely without discarding other valid coord
        class ZeroDivRational:
            def __float__(self):
                raise ZeroDivisionError("division by zero")

        lat2, lng2 = read_exif_gps(
            _make_fake_exif_image({1: "N", 2: (ZeroDivRational(), 0, 0), 3: "W", 4: (75, 0, 0)})
        )
        self.assertIsNone(lat2)
        self.assertEqual(lng2, -75.0)


if __name__ == "__main__":
    unittest.main()
