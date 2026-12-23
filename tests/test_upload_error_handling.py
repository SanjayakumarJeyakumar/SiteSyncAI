import asyncio
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from PIL import Image
from sqlalchemy.exc import IntegrityError, OperationalError
from starlette.datastructures import Headers

# Ensure importing backend modules works without requiring a live database.
os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

import backend.main as main_module


def _make_png_upload(filename: str = "site.png") -> UploadFile:
    buffer = BytesIO()
    Image.new("RGB", (16, 16), color="green").save(buffer, format="PNG")
    return UploadFile(
        filename=filename,
        file=BytesIO(buffer.getvalue()),
        headers=Headers({"content-type": "image/png"}),
    )


class TestUploadErrorHandling(unittest.IsolatedAsyncioTestCase):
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

    async def test_enqueue_failure_hides_paths_and_internals_logs_and_cleans_up(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        db = MagicMock()
        db.add = MagicMock()
        db.flush = AsyncMock(
            side_effect=RuntimeError(
                r"DB driver error at C:\internal\db\engine.py Traceback (most recent call last)"
            )
        )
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
                self.assertLogs(main_module.logger.name, level="ERROR") as log_ctx,
            ):
                with self.assertRaises(HTTPException) as exc_ctx:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_png_upload(),
                        db=db,
                        current_user=user,
                    )

            exc = exc_ctx.exception
            self.assertEqual(exc.status_code, 500)
            self.assertEqual(exc.detail, "Image upload failed. Please try again.")
            self.assertNotIn("Traceback", exc.detail)
            self.assertNotIn("C:\\", exc.detail)
            self.assertNotIn(str(uploads_dir), exc.detail)

            db.rollback.assert_awaited_once()
            self.assertEqual(list(uploads_dir.iterdir()), [])
            self.assertEqual(list(processed_dir.iterdir()), [])

            combined_logs = "\n".join(log_ctx.output)
            self.assertIn("Image upload enqueue failed", combined_logs)
            self.assertIn(str(project.id), combined_logs)

    async def test_commit_integrity_failure_rolls_back_cleans_upload_and_hides_sql_details(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        added: list[object] = []

        db = MagicMock()
        db.add = lambda obj: added.append(obj)

        async def fake_flush():
            for obj in added:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid4()

        db.flush = AsyncMock(side_effect=fake_flush)
        db.commit = AsyncMock(
            side_effect=IntegrityError(
                statement="INSERT INTO project_files ...",
                params={},
                orig=RuntimeError(
                    "psycopg.errors.UniqueViolation: DETAIL: Key (image_id)=(123) already exists at /var/lib/postgresql"
                ),
            )
        )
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
                self.assertLogs(main_module.logger.name, level="ERROR") as log_ctx,
            ):
                with self.assertRaises(HTTPException) as exc_ctx:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_png_upload(),
                        db=db,
                        current_user=user,
                    )

            exc = exc_ctx.exception
            self.assertEqual(exc.status_code, 500)
            self.assertEqual(exc.detail, "Image upload failed. Please try again.")
            self.assertNotIn("psycopg", exc.detail)
            self.assertNotIn("UniqueViolation", exc.detail)
            self.assertNotIn("/var/lib/postgresql", exc.detail)

            db.rollback.assert_awaited_once()
            self.assertEqual(list(uploads_dir.iterdir()), [])
            self.assertEqual(list(processed_dir.iterdir()), [])
            self.assertIn("UniqueViolation", "\n".join(log_ctx.output))

    async def test_intentional_http_exception_is_preserved(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        db = MagicMock()
        db.add = MagicMock()
        db.flush = AsyncMock(side_effect=HTTPException(status_code=503, detail="Temporary pause."))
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
                with self.assertRaises(HTTPException) as exc_ctx:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_png_upload(),
                        db=db,
                        current_user=user,
                    )

            self.assertEqual(exc_ctx.exception.status_code, 503)
            self.assertEqual(exc_ctx.exception.detail, "Temporary pause.")
            db.rollback.assert_awaited_once()
            self.assertEqual(list(uploads_dir.iterdir()), [])

    async def test_response_serialization_failure_rolls_back_before_commit_and_cleans_up(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        added: list[object] = []

        db = MagicMock()
        db.add = lambda obj: added.append(obj)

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
                patch.object(main_module.json, "dumps", side_effect=ValueError("NaN detected")),
                self.assertLogs(main_module.logger.name, level="ERROR"),
            ):
                with self.assertRaises(HTTPException) as exc_ctx:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_png_upload(),
                        db=db,
                        current_user=user,
                    )

            self.assertEqual(exc_ctx.exception.status_code, 500)
            db.commit.assert_not_awaited()
            db.rollback.assert_awaited_once()
            self.assertEqual(list(uploads_dir.iterdir()), [])

    async def test_cleanup_failure_is_logged_without_masking_upload_error(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        db = MagicMock()
        db.add = MagicMock()
        db.flush = AsyncMock(side_effect=RuntimeError("db flush crashed"))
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
                patch.object(main_module.Path, "unlink", side_effect=PermissionError("read-only")),
                self.assertLogs(main_module.logger.name, level="ERROR") as log_ctx,
            ):
                with self.assertRaises(HTTPException) as exc_ctx:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_png_upload(),
                        db=db,
                        current_user=user,
                    )

            self.assertEqual(exc_ctx.exception.status_code, 500)
            self.assertEqual(exc_ctx.exception.detail, "Image upload failed. Please try again.")
            self.assertEqual(len(list(uploads_dir.iterdir())), 1)
            self.assertIn("Could not remove failed upload source file", "\n".join(log_ctx.output))

    async def test_generated_name_collision_preserves_preexisting_upload_artifacts(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        db = MagicMock()
        db.rollback = AsyncMock()
        storage_uuid = uuid4()

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)
            old_source = uploads_dir / f"{storage_uuid}.png"
            old_source.write_bytes(b"previous successful source")

            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "PROCESSED_DIR", processed_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
                patch.object(main_module, "uuid4", return_value=storage_uuid),
                self.assertLogs(main_module.logger.name, level="ERROR"),
            ):
                with self.assertRaises(HTTPException) as exc_ctx:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_png_upload(),
                        db=db,
                        current_user=user,
                    )

            self.assertEqual(exc_ctx.exception.status_code, 500)
            self.assertEqual(old_source.read_bytes(), b"previous successful source")
            db.rollback.assert_awaited_once()

    async def test_cleanup_still_runs_when_rollback_fails(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        db = MagicMock()
        db.add = MagicMock()
        db.flush = AsyncMock(side_effect=RuntimeError("db crashed"))
        db.rollback = AsyncMock(side_effect=RuntimeError("rollback connection lost"))

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)

            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "PROCESSED_DIR", processed_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
                self.assertLogs(main_module.logger.name, level="ERROR") as log_ctx,
            ):
                with self.assertRaises(HTTPException) as exc_ctx:
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_png_upload(),
                        db=db,
                        current_user=user,
                    )

            self.assertEqual(exc_ctx.exception.status_code, 500)
            self.assertEqual(list(uploads_dir.iterdir()), [])
            combined_logs = "\n".join(log_ctx.output)
            self.assertIn("db crashed", combined_logs)
            self.assertIn("Database rollback failed", combined_logs)

    async def test_cancellation_before_commit_cleans_up_and_reraises(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        db = MagicMock()
        db.add = MagicMock()
        db.flush = AsyncMock(side_effect=asyncio.CancelledError("client disconnected"))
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
                with self.assertRaises(asyncio.CancelledError):
                    await main_module.upload_construction_image(
                        project_id=str(project.id),
                        file=_make_png_upload(),
                        db=db,
                        current_user=user,
                    )

            db.commit.assert_not_awaited()
            db.rollback.assert_awaited_once()
            self.assertEqual(list(uploads_dir.iterdir()), [])

    async def test_ambiguous_commit_preserves_artifacts_when_outcome_unknown_or_committed(self):
        for verify_result, expected_remaining, expected_level in (
            (None, 1, "ERROR"),
            (True, 1, "WARNING"),
            (False, 0, "ERROR"),
        ):
            with self.subTest(verify_result=verify_result):
                project = SimpleNamespace(id=uuid4())
                user = SimpleNamespace(id=uuid4())
                added: list[object] = []

                db = MagicMock()
                db.add = lambda obj: added.append(obj)

                async def fake_flush():
                    for obj in added:
                        if getattr(obj, "id", None) is None:
                            obj.id = uuid4()

                db.flush = AsyncMock(side_effect=fake_flush)
                db.commit = AsyncMock(
                    side_effect=OperationalError(
                        statement="COMMIT",
                        params={},
                        orig=ConnectionResetError("connection lost during commit"),
                    )
                )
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
                        patch.object(
                            main_module,
                            "verify_upload_committed",
                            AsyncMock(return_value=verify_result),
                        ) as verify_mock,
                        self.assertLogs(main_module.logger.name, level=expected_level),
                    ):
                        with self.assertRaises(HTTPException) as exc_ctx:
                            await main_module.upload_construction_image(
                                project_id=str(project.id),
                                file=_make_png_upload(),
                                db=db,
                                current_user=user,
                            )

                    self.assertEqual(exc_ctx.exception.status_code, 500)
                    verify_mock.assert_awaited_once()
                    db.rollback.assert_awaited_once()
                    self.assertEqual(len(list(uploads_dir.iterdir())), expected_remaining)

    async def test_exception_after_successful_commit_skips_rollback_and_cleanup(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        added: list[object] = []

        db = MagicMock()
        db.add = lambda obj: added.append(obj)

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

            import sys

            injected = {"done": False}
            prev_trace = sys.gettrace()

            def tracer(frame, event, _arg):
                if (
                    event == "line"
                    and frame.f_code.co_name == "upload_construction_image"
                    and frame.f_locals.get("committed") is True
                    and not injected["done"]
                ):
                    injected["done"] = True
                    raise RuntimeError("post-commit unexpected failure")
                return tracer

            with (
                patch.object(main_module, "UPLOAD_DIR", uploads_dir),
                patch.object(main_module, "PROCESSED_DIR", processed_dir),
                patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
                patch.object(main_module, "cleanup_upload_artifacts") as cleanup_mock,
                self.assertLogs(main_module.logger.name, level="ERROR"),
            ):
                sys.settrace(tracer)
                try:
                    with self.assertRaises(HTTPException) as exc_ctx:
                        await main_module.upload_construction_image(
                            project_id=str(project.id),
                            file=_make_png_upload(),
                            db=db,
                            current_user=user,
                        )
                finally:
                    sys.settrace(prev_trace)

            self.assertTrue(injected["done"])
            self.assertEqual(exc_ctx.exception.status_code, 500)
            db.commit.assert_awaited_once()
            db.rollback.assert_not_awaited()
            cleanup_mock.assert_not_called()
            self.assertEqual(len(list(uploads_dir.iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
