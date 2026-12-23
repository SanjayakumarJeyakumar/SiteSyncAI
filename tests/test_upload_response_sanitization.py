import json
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import UploadFile
from PIL import Image
from starlette.datastructures import Headers

# Ensure importing backend modules works without requiring a live database.
os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

import backend.main as main_module
from backend.api.routes.projects import sanitize_analysis_payload


def _make_png_upload(filename: str = "site.png") -> UploadFile:
    buffer = BytesIO()
    Image.new("RGB", (16, 16), color="blue").save(buffer, format="PNG")
    return UploadFile(
        filename=filename,
        file=BytesIO(buffer.getvalue()),
        headers=Headers({"content-type": "image/png"}),
    )


def _assert_no_server_paths(payload: dict, forbidden_dirs: list[Path]) -> None:
    serialized = json.dumps(payload, allow_nan=False)
    for directory in forbidden_dirs:
        resolved = str(directory.resolve())
        assert resolved not in serialized, f"Leaked directory path {resolved!r} in response"
        assert resolved.replace("\\", "\\\\") not in serialized, (
            f"Leaked escaped directory path {resolved!r} in response"
        )
    assert "storage/processed" not in serialized
    assert "storage\\\\processed" not in serialized
    assert "storage/uploads" not in serialized
    assert "storage\\\\uploads" not in serialized


class TestUploadResponseSanitization(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def run_without_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        self.to_thread_patch = patch.object(
            main_module.asyncio,
            "to_thread",
            side_effect=run_without_thread,
        )
        self.to_thread_patch.start()
        self.addCleanup(self.to_thread_patch.stop)

        self.role_patch = patch.object(
            main_module,
            "require_project_role",
            AsyncMock(return_value="owner"),
        )
        self.role_patch.start()
        self.addCleanup(self.role_patch.stop)

    async def _run_upload(self, *, write_annotated: bool) -> tuple[dict, list[Path]]:
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        added: list[object] = []

        db = MagicMock()
        db.add = lambda obj: added.append(obj)

        async def fake_flush():
            for obj in added:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid4()

        async def fake_commit():
            for obj in added:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid4()

        db.flush = AsyncMock(side_effect=fake_flush)
        db.commit = AsyncMock(side_effect=fake_commit)
        db.rollback = AsyncMock()

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)

            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "PROCESSED_DIR", processed_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
            ):
                response = await main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=_make_png_upload(),
                    db=db,
                    current_user=user,
                )
                db.commit.assert_awaited_once()

            return response.model_dump(mode="json"), [Path(tmp), uploads_dir, processed_dir]

    async def test_upload_response_strips_paths_and_returns_async_queued_contract(self):
        response, forbidden_dirs = await self._run_upload(write_annotated=True)

        _assert_no_server_paths(response, forbidden_dirs)
        self.assertNotIn("files", response)
        self.assertNotIn("annotated_image", response)
        self.assertNotIn("results_json", response)
        self.assertNotIn("storage_path", response)

        self.assertEqual(response["status"], "accepted")
        self.assertEqual(response["job_status"], "queued")
        self.assertEqual(response["image_dimensions"], {"width": 16, "height": 16})
        self.assertIn("job_id", response)
        self.assertIn("image_id", response)
        self.assertIn("saved_filename", response)

    async def test_upload_response_does_not_leak_storage_paths_for_webp_or_png(self):
        response, forbidden_dirs = await self._run_upload(write_annotated=False)

        _assert_no_server_paths(response, forbidden_dirs)
        self.assertNotIn("files", response)
        self.assertEqual(response["job_status"], "queued")

    def test_sanitize_analysis_payload_removes_internal_paths(self):
        raw = {
            "image_width": 640,
            "image_height": 480,
            "prompt": "worker .",
            "detection_count": 1,
            "segmentation_count": 1,
            "annotated_image": r"C:\server\storage\processed\abc\annotated_image.jpg",
            "objects": [
                {
                    "object_id": "object_000",
                    "label": "worker",
                    "detection_confidence": 0.88,
                    "bounding_box": {"x1": 0, "y1": 0, "x2": 10, "y2": 20},
                    "segmentation_score": 0.92,
                    "mask_area_pixels": 150,
                    "mask_path": r"C:\server\storage\processed\abc\object_000_mask.png",
                }
            ],
        }
        sanitized = sanitize_analysis_payload(raw, has_annotated_image=True)
        self.assertNotIn("annotated_image", sanitized)
        self.assertNotIn("mask_path", sanitized["objects"][0])
        self.assertIs(sanitized["has_annotated_image"], True)
        self.assertEqual(sanitized["objects"][0]["label"], "worker")

    async def test_upload_response_preserves_zone_and_notes(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        zone = SimpleNamespace(id=uuid4(), name="North Foundation")
        added: list[object] = []

        zone_result = MagicMock()
        zone_result.scalar_one_or_none.return_value = zone

        db = MagicMock()
        db.add = lambda obj: added.append(obj)
        db.execute = AsyncMock(return_value=zone_result)

        async def fake_flush():
            for obj in added:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid4()

        db.flush = AsyncMock(side_effect=fake_flush)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)

            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "PROCESSED_DIR", processed_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
            ):
                response = await main_module.upload_construction_image(
                    project_id=str(project.id),
                    zone_id=str(zone.id),
                    notes="  Concrete pour check  ",
                    file=_make_png_upload(),
                    db=db,
                    current_user=user,
                )

            payload = response.model_dump(mode="json")
            _assert_no_server_paths(payload, [Path(tmp), uploads_dir, processed_dir])
            self.assertEqual(payload["zone_id"], str(zone.id))
            self.assertEqual(payload["zone_name"], "North Foundation")
            self.assertEqual(payload["notes"], "Concrete pour check")
            db.commit.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
