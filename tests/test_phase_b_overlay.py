import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import cv2
import numpy as np
from fastapi import HTTPException
from fastapi.responses import FileResponse
from PIL import Image

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

import backend.api.routes.projects as projects_routes
from backend.services.construction_vision_pipeline import ConstructionVisionPipeline
from backend.services.segmentation_overlay_service import (
    OVERLAY_FILENAME,
    color_for_object_id,
    generate_segmentation_overlay,
)


def _save_mask(path: Path, mask: np.ndarray) -> None:
    Image.fromarray((mask.astype(np.uint8) * 255)).save(path, format="PNG")


class TestSegmentationOverlayService(unittest.TestCase):
    def test_deterministic_colors_and_alpha_validation(self):
        c1 = color_for_object_id("object_001")
        c2 = color_for_object_id("object_001")
        self.assertEqual(c1, c2)
        self.assertEqual(len(c1), 3)
        self.assertTrue(all(0 <= ch <= 255 for ch in c1))

        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "orig.png"
            Image.new("RGB", (20, 20), color=(100, 100, 100)).save(img_path, format="PNG")
            with self.assertRaises(ValueError):
                generate_segmentation_overlay(
                    output_path=Path(tmp) / "out.png",
                    objects=[],
                    original_image_path=img_path,
                    alpha=1.5,
                )

    def test_overlay_generation_preserves_original_and_blends_mask(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            orig_path = tmp_path / "orig.png"
            out_path = tmp_path / OVERLAY_FILENAME
            Image.new("RGB", (64, 64), color=(50, 50, 50)).save(orig_path, format="PNG")
            original_bytes = orig_path.read_bytes()

            mask = np.zeros((64, 64), dtype=bool)
            mask[20:44, 20:44] = True
            _save_mask(tmp_path / "object_001_mask.png", mask)

            summary = generate_segmentation_overlay(
                output_path=out_path,
                objects=[{"object_id": "object_001", "label": "column"}],
                original_image_path=orig_path,
                masks_dir=tmp_path,
                alpha=0.5,
            )

            self.assertEqual(summary["rendered_count"], 1)
            self.assertEqual(summary["skipped_count"], 0)
            self.assertIn("object_001", summary["object_colors"])
            self.assertTrue(out_path.is_file())
            self.assertEqual(orig_path.read_bytes(), original_bytes)

            overlay_bgr = cv2.imread(str(out_path))
            self.assertEqual(overlay_bgr.shape, (64, 64, 3))
            # Inside mask differs from flat (50, 50, 50)
            self.assertFalse(np.array_equal(overlay_bgr[32, 32], np.array([50, 50, 50])))
            # Far outside mask (separate JPEG 8x8 block) remains (50, 50, 50)
            self.assertTrue(np.allclose(overlay_bgr[1, 1], np.array([50, 50, 50]), atol=3))

    def test_skips_missing_empty_malformed_and_mismatched_masks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            orig_path = tmp_path / "orig.png"
            out_path = tmp_path / "out.png"
            Image.new("RGB", (30, 30), color=(80, 80, 80)).save(orig_path, format="PNG")

            # Empty mask
            _save_mask(tmp_path / "object_002_mask.png", np.zeros((30, 30), dtype=bool))
            # Wrong shape mask
            _save_mask(tmp_path / "object_003_mask.png", np.ones((15, 15), dtype=bool))
            # Malformed mask bytes
            (tmp_path / "object_004_mask.png").write_bytes(b"not-a-png")
            # Valid mask
            valid_mask = np.zeros((30, 30), dtype=bool)
            valid_mask[5:15, 5:15] = True
            _save_mask(tmp_path / "object_005_mask.png", valid_mask)

            objects = [
                {"object_id": "object_001", "label": "missing"},
                {"object_id": "object_002", "label": "empty"},
                {"object_id": "object_003", "label": "mismatch"},
                {"object_id": "object_004", "label": "malformed"},
                {"object_id": "object_005", "label": "valid"},
            ]

            summary = generate_segmentation_overlay(
                output_path=out_path,
                objects=objects,
                original_image_path=orig_path,
                masks_dir=tmp_path,
            )

            self.assertEqual(summary["rendered_count"], 1)
            self.assertEqual(summary["skipped_count"], 4)
            self.assertEqual(list(summary["object_colors"].keys()), ["object_005"])
            self.assertTrue(out_path.is_file())

    def test_overlapping_masks_are_order_independent_and_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            orig_path = tmp_path / "orig.png"
            Image.new("RGB", (40, 40), color=(40, 40, 40)).save(orig_path, format="PNG")

            mask_a = np.zeros((40, 40), dtype=bool)
            mask_a[5:25, 5:25] = True
            _save_mask(tmp_path / "object_001_mask.png", mask_a)

            mask_b = np.zeros((40, 40), dtype=bool)
            mask_b[15:35, 15:35] = True
            _save_mask(tmp_path / "object_002_mask.png", mask_b)

            out_1 = tmp_path / "out1.png"
            out_2 = tmp_path / "out2.png"

            generate_segmentation_overlay(
                output_path=out_1,
                objects=[{"object_id": "object_001"}, {"object_id": "object_002"}],
                original_image_path=orig_path,
                masks_dir=tmp_path,
            )
            generate_segmentation_overlay(
                output_path=out_2,
                objects=[{"object_id": "object_002"}, {"object_id": "object_001"}],
                original_image_path=orig_path,
                masks_dir=tmp_path,
            )

            arr_1 = cv2.imread(str(out_1))
            arr_2 = cv2.imread(str(out_2))
            self.assertTrue(np.array_equal(arr_1, arr_2))

    def test_pipeline_creates_overlay_without_rerunning_models(self):
        mask = np.zeros((20, 30), dtype=bool)
        mask[2:12, 4:20] = True
        detections = [
            {
                "object_id": 1,
                "label": "excavator",
                "confidence": 0.9,
                "box": {"x1": 4, "y1": 2, "x2": 20, "y2": 12},
            }
        ]
        seg_results = [
            {
                "object_id": 1,
                "label": "excavator",
                "box": {"x1": 4, "y1": 2, "x2": 20, "y2": 12},
                "mask": mask,
                "score": 0.95,
                "area_pixels": int(np.count_nonzero(mask)),
            }
        ]

        pipeline = ConstructionVisionPipeline()
        pipeline.models_loaded = True
        pipeline.grounding_dino = MagicMock()
        pipeline.grounding_dino.detect.return_value = {"detections": detections}
        pipeline.sam2 = MagicMock()
        pipeline.sam2.segment_many.return_value = seg_results

        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "site.png"
            out_dir = Path(tmp) / "out"
            Image.new("RGB", (30, 20), color=(90, 90, 90)).save(img_path, format="PNG")
            orig_bytes = img_path.read_bytes()

            result = pipeline.process_image(image_path=img_path, output_dir=out_dir)

            self.assertEqual(pipeline.grounding_dino.detect.call_count, 1)
            self.assertEqual(pipeline.sam2.segment_many.call_count, 1)
            self.assertIs(result["has_segmented_overlay"], True)
            self.assertTrue((out_dir / OVERLAY_FILENAME).is_file())
            self.assertTrue((out_dir / "annotated_image.jpg").is_file())
            self.assertEqual(img_path.read_bytes(), orig_bytes)


class TestOverlayEndpoint(unittest.IsolatedAsyncioTestCase):
    async def test_overlay_endpoint_authorized_missing_and_unauthorized(self):
        project_id = uuid4()
        image_id = uuid4()
        user = SimpleNamespace(id=uuid4())
        project = SimpleNamespace(id=project_id)

        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            uploads_dir = fake_root / "storage" / "uploads"
            processed_dir = fake_root / "storage" / "processed" / "img_stem"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)

            img_path = uploads_dir / "img_stem.jpg"
            img_path.write_bytes(b"orig")
            annotated_path = processed_dir / "annotated_image.jpg"
            annotated_path.write_bytes(b"ann")
            overlay_path = processed_dir / OVERLAY_FILENAME
            overlay_path.write_bytes(b"ovl")
            (processed_dir / "results.json").write_text(
                json.dumps(
                    {
                        "image_width": 100,
                        "image_height": 100,
                        "prompt_profile": "general",
                        "prompt": "worker .",
                        "detection_count": 1,
                        "segmentation_count": 1,
                        "objects": [],
                        "annotated_image": str(annotated_path),
                    }
                ),
                encoding="utf-8",
            )

            image_row = SimpleNamespace(
                id=image_id,
                project_id=project_id,
                original_filename="site.jpg",
                mime_type="image/jpeg",
                storage_path=str(img_path),
            )
            res_mock = MagicMock()
            res_mock.scalar_one_or_none.return_value = image_row
            db = MagicMock()
            db.execute = AsyncMock(return_value=res_mock)

            fake_projects_py = fake_root / "backend" / "api" / "routes" / "projects.py"
            fake_projects_py.parent.mkdir(parents=True)

            with (
                patch.object(projects_routes, "__file__", str(fake_projects_py)),
                patch.object(projects_routes, "get_project_by_id", AsyncMock(return_value=project)),
            ):
                analysis = await projects_routes.get_project_image_analysis_endpoint(
                    project_id, image_id, db, user
                )
                self.assertIs(analysis["analysis"]["has_segmented_overlay"], True)
                self.assertNotIn("annotated_image", analysis["analysis"])

                resp = await projects_routes.get_project_image_overlay_endpoint(
                    project_id, image_id, db, user
                )
                self.assertIsInstance(resp, FileResponse)
                self.assertEqual(Path(resp.path).resolve(), overlay_path.resolve())

                # Remove overlay -> has_segmented_overlay=False and 404
                overlay_path.unlink()
                analysis_missing = await projects_routes.get_project_image_analysis_endpoint(
                    project_id, image_id, db, user
                )
                self.assertIs(analysis_missing["analysis"]["has_segmented_overlay"], False)
                with self.assertRaises(HTTPException) as exc_ctx:
                    await projects_routes.get_project_image_overlay_endpoint(
                        project_id, image_id, db, user
                    )
                self.assertEqual(exc_ctx.exception.status_code, 404)

            # Unauthorized project access -> 404
            with patch.object(projects_routes, "get_project_by_id", AsyncMock(return_value=None)):
                with self.assertRaises(HTTPException) as exc_ctx:
                    await projects_routes.get_project_image_overlay_endpoint(
                        project_id, image_id, AsyncMock(), user
                    )
                self.assertEqual(exc_ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
