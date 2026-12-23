import asyncio
import os
import tempfile
import threading
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from PIL import Image
from starlette.datastructures import Headers

# Ensure importing backend modules works without requiring a live database.
os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

import backend.main as main_module


def _encode_image(fmt: str = "PNG", size: tuple[int, int] = (32, 24), exif=None) -> bytes:
    buf = BytesIO()
    img = Image.new("RGB", size, color=(80, 120, 160))
    kwargs = {"exif": exif} if exif is not None else {}
    img.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def _make_upload(raw_bytes: bytes, filename: str = "site.png", content_type: str = "image/png") -> UploadFile:
    return UploadFile(
        filename=filename,
        file=BytesIO(raw_bytes),
        headers=Headers({"content-type": content_type}),
    )


class TestImageValidationAndLimits(unittest.TestCase):
    def test_normal_image_accepted(self):
        raw = _encode_image("JPEG", (64, 48))
        fmt, w, h, lat, lng = main_module.validate_and_decode_image(raw, "image/jpeg")
        self.assertEqual(fmt, "JPEG")
        self.assertEqual((w, h), (64, 48))
        self.assertIsNone(lat)
        self.assertIsNone(lng)

    def test_width_exceeding_max_rejected(self):
        raw = _encode_image("PNG", (120, 20))
        with patch.object(main_module, "MAX_IMAGE_WIDTH", 100):
            with self.assertRaises(HTTPException) as ctx:
                main_module.validate_and_decode_image(raw, "image/png")
        self.assertEqual(ctx.exception.status_code, 413)

    def test_height_exceeding_max_rejected(self):
        raw = _encode_image("PNG", (20, 120))
        with patch.object(main_module, "MAX_IMAGE_HEIGHT", 100):
            with self.assertRaises(HTTPException) as ctx:
                main_module.validate_and_decode_image(raw, "image/png")
        self.assertEqual(ctx.exception.status_code, 413)

    def test_total_pixels_exceeding_max_rejected(self):
        raw = _encode_image("PNG", (40, 40))  # 1600 px
        with patch.object(main_module, "MAX_IMAGE_PIXELS", 1000):
            with self.assertRaises(HTTPException) as ctx:
                main_module.validate_and_decode_image(raw, "image/png")
        self.assertEqual(ctx.exception.status_code, 413)

    def test_invalid_image_bytes_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            main_module.validate_and_decode_image(b"not an image at all", "image/png")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_unsupported_format_rejected(self):
        raw = _encode_image("GIF", (16, 16))
        with self.assertRaises(HTTPException) as ctx:
            main_module.validate_and_decode_image(raw, "image/png")
        self.assertEqual(ctx.exception.status_code, 415)

    def test_mime_type_mismatch_rejected(self):
        raw = _encode_image("PNG", (16, 16))
        with self.assertRaises(HTTPException) as ctx:
            main_module.validate_and_decode_image(raw, "image/jpeg")
        self.assertEqual(ctx.exception.status_code, 415)
        self.assertIn("does not match", ctx.exception.detail)

    def test_corrupted_truncated_image_rejected(self):
        raw = _encode_image("JPEG", (64, 64))
        truncated = raw[: len(raw) // 2]
        with self.assertRaises(HTTPException) as ctx:
            main_module.validate_and_decode_image(truncated, "image/jpeg")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_decompression_bomb_warning_and_error_rejected(self):
        raw = _encode_image("PNG", (16, 16))
        with patch.object(main_module.Image, "open", side_effect=Image.DecompressionBombWarning("bomb warning")):
            with self.assertRaises(HTTPException) as ctx:
                main_module.validate_and_decode_image(raw, "image/png")
            self.assertEqual(ctx.exception.status_code, 413)

        with patch.object(main_module.Image, "open", side_effect=Image.DecompressionBombError("bomb error")):
            with self.assertRaises(HTTPException) as ctx:
                main_module.validate_and_decode_image(raw, "image/png")
            self.assertEqual(ctx.exception.status_code, 413)

    def test_exif_orientation_swaps_validated_dimensions(self):
        img = Image.new("RGB", (60, 20), color="red")
        exif = img.getexif()
        exif[274] = 6  # Rotate 90 CW -> oriented (20, 60)
        buf = BytesIO()
        img.save(buf, format="JPEG", exif=exif)
        fmt, w, h, _, _ = main_module.validate_and_decode_image(buf.getvalue(), "image/jpeg")
        self.assertEqual(fmt, "JPEG")
        self.assertEqual((w, h), (20, 60))

    def test_mpo_normalized_to_jpeg(self):
        raw = _encode_image("JPEG", (20, 20))
        img1 = Image.open(BytesIO(raw))
        img1.format = "MPO"
        img2 = Image.open(BytesIO(raw))
        img2.format = "MPO"

        class FakeCtx:
            def __init__(self, obj):
                self._obj = obj

            def __enter__(self):
                return self._obj

            def __exit__(self, *args):
                return False

        with patch.object(main_module.Image, "open", side_effect=[FakeCtx(img1), FakeCtx(img2)]):
            fmt, w, h, _, _ = main_module.validate_and_decode_image(raw, "image/jpeg")
        self.assertEqual(fmt, "JPEG")
        self.assertEqual((w, h), (20, 20))

    def test_compressed_upload_exceeding_byte_limit_rejected(self):
        raw = _encode_image("PNG", (32, 32))
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        db = MagicMock()

        async def _run():
            with (
                patch.object(main_module, "MAX_UPLOAD_BYTES", len(raw) - 1),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
                patch.object(main_module, "require_project_role", AsyncMock(return_value="owner")),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_upload(raw, content_type="image/png"),
                        db=db,
                        current_user=user,
                    )
                self.assertEqual(ctx.exception.status_code, 413)

        asyncio.run(_run())


class TestUploadAdmissionAndConcurrency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.role_patch = patch.object(
            main_module,
            "require_project_role",
            AsyncMock(return_value="owner"),
        )
        self.role_patch.start()
        self.addCleanup(self.role_patch.stop)

    async def test_over_capacity_request_returns_429_and_releases_on_success_and_failure(self):
        admission = main_module.UploadAdmissionController(max_concurrent=1)
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())

        self.assertTrue(admission.try_acquire())
        self.assertFalse(admission.try_acquire())

        db = MagicMock()
        raw = _encode_image("PNG", (16, 16))
        with (
            patch.object(main_module, "upload_admission", admission),
            patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=_make_upload(raw),
                    db=db,
                    current_user=user,
                )
            self.assertEqual(ctx.exception.status_code, 429)

        admission.release()
        self.assertEqual(admission.in_flight, 0)

        # Verify release on DB failure during enqueue
        added: list[object] = []
        db2 = MagicMock()
        db2.add = lambda obj: added.append(obj)
        db2.flush = AsyncMock(side_effect=RuntimeError("boom"))
        db2.commit = AsyncMock()
        db2.rollback = AsyncMock()

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "uploads"
            processed_dir = Path(tmp) / "processed"
            uploads_dir.mkdir()
            processed_dir.mkdir()
            with (
                patch.object(main_module, "upload_admission", admission),
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "PROCESSED_DIR", processed_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
                self.assertLogs(main_module.logger.name, level="ERROR"),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_upload(raw),
                        db=db2,
                        current_user=user,
                    )
                self.assertEqual(ctx.exception.status_code, 500)
                self.assertEqual(admission.in_flight, 0)

    async def test_cancellation_does_not_release_admission_while_decode_thread_runs(self):
        admission = main_module.UploadAdmissionController(max_concurrent=1)
        started = threading.Event()
        allow_finish = threading.Event()
        done_event = threading.Event()
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        raw = _encode_image("PNG", (16, 16))

        def blocking_validate(image_bytes, content_type):
            started.set()
            allow_finish.wait(timeout=5)
            done_event.set()
            return ("PNG", 16, 16, None, None)

        db = MagicMock()
        db.rollback = AsyncMock()

        with (
            patch.object(main_module, "upload_admission", admission),
            patch.object(main_module, "validate_and_decode_image", side_effect=blocking_validate),
            patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
        ):
            task = asyncio.create_task(
                main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=_make_upload(raw),
                    db=db,
                    current_user=user,
                )
            )
            self.assertTrue(await asyncio.to_thread(started.wait, 5))

            task.cancel()
            await asyncio.sleep(0)

            # Capacity MUST still be held while the decode thread is active.
            self.assertEqual(admission.in_flight, 1)
            self.assertFalse(admission.try_acquire())

            allow_finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await task

            self.assertTrue(done_event.is_set())
            self.assertEqual(admission.in_flight, 0)


if __name__ == "__main__":
    unittest.main()
