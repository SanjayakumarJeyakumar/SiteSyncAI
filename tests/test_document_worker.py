"""PostgreSQL integration tests for Phase 3 Document job service & standalone worker.

Targets EXCLUSIVELY ``sitesyncai_concurrency_test`` — refuses to run against ``sitesyncai``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from uuid import UUID, uuid4

from sqlalchemy import URL, delete, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.database.connection import DB_HOST, DB_PASSWORD, DB_PORT, DB_USER
from backend.models.document import (
    Document,
    DocumentCategory,
    DocumentPage,
    DocumentProcessingJob,
    DocumentProcessingJobStatus,
    DocumentVersion,
    DocumentVersionStatus,
)
from backend.models.project import Project
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.user import User
from backend.services.document_job_service import (
    IdempotencyConflictError,
    claim_next_document_job,
    create_document_processing_job,
    mark_document_job_failed_or_retry,
    persist_and_finalize_document_job,
    recover_stale_document_jobs,
    renew_document_job_lease,
)
from backend.workers.document_worker import DocumentWorker, DocumentWorkerConfig

TEST_DB_NAME = "sitesyncai_concurrency_test"
REPO_ROOT = Path(__file__).resolve().parent.parent

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _make_fake_extraction(
    *,
    status: str = "SUCCESS",
    outcome_code: str = "BOQ_EXTRACTED",
    engine: str = "paddleocr",
    item_text: str = "Excavation",
    page_count: int = 1,
    error: dict | None = None,
) -> dict:
    return {
        "document": {
            "document_id": str(uuid4()),
            "filename": "sample.pdf",
            "page_count": page_count,
            "document_type": "BOQ",
            "extraction_engine": engine,
            "extraction_status": status,
            "outcome_code": outcome_code,
            "duration_seconds": 0.25,
        },
        "classification": {
            "page_count": page_count,
            "route": engine,
            "pages": [
                {"page_number": i, "char_count": 0, "image_coverage": 0.99, "classification": "scanned", "deskew": {"applied": False}}
                for i in range(1, page_count + 1)
            ],
        },
        "items": (
            [
                {
                    "item": "1.1",
                    "description": item_text,
                    "grade": "M25",
                    "unit": "Cum",
                    "quantity": "10.00",
                    "rate": "500.00",
                    "amount": "5000.00",
                    "confidence": {"average_ocr_confidence": 0.98},
                    "flags": [],
                    "provenance": {"item": {"source_page": 1, "bbox": [10, 10, 50, 25]}},
                }
            ]
            if status in ("SUCCESS", "PARTIAL_SUCCESS")
            else []
        ),
        "summary": {"items_sum": "5000.00" if status == "SUCCESS" else None, "subtotal": None, "gst_rate_pct": None, "gst_amount": None, "grand_total": None},
        "validation": {
            "quantity_rate_check": [],
            "subtotal_check": None,
            "gst_check": None,
            "grand_total_check": None,
            "outcome_code": outcome_code,
            "summary_provenance": {},
            "reconciliation": None,
            "page_results": [{"page_number": 1, "status": "ok", "raw_region_count": 5}],
            "warnings": [],
        },
        "error": error,
    }


class TestDocumentWorkerIsolation(unittest.TestCase):
    def test_worker_imports_no_heavy_ocr_or_docling_deps(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, backend.workers.document_worker; "
                "bad=[m for m in ('docling','paddle','paddleocr','paddlex','cv2') if m in sys.modules]; "
                "assert not bad, f'Unexpected imports: {bad}'; print('WORKER_CLEAN')",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("WORKER_CLEAN", proc.stdout)


class TestDocumentJobAndWorkerPostgreSQL(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        url = URL.create(
            drivername="postgresql+psycopg",
            username=DB_USER,
            password=DB_PASSWORD,
            host=DB_HOST,
            port=DB_PORT,
            database=TEST_DB_NAME,
        )
        self.engine = create_async_engine(url, pool_pre_ping=True)
        self.Session = async_sessionmaker(bind=self.engine, expire_on_commit=False)
        async with self.engine.connect() as conn:
            actual = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            if actual != TEST_DB_NAME:
                raise RuntimeError(f"Refusing to run against {actual!r}; expected {TEST_DB_NAME!r}.")

        self.tmpdir = tempfile.TemporaryDirectory()
        self.upload_root = Path(self.tmpdir.name)
        self.pdf_bytes = b"%PDF-1.4\n%fake-test-pdf\n%%EOF\n"
        self.pdf_sha = hashlib.sha256(self.pdf_bytes).hexdigest()
        self.pdf_path = self.upload_root / f"{uuid4()}.pdf"
        self.pdf_path.write_bytes(self.pdf_bytes)

        self.user_id = uuid4()
        self.project_id = uuid4()
        self.doc_id = uuid4()
        self.file_id = uuid4()
        self.version_id = uuid4()
        self.version2_id = uuid4()
        self.file2_id = uuid4()

        async with self.Session() as s:
            tag = self.user_id.hex[:8]
            s.add(User(id=self.user_id, google_id=f"docw-{tag}", email=f"docw-{tag}@example.test", full_name="Doc Tester", is_active=True, email_verified=True))
            await s.flush()
            s.add(Project(id=self.project_id, project_name="Doc Worker Test", owner_id=self.user_id))
            await s.flush()
            # Uses ProjectFileType.REPORT because DB enum migration adding 'document' is pending approval.
            s.add_all(
                [
                    ProjectFile(
                        id=self.file_id,
                        project_id=self.project_id,
                        uploaded_by=self.user_id,
                        original_filename="boq_v1.pdf",
                        stored_filename=self.pdf_path.name,
                        file_type=ProjectFileType.REPORT,
                        file_format="pdf",
                        mime_type="application/pdf",
                        storage_path=str(self.pdf_path),
                        file_size=len(self.pdf_bytes),
                    ),
                    ProjectFile(
                        id=self.file2_id,
                        project_id=self.project_id,
                        uploaded_by=self.user_id,
                        original_filename="boq_v2.pdf",
                        stored_filename=self.pdf_path.name,
                        file_type=ProjectFileType.REPORT,
                        file_format="pdf",
                        mime_type="application/pdf",
                        storage_path=str(self.pdf_path),
                        file_size=len(self.pdf_bytes),
                    ),
                ]
            )
            await s.flush()
            s.add(Document(id=self.doc_id, project_id=self.project_id, title="Test BOQ", category=DocumentCategory.BOQ, created_by=self.user_id))
            await s.flush()
            s.add_all(
                [
                    DocumentVersion(id=self.version_id, project_id=self.project_id, document_id=self.doc_id, project_file_id=self.file_id, version_number=1, sha256=self.pdf_sha, is_active=True),
                    DocumentVersion(id=self.version2_id, project_id=self.project_id, document_id=self.doc_id, project_file_id=self.file2_id, version_number=2, sha256=self.pdf_sha, is_active=False),
                ]
            )
            await s.commit()

    async def asyncTearDown(self) -> None:
        async with self.Session() as s:
            # Immutable BOQ audit records are protected by triggers and ON DELETE RESTRICT.
            # Only clean up test rows when no BOQExtraction references this test project.
            has_boq = (
                await s.execute(
                    text("SELECT 1 FROM boq_extractions WHERE project_id = :pid LIMIT 1"),
                    {"pid": self.project_id},
                )
            ).scalar_one_or_none()
            if not has_boq:
                await s.execute(delete(DocumentPage).where(DocumentPage.document_version_id.in_([self.version_id, self.version2_id])))
                # Break circular latest_job_id FK before deleting jobs.
                await s.execute(
                    text("UPDATE document_versions SET latest_job_id = NULL WHERE id = ANY(:ids)"),
                    {"ids": [self.version_id, self.version2_id]},
                )
                await s.execute(delete(DocumentProcessingJob).where(DocumentProcessingJob.project_id == self.project_id))
                await s.execute(delete(DocumentVersion).where(DocumentVersion.project_id == self.project_id))
                await s.execute(delete(Document).where(Document.project_id == self.project_id))
                await s.execute(delete(ProjectFile).where(ProjectFile.project_id == self.project_id))
                await s.execute(delete(Project).where(Project.id == self.project_id))
                await s.execute(delete(User).where(User.id == self.user_id))
                await s.commit()
            else:
                # Deterministic cleanup: terminate any leftover queued/processing jobs belonging strictly to this test project.
                await s.execute(
                    text(
                        "UPDATE document_processing_jobs "
                        "SET status = 'failed', error_code = 'TEST_CLEANUP', lease_expires_at = NULL, completed_at = now() "
                        "WHERE project_id = :pid AND status IN ('queued', 'processing')"
                    ),
                    {"pid": self.project_id},
                )
                await s.commit()
        await self.engine.dispose()
        self.tmpdir.cleanup()

    async def test_01_job_creation_monotonic_generation_and_idempotency(self):
        async with self.Session() as s:
            j1, c1 = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id, idempotency_key="k-1")
            j1_dup, c_dup = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id, idempotency_key="k-1")
            j2, c2 = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id, idempotency_key="k-2")
            self.assertTrue(c1)
            self.assertFalse(c_dup)
            self.assertEqual(j1.id, j1_dup.id)
            self.assertTrue(c2)
            self.assertEqual((j1.generation, j2.generation), (1, 2))

            with self.assertRaises(IdempotencyConflictError):
                await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version2_id, idempotency_key="k-1")

    async def test_02_two_workers_skip_locked_claim_distinct_jobs(self):
        async with self.Session() as s:
            j1, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id)
            j2, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version2_id)

        async def _claim(wid: str):
            async with self.Session() as s:
                return await claim_next_document_job(s, worker_id=wid, lease_seconds=120, project_id=self.project_id)

        # Claim only our two newly created jobs even if other tests left rows behind.
        c1, c2 = await asyncio.gather(_claim("w-a"), _claim("w-b"))
        self.assertIsNotNone(c1)
        self.assertIsNotNone(c2)
        self.assertNotEqual(c1.id, c2.id)
        self.assertIn(c1.id, {j1.id, j2.id})
        self.assertIn(c2.id, {j1.id, j2.id})

    async def test_03_heartbeat_renewal_and_expired_lease_rejection(self):
        async with self.Session() as s:
            job, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id)
            job_id = job.id
            claimed = await claim_next_document_job(s, worker_id="w-hb", lease_seconds=60, project_id=self.project_id)
            old_lease = claimed.lease_expires_at
            new_lease = await renew_document_job_lease(s, job_id=job_id, worker_id="w-hb", claimed_attempts=1, lease_seconds=300)
            self.assertIsNotNone(new_lease)
            self.assertGreater(new_lease, old_lease)

            # Wrong worker rejected
            self.assertIsNone(await renew_document_job_lease(s, job_id=job_id, worker_id="w-other", claimed_attempts=1, lease_seconds=300))

            # Force lease expiration in DB time -> renew and publish must both fail
            await s.execute(
                text("UPDATE document_processing_jobs SET lease_expires_at = now() - interval '5 seconds' WHERE id = :jid"),
                {"jid": job_id},
            )
            await s.commit()
            self.assertIsNone(await renew_document_job_lease(s, job_id=job_id, worker_id="w-hb", claimed_attempts=1, lease_seconds=300))
            pub = await persist_and_finalize_document_job(s, job_id=job_id, worker_id="w-hb", claimed_attempts=1, extraction_result=_make_fake_extraction())
            self.assertFalse(pub.published)
            self.assertEqual(pub.reason, "ownership_or_lease_lost")

    async def test_04_retry_exhaustion_and_stale_recovery(self):
        async with self.Session() as s:
            job, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id, max_attempts=2)
            job_id = job.id
            c1 = await claim_next_document_job(s, worker_id="w-r1", lease_seconds=60, project_id=self.project_id)
            self.assertEqual(c1.id, job_id)
            # Simulate crashed worker with expired lease -> recovery requeues
            await s.execute(text("UPDATE document_processing_jobs SET lease_expires_at = now() - interval '10 seconds' WHERE id = :jid"), {"jid": job_id})
            await s.commit()
            rec1 = await recover_stale_document_jobs(s, project_id=self.project_id)
            self.assertEqual(rec1["requeued"], 1)

            c2 = await claim_next_document_job(s, worker_id="w-r2", lease_seconds=60, project_id=self.project_id)
            self.assertEqual(c2.id, job_id)
            self.assertEqual(c2.attempts, 2)
            # Exhausted attempt expires -> recovery marks FAILED and updates DocumentVersion
            await s.execute(text("UPDATE document_processing_jobs SET lease_expires_at = now() - interval '10 seconds' WHERE id = :jid"), {"jid": job_id})
            await s.commit()
            rec2 = await recover_stale_document_jobs(s, project_id=self.project_id)
            self.assertEqual(rec2["failed"], 1)

            j_after = await s.get(DocumentProcessingJob, job_id)
            v_after = await s.get(DocumentVersion, self.version_id)
            self.assertEqual(j_after.status, DocumentProcessingJobStatus.FAILED)
            self.assertEqual(j_after.error_code, "LEASE_EXPIRED_MAX_ATTEMPTS")
            self.assertEqual(v_after.processing_status, DocumentVersionStatus.FAILED)

    async def test_05_atomic_publication_and_generation_fencing(self):
        async with self.Session() as s:
            j_old, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id)  # gen=1
            j_new, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id)  # gen=2
            c_old = await claim_next_document_job(s, worker_id="w-old", lease_seconds=120, project_id=self.project_id)
            c_new = await claim_next_document_job(s, worker_id="w-new", lease_seconds=120, project_id=self.project_id)
            self.assertEqual((c_old.generation, c_new.generation), (1, 2))

            # Newer generation publishes first -> SUCCEEDED & published_generation = 2
            pub_new = await persist_and_finalize_document_job(
                s,
                job_id=c_new.id,
                worker_id="w-new",
                claimed_attempts=1,
                extraction_result=_make_fake_extraction(item_text="NEW_GEN_TEXT"),
            )
            self.assertTrue(pub_new.published)
            self.assertEqual(pub_new.version_status, DocumentVersionStatus.READY)

            # Older generation tries to publish afterward with STILL-VALID lease -> REJECTED!
            pub_old = await persist_and_finalize_document_job(
                s,
                job_id=c_old.id,
                worker_id="w-old",
                claimed_attempts=1,
                extraction_result=_make_fake_extraction(item_text="STALE_GEN_TEXT"),
            )
            self.assertFalse(pub_old.published)
            self.assertEqual(pub_old.reason, "stale_generation")

            ver = await s.get(DocumentVersion, self.version_id)
            self.assertEqual(ver.published_generation, 2)
            self.assertEqual(ver.latest_job_id, c_new.id)
            pages = (await s.execute(select(DocumentPage).where(DocumentPage.document_version_id == self.version_id))).scalars().all()
            self.assertEqual(len(pages), 1)
            self.assertIn("NEW_GEN_TEXT", pages[0].raw_text or "")

    async def test_06_rollback_on_publication_failure(self):
        async with self.Session() as s:
            job, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id)
            claimed = await claim_next_document_job(s, worker_id="w-rb", lease_seconds=120, project_id=self.project_id)
            claimed_id = claimed.id
            # Inject DB error during page flush -> entire tx must roll back
            bad_page = DocumentPage(
                document_version_id=self.version_id,
                unit_type="pdf_page",
                unit_index=1,
                extraction_method="ocr",
                extraction_confidence=5.0,  # violates ck_document_pages_confidence_range (0..1)!
            )
            with mock.patch("backend.services.document_job_service.build_document_pages_from_extraction", return_value=[bad_page]):
                with self.assertRaises(Exception):
                    await persist_and_finalize_document_job(
                        s,
                        job_id=claimed_id,
                        worker_id="w-rb",
                        claimed_attempts=1,
                        extraction_result=_make_fake_extraction(),
                    )
                await s.rollback()

            ver = await s.get(DocumentVersion, self.version_id)
            j_after = await s.get(DocumentProcessingJob, claimed_id)
            self.assertEqual(ver.published_generation, 0)
            self.assertEqual(ver.processing_status, DocumentVersionStatus.PENDING)
            self.assertEqual(j_after.status, DocumentProcessingJobStatus.PROCESSING)

    async def test_07_worker_timeout_partial_success_distinct_failures_and_shutdown(self):
        # 1. Timeout retries then fails
        async with self.Session() as s:
            j_to, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version_id, max_attempts=2)

        def _timeout_ext(*args, **kwargs):
            return _make_fake_extraction(status="FAILED", outcome_code="SUBPROCESS_TIMEOUT", error={"code": "SUBPROCESS_TIMEOUT", "message": "timeout"})

        w = DocumentWorker(session_factory=self.Session, config=DocumentWorkerConfig(worker_id="w-to", lease_seconds=60, heartbeat_interval_seconds=10.0, project_id=self.project_id), upload_root=self.upload_root, extractor_fn=_timeout_ext)
        self.assertEqual(await w.run_once(), "REQUEUED")
        self.assertEqual(await w.run_once(), "FAILED")
        async with self.Session() as s:
            jt = await s.get(DocumentProcessingJob, j_to.id)
            self.assertEqual(jt.error_code, "SUBPROCESS_TIMEOUT")

        # 2. Partial page success publishes DocumentVersionStatus.PARTIAL
        async with self.Session() as s:
            j_ps, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version2_id)

        def _partial_ext(*args, **kwargs):
            return _make_fake_extraction(status="PARTIAL_SUCCESS", outcome_code="PARTIAL_EXTRACTION", page_count=2, error={"code": "PARTIAL_PAGE_FAILURE", "failed_pages": [2]})

        w2 = DocumentWorker(session_factory=self.Session, config=DocumentWorkerConfig(worker_id="w-ps", lease_seconds=60, heartbeat_interval_seconds=10.0, project_id=self.project_id), upload_root=self.upload_root, extractor_fn=_partial_ext)
        self.assertEqual(await w2.run_once(), "SUCCEEDED")
        async with self.Session() as s:
            v2 = await s.get(DocumentVersion, self.version2_id)
            self.assertEqual(v2.processing_status, DocumentVersionStatus.PARTIAL)
            self.assertEqual(v2.metadata_json.get("outcome_code"), "PARTIAL_EXTRACTION")

        # 3. Graceful shutdown cancels active extractor and requeues job
        async with self.Session() as s:
            j_sd, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version2_id)

        started = threading.Event()

        def _wait_cancel(*args, cancel_event=None, **kwargs):
            started.set()
            while not cancel_event.is_set():
                time.sleep(0.05)
            return _make_fake_extraction(status="FAILED", outcome_code="SUBPROCESS_CANCELLED", error={"code": "SUBPROCESS_CANCELLED", "message": "cancelled"})

        w3 = DocumentWorker(session_factory=self.Session, config=DocumentWorkerConfig(worker_id="w-sd", lease_seconds=60, heartbeat_interval_seconds=10.0, project_id=self.project_id), upload_root=self.upload_root, extractor_fn=_wait_cancel)
        run_task = asyncio.create_task(w3.run_once())
        while not started.is_set():
            await asyncio.sleep(0.02)
        w3.request_shutdown()
        res_sd = await run_task
        self.assertEqual(res_sd, "REQUEUED_SHUTDOWN")
        async with self.Session() as s:
            js = await s.get(DocumentProcessingJob, j_sd.id)
            self.assertEqual(js.status, DocumentProcessingJobStatus.QUEUED)
            self.assertEqual(js.error_code, "WORKER_SHUTDOWN")

        # Drain requeued shutdown job before running the mixed-document test
        async with self.Session() as s:
            await s.execute(delete(DocumentProcessingJob).where(DocumentProcessingJob.id == j_sd.id))
            await s.commit()

        # 4. Non-retryable UNSUPPORTED_MIXED_DOCUMENT fails immediately without retrying
        async with self.Session() as s:
            j_mx, _ = await create_document_processing_job(s, project_id=self.project_id, document_version_id=self.version2_id, max_attempts=3)

        def _mixed_ext(*args, **kwargs):
            return _make_fake_extraction(status="UNSUPPORTED_MIXED_DOCUMENT", outcome_code="UNSUPPORTED_MIXED_DOCUMENT", engine="none")

        w4 = DocumentWorker(session_factory=self.Session, config=DocumentWorkerConfig(worker_id="w-mx", lease_seconds=60, heartbeat_interval_seconds=10.0, project_id=self.project_id), upload_root=self.upload_root, extractor_fn=_mixed_ext)
        self.assertEqual(await w4.run_once(), "FAILED")
        async with self.Session() as s:
            jm = await s.get(DocumentProcessingJob, j_mx.id)
            self.assertEqual(jm.attempts, 1)
            self.assertEqual(jm.error_code, "UNSUPPORTED_MIXED_DOCUMENT")

    async def test_08_outcome_code_status_mapping_matrix(self):
        cases = [
            # (label, ext_status, outcome_code, engine, error, exp_job_status, exp_ver_status, exp_error_code)
            ("boq_extracted", "SUCCESS", "BOQ_EXTRACTED", "docling", None, DocumentProcessingJobStatus.SUCCEEDED, DocumentVersionStatus.READY, None),
            ("boq_not_detected", "EMPTY_EXTRACTION", "BOQ_NOT_DETECTED", "docling", None, DocumentProcessingJobStatus.SUCCEEDED, DocumentVersionStatus.PARTIAL, None),
            ("ocr_no_readable_text", "EMPTY_EXTRACTION", "OCR_NO_READABLE_TEXT", "paddleocr", None, DocumentProcessingJobStatus.SUCCEEDED, DocumentVersionStatus.FAILED, None),
            ("no_extractable_text", "EMPTY_EXTRACTION", "NO_EXTRACTABLE_TEXT", "docling", None, DocumentProcessingJobStatus.SUCCEEDED, DocumentVersionStatus.FAILED, None),
            ("partial_extraction", "PARTIAL_SUCCESS", "PARTIAL_EXTRACTION", "paddleocr", {"code": "PARTIAL_PAGE_FAILURE", "failed_pages": [2]}, DocumentProcessingJobStatus.SUCCEEDED, DocumentVersionStatus.PARTIAL, None),
        ]
        for label, ext_status, outcome_code, engine, err, exp_job_st, exp_ver_st, exp_err in cases:
            with self.subTest(case=label):
                async with self.Session() as s:
                    job, _ = await create_document_processing_job(
                        s,
                        project_id=self.project_id,
                        document_version_id=self.version_id,
                        max_attempts=3,
                    )
                    job_id = job.id

                def _fake(*args, _st=ext_status, _oc=outcome_code, _eng=engine, _err=err, **kwargs):
                    return _make_fake_extraction(
                        status=_st,
                        outcome_code=_oc,
                        engine=_eng,
                        page_count=2 if _st == "PARTIAL_SUCCESS" else 1,
                        error=_err,
                    )

                worker = DocumentWorker(
                    session_factory=self.Session,
                    config=DocumentWorkerConfig(
                        worker_id=f"w-{label}",
                        lease_seconds=60,
                        heartbeat_interval_seconds=10.0,
                        project_id=self.project_id,
                    ),
                    upload_root=self.upload_root,
                    extractor_fn=_fake,
                )
                run_res = await worker.run_once()
                self.assertEqual(run_res, "SUCCEEDED")

                async with self.Session() as s:
                    j_after = await s.get(DocumentProcessingJob, job_id)
                    v_after = await s.get(DocumentVersion, self.version_id)
                    self.assertEqual(j_after.attempts, 1, f"{label} must not retry")
                    self.assertEqual(j_after.status, exp_job_st)
                    self.assertEqual(j_after.error_code, exp_err)
                    self.assertEqual(v_after.processing_status, exp_ver_st)
                    self.assertEqual(v_after.metadata_json.get("outcome_code"), outcome_code)
                    self.assertEqual(v_after.metadata_json.get("extraction_status"), ext_status)

        # Actual infrastructure failure follows retry policy -> terminal FAILED on both job and version
        with self.subTest(case="infra_failure_retries_then_fails"):
            async with self.Session() as s:
                j_inf, _ = await create_document_processing_job(
                    s,
                    project_id=self.project_id,
                    document_version_id=self.version2_id,
                    max_attempts=2,
                )
                j_inf_id = j_inf.id

            def _fail_ext(*args, **kwargs):
                return _make_fake_extraction(
                    status="FAILED",
                    outcome_code="OCR_INFERENCE_FAILED",
                    engine="paddleocr",
                    error={"code": "OCR_INFERENCE_FAILED", "message": "worker crash"},
                )

            w_inf = DocumentWorker(
                session_factory=self.Session,
                config=DocumentWorkerConfig(
                    worker_id="w-inf",
                    lease_seconds=60,
                    heartbeat_interval_seconds=10.0,
                    project_id=self.project_id,
                ),
                upload_root=self.upload_root,
                extractor_fn=_fail_ext,
            )
            self.assertEqual(await w_inf.run_once(), "REQUEUED")
            self.assertEqual(await w_inf.run_once(), "FAILED")
            async with self.Session() as s:
                ji = await s.get(DocumentProcessingJob, j_inf_id)
                v2 = await s.get(DocumentVersion, self.version2_id)
                self.assertEqual(ji.attempts, 2)
                self.assertEqual(ji.status, DocumentProcessingJobStatus.FAILED)
                self.assertEqual(ji.error_code, "OCR_INFERENCE_FAILED")
                self.assertEqual(v2.processing_status, DocumentVersionStatus.FAILED)


if __name__ == "__main__":
    unittest.main()
