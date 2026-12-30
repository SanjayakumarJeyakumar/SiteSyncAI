"""Phase 8C.4 tests for periodic stale document job recovery in DocumentWorker.

Includes both unit tests and a real PostgreSQL integration test against
``sitesyncai_concurrency_test`` proving that a lease expiring AFTER worker startup
is recovered automatically inside ``run_forever()`` without restarting the worker.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("DB_NAME", "sitesyncai_concurrency_test")

from backend.models.document import (
    Document,
    DocumentCategory,
    DocumentProcessingJob,
    DocumentProcessingJobStatus,
    DocumentVersion,
    DocumentVersionStatus,
)
from backend.models.project import Project
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.user import User
from backend.workers.document_worker import DocumentWorker, DocumentWorkerConfig

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _build_test_db_url():
    from backend.database.connection import DATABASE_URL

    return DATABASE_URL.set(database="sitesyncai_concurrency_test")


class TestPeriodicRecoveryUnit(unittest.IsolatedAsyncioTestCase):
    def test_config_rejects_non_positive_recovery_interval(self) -> None:
        with self.assertRaises(ValueError):
            DocumentWorkerConfig(worker_id="w-bad", recovery_interval_seconds=0)
        with self.assertRaises(ValueError):
            DocumentWorkerConfig(worker_id="w-bad", recovery_interval_seconds=-5)

    async def test_recovery_error_does_not_kill_worker_loop(self) -> None:
        cfg = DocumentWorkerConfig(
            worker_id="w-err-test",
            poll_interval_seconds=0.05,
            recovery_interval_seconds=0.05,
            lease_seconds=30,
            heartbeat_interval_seconds=10,
        )
        worker = DocumentWorker(config=cfg)
        calls = 0

        async def flaky_recovery():
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"requeued": 0, "failed": 0}
            if calls == 2:
                raise RuntimeError("transient DB outage")
            worker.request_shutdown()
            return {"requeued": 0, "failed": 0}

        with (
            patch.object(worker, "startup", new=AsyncMock(side_effect=flaky_recovery)),
            patch.object(worker, "run_recovery", new=AsyncMock(side_effect=flaky_recovery)),
            patch.object(worker, "run_once", new=AsyncMock(return_value=None)),
        ):
            with self.assertLogs("backend.workers.document_worker", level="ERROR") as cm:
                await asyncio.wait_for(worker.run_forever(), timeout=2.0)

        self.assertGreaterEqual(calls, 3)
        self.assertTrue(any("Periodic stale document job recovery failed" in msg for msg in cm.output))

    async def test_maybe_run_recovery_respects_interval(self) -> None:
        cfg = DocumentWorkerConfig(
            worker_id="w-interval",
            recovery_interval_seconds=60.0,
            lease_seconds=30,
            heartbeat_interval_seconds=10,
        )
        worker = DocumentWorker(config=cfg)
        with patch.object(worker, "run_recovery", new=AsyncMock(return_value={"requeued": 0, "failed": 0})) as mock_rec:
            await worker.maybe_run_recovery()
            # Simulate run_recovery updating _last_recovery_monotonic (real method does this in finally).
            import time
            worker._last_recovery_monotonic = time.monotonic()
            await worker.maybe_run_recovery()
            await worker.maybe_run_recovery()
            self.assertEqual(mock_rec.await_count, 1)


class TestPeriodicRecoveryIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(_build_test_db_url(), pool_pre_ping=True)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

        async with self.engine.connect() as conn:
            db_name = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            self.assertEqual(db_name, "sitesyncai_concurrency_test")

        self._user_ids = []
        self._project_ids = []
        self._file_ids = []
        self._doc_ids = []
        self._ver_ids = []
        self._job_ids = []

        async with self.session_factory() as s:
            u = User(google_id=f"p8c4-{uuid4()}", email=f"p8c4-{uuid4()}@example.com", full_name="P8C4 User")
            s.add(u)
            await s.flush()
            self._user_ids.append(u.id)

            proj = Project(project_name="Phase 8C.4 Test Project", owner_id=u.id)
            s.add(proj)
            await s.flush()
            self._project_ids.append(proj.id)
            self.project_id = proj.id

            async def _make_job(label: str, *, attempts: int, max_attempts: int, lease_offset_s: int):
                pf = ProjectFile(
                    project_id=proj.id,
                    uploaded_by=u.id,
                    original_filename=f"{label}.pdf",
                    stored_filename=f"{label}-{uuid4()}.pdf",
                    file_type=ProjectFileType.DOCUMENT,
                    file_format="pdf",
                    mime_type="application/pdf",
                    storage_path=f"/nonexistent/{label}-{uuid4()}.pdf",
                    file_size=100,
                )
                s.add(pf)
                await s.flush()
                self._file_ids.append(pf.id)

                doc = Document(
                    project_id=proj.id,
                    title=f"P8C4 {label}",
                    category=DocumentCategory.OTHER,
                    created_by=u.id,
                )
                s.add(doc)
                await s.flush()
                self._doc_ids.append(doc.id)

                ver = DocumentVersion(
                    project_id=proj.id,
                    document_id=doc.id,
                    project_file_id=pf.id,
                    version_number=1,
                    sha256="a" * 64,
                    is_active=True,
                    unit_count=0,
                    processing_status=DocumentVersionStatus.PENDING,
                    published_generation=0,
                )
                s.add(ver)
                await s.flush()
                self._ver_ids.append(ver.id)

                now_db = (await s.execute(text("SELECT now()"))).scalar_one()
                job = DocumentProcessingJob(
                    project_id=proj.id,
                    document_version_id=ver.id,
                    generation=1,
                    status=DocumentProcessingJobStatus.PROCESSING,
                    attempts=attempts,
                    max_attempts=max_attempts,
                    worker_id="dead-worker",
                    heartbeat_at=now_db - timedelta(seconds=10),
                    lease_expires_at=now_db + timedelta(seconds=lease_offset_s),
                    started_at=now_db - timedelta(seconds=10),
                )
                s.add(job)
                await s.flush()
                self._job_ids.append(job.id)
                return job.id, ver.id

            self.startup_expired_id, _ = await _make_job("startup_expired", attempts=1, max_attempts=3, lease_offset_s=-30)
            self.expire_later_id, _ = await _make_job("expire_later", attempts=1, max_attempts=3, lease_offset_s=2)
            self.valid_lease_id, _ = await _make_job("valid_lease", attempts=1, max_attempts=3, lease_offset_s=300)
            self.exhausted_id, self.exhausted_ver_id = await _make_job("exhausted", attempts=3, max_attempts=3, lease_offset_s=-30)
            await s.commit()

    async def asyncTearDown(self) -> None:
        async with self.session_factory() as s:
            if self._job_ids:
                await s.execute(
                    text("UPDATE document_versions SET latest_job_id = NULL WHERE id = ANY(:vids)"),
                    {"vids": self._ver_ids},
                )
                await s.execute(
                    text("DELETE FROM document_processing_jobs WHERE id = ANY(:jids)"),
                    {"jids": self._job_ids},
                )
            if self._ver_ids:
                await s.execute(
                    text("DELETE FROM document_versions WHERE id = ANY(:vids)"),
                    {"vids": self._ver_ids},
                )
            if self._doc_ids:
                await s.execute(
                    text("DELETE FROM documents WHERE id = ANY(:dids)"),
                    {"dids": self._doc_ids},
                )
            if self._file_ids:
                await s.execute(
                    text("DELETE FROM project_files WHERE id = ANY(:fids)"),
                    {"fids": self._file_ids},
                )
            if self._project_ids:
                await s.execute(
                    text("DELETE FROM projects WHERE id = ANY(:pids)"),
                    {"pids": self._project_ids},
                )
            if self._user_ids:
                await s.execute(
                    text("DELETE FROM users WHERE id = ANY(:uids)"),
                    {"uids": self._user_ids},
                )
            await s.commit()
        await self.engine.dispose()

    async def test_startup_and_periodic_recovery_without_restart(self) -> None:
        cfg = DocumentWorkerConfig(
            worker_id="p8c4-periodic-worker",
            project_id=self.project_id,
            poll_interval_seconds=0.1,
            recovery_interval_seconds=0.2,
            lease_seconds=30,
            heartbeat_interval_seconds=10,
        )
        worker = DocumentWorker(session_factory=self.session_factory, config=cfg)

        # Keep run_once() idle so we observe recovery state transitions cleanly without executing fake PDFs.
        with patch.object(worker, "run_once", new=AsyncMock(return_value=None)):
            task = asyncio.create_task(worker.run_forever())
            try:
                # Phase 1: startup recovery should immediately recover startup_expired and exhausted,
                # while leaving expire_later and valid_lease untouched.
                await asyncio.sleep(0.4)
                async with self.session_factory() as s:
                    j_start = await s.get(DocumentProcessingJob, self.startup_expired_id)
                    j_later = await s.get(DocumentProcessingJob, self.expire_later_id)
                    j_valid = await s.get(DocumentProcessingJob, self.valid_lease_id)
                    j_exh = await s.get(DocumentProcessingJob, self.exhausted_id)
                    v_exh = await s.get(DocumentVersion, self.exhausted_ver_id)

                    self.assertEqual(j_start.status, DocumentProcessingJobStatus.QUEUED)
                    self.assertEqual(j_start.attempts, 1)  # attempts preserved, not reset
                    self.assertEqual(j_start.error_code, "LEASE_EXPIRED")

                    self.assertEqual(j_exh.status, DocumentProcessingJobStatus.FAILED)
                    self.assertEqual(j_exh.error_code, "LEASE_EXPIRED_MAX_ATTEMPTS")
                    self.assertEqual(v_exh.processing_status, DocumentVersionStatus.FAILED)

                    self.assertEqual(j_later.status, DocumentProcessingJobStatus.PROCESSING)
                    self.assertEqual(j_valid.status, DocumentProcessingJobStatus.PROCESSING)

                # Phase 2: wait for expire_later lease to expire AFTER startup (NO worker restart!).
                await asyncio.sleep(2.4)
                async with self.session_factory() as s:
                    j_later = await s.get(DocumentProcessingJob, self.expire_later_id)
                    j_valid = await s.get(DocumentProcessingJob, self.valid_lease_id)

                    self.assertEqual(j_later.status, DocumentProcessingJobStatus.QUEUED)
                    self.assertEqual(j_later.attempts, 1)
                    self.assertEqual(j_later.error_code, "LEASE_EXPIRED")
                    self.assertIsNone(j_later.worker_id)

                    # Active valid lease must remain untouched.
                    self.assertEqual(j_valid.status, DocumentProcessingJobStatus.PROCESSING)
                    self.assertEqual(j_valid.worker_id, "dead-worker")

                # Phase 3: repeated recovery is idempotent (no duplicate/corrupted changes).
                res = await worker.run_recovery()
                self.assertEqual(res, {"requeued": 0, "failed": 0})
            finally:
                worker.request_shutdown()
                await asyncio.wait_for(task, timeout=3.0)


if __name__ == "__main__":
    unittest.main()
