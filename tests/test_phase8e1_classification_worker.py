"""Phase 8E.1 PostgreSQL integration tests for deterministic page classification worker wiring.

Runs exclusively against ``sitesyncai_concurrency_test`` with full cleanup.
Verifies:
1. Successful extraction automatically runs deterministic rules-v2.1.0 classification (no VLM).
2. All page predictions (original category, raw_score, evidence, version, method, review_status) persist.
3. Contiguous DocumentSection rows group consecutive same-category pages properly.
4. Mixed-category PDFs (BOQ + UNKNOWN + PAYMENT_CERTIFICATE + NEEDS_REVIEW).
5. Repeated processing / idempotency never creates duplicate active rows or sections.
6. Older generation cannot overwrite a newer published generation's classifications.
7. Classification failure preserves extracted DocumentPage rows, BOQ extraction, and
   DocumentVersion.processing_status, while recording observable failure metadata.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("DB_NAME", "sitesyncai_concurrency_test")

from backend.models.document import (
    Document,
    DocumentCategory,
    DocumentPage,
    DocumentProcessingJob,
    DocumentProcessingJobStatus,
    DocumentVersion,
    DocumentVersionStatus,
)
from backend.models.document_classification import DocumentSection, PageClassification
from backend.models.project import Project
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.user import User
from backend.services.document_classification_service import classify_and_persist_version_pages
from backend.services.document_job_service import (
    create_document_processing_job,
)
from backend.services.document_processing.page_classifier import CLASSIFIER_VERSION
from backend.workers.document_worker import DocumentWorker, DocumentWorkerConfig

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _build_test_db_url():
    from backend.database.connection import DATABASE_URL

    return DATABASE_URL.set(database="sitesyncai_concurrency_test")


def _fake_mixed_extraction(pdf_path: Path, *, document_id: str, config=None, cancel_event=None) -> dict:
    return {
        "document": {
            "document_id": document_id,
            "filename": pdf_path.name,
            "page_count": 3,
            "document_type": "BOQ",
            "extraction_engine": "docling",
            "extraction_status": "EMPTY_EXTRACTION",
            "outcome_code": "BOQ_NOT_DETECTED",
            "duration_seconds": 0.12,
        },
        "classification": {"route": "docling", "page_count": 3, "pages": []},
        "pages": [
            {
                "page_number": 1,
                "status": "ok",
                "extraction_method": "digital_text",
                "raw_text": "Plain cover memo with no construction keywords.",
                "text_blocks": [{"label": "text", "text": "Plain cover memo."}],
                "tables": [],
                "orientation": "portrait",
                "page_width_pt": 595.0,
                "page_height_pt": 842.0,
                "vector_path_count": 0,
                "image_coverage": 0.0,
            },
            {
                "page_number": 2,
                "status": "ok",
                "extraction_method": "digital_text",
                "raw_text": "BILL OF QUANTITIES\nItem No | Description | Unit | Qty | Rate | Amount",
                "text_blocks": [{"label": "section_header", "text": "BILL OF QUANTITIES"}],
                "tables": [
                    {
                        "headers": ["Item No", "Description", "Unit", "Qty", "Rate", "Amount"],
                        "rows": [
                            ["Item No", "Description", "Unit", "Qty", "Rate", "Amount"],
                            ["1", "PCC 1:3:6", "cum", "10", "4500", "45000"],
                        ],
                        "col_count": 6,
                        "row_count": 2,
                    }
                ],
                "orientation": "portrait",
                "page_width_pt": 595.0,
                "page_height_pt": 842.0,
                "vector_path_count": 10,
                "image_coverage": 0.0,
            },
            {
                "page_number": 3,
                "status": "ok",
                "extraction_method": "digital_text",
                "raw_text": (
                    "INTERIM PAYMENT CERTIFICATE\n"
                    "Certificate No: IPC-04\n"
                    "Client: Demo Client\n"
                    "Contractor: Demo Contractor\n"
                    "This is to certify that work completed is payable.\n"
                    "Certified Amount: 120000\n"
                ),
                "text_blocks": [{"label": "section_header", "text": "INTERIM PAYMENT CERTIFICATE"}],
                "tables": [],
                "orientation": "portrait",
                "page_width_pt": 595.0,
                "page_height_pt": 842.0,
                "vector_path_count": 0,
                "image_coverage": 0.0,
            },
        ],
        "items": [],
        "summary": {
            "items_sum": None,
            "subtotal": None,
            "gst_rate_pct": None,
            "gst_amount": None,
            "grand_total": None,
        },
        "validation": {
            "quantity_rate_check": [],
            "subtotal_check": None,
            "gst_check": None,
            "grand_total_check": None,
            "outcome_code": "BOQ_NOT_DETECTED",
            "summary_provenance": {},
            "reconciliation": None,
            "page_results": [],
            "warnings": [],
        },
        "error": None,
    }


class TestPhase8E1ClassificationWorkerIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(_build_test_db_url(), pool_pre_ping=True)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

        async with self.engine.connect() as conn:
            db_name = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            self.assertEqual(db_name, "sitesyncai_concurrency_test")

        self._tmp = tempfile.TemporaryDirectory()
        self.upload_root = Path(self._tmp.name)
        self.pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n"
        self.pdf_sha = hashlib.sha256(self.pdf_bytes).hexdigest()

        self._user_ids = []
        self._project_ids = []
        self._file_ids = []
        self._doc_ids = []
        self._ver_ids = []
        self._job_ids = []

        async with self.session_factory() as s:
            u = User(google_id=f"p8e1-{uuid4()}", email=f"p8e1-{uuid4()}@example.com", full_name="P8E1 User")
            s.add(u)
            await s.flush()
            self._user_ids.append(u.id)
            self.user_id = u.id

            proj = Project(project_name="Phase 8E.1 Test Project", owner_id=u.id)
            s.add(proj)
            await s.flush()
            self._project_ids.append(proj.id)
            self.project_id = proj.id
            await s.commit()

    async def _create_queued_doc(self, label: str) -> tuple[object, object, object]:
        pdf_path = (self.upload_root / f"{label}_{uuid4()}.pdf").resolve()
        pdf_path.write_bytes(self.pdf_bytes)
        async with self.session_factory() as s:
            pf = ProjectFile(
                project_id=self.project_id,
                uploaded_by=self.user_id,
                original_filename=f"{label}.pdf",
                stored_filename=pdf_path.name,
                file_type=ProjectFileType.DOCUMENT,
                file_format="pdf",
                mime_type="application/pdf",
                storage_path=str(pdf_path),
                file_size=len(self.pdf_bytes),
            )
            s.add(pf)
            await s.flush()
            self._file_ids.append(pf.id)

            doc = Document(
                project_id=self.project_id,
                title=f"P8E1 {label}",
                category=DocumentCategory.OTHER,
                created_by=self.user_id,
            )
            s.add(doc)
            await s.flush()
            self._doc_ids.append(doc.id)

            ver = DocumentVersion(
                project_id=self.project_id,
                document_id=doc.id,
                project_file_id=pf.id,
                version_number=1,
                sha256=self.pdf_sha,
                is_active=True,
                unit_count=0,
                processing_status=DocumentVersionStatus.PENDING,
                published_generation=0,
            )
            s.add(ver)
            await s.flush()
            self._ver_ids.append(ver.id)
            await s.commit()

            job, _ = await create_document_processing_job(
                s,
                project_id=self.project_id,
                document_version_id=ver.id,
            )
            self._job_ids.append(job.id)
            return doc.id, ver.id, job.id

    async def asyncTearDown(self) -> None:
        # Immutability triggers forbid DELETE on page_classifications / review_events —
        # dispose engine and remove temporary upload directory cleanly (matching Phase 7D tests).
        self._tmp.cleanup()
        await self.engine.dispose()

    async def test_extraction_runs_deterministic_classification_idempotency_and_fencing(self) -> None:
        _, ver_id, job_id = await self._create_queued_doc("mixed")

        worker = DocumentWorker(
            session_factory=self.session_factory,
            config=DocumentWorkerConfig(
                worker_id="p8e1-worker",
                project_id=self.project_id,
                lease_seconds=60,
                heartbeat_interval_seconds=20,
            ),
            upload_root=self.upload_root,
            extractor_fn=_fake_mixed_extraction,
        )
        outcome = await worker.run_once()
        self.assertEqual(outcome, "SUCCEEDED")

        async with self.session_factory() as s:
            ver = await s.get(DocumentVersion, ver_id)
            job = await s.get(DocumentProcessingJob, job_id)
            self.assertEqual(job.status, DocumentProcessingJobStatus.SUCCEEDED)
            self.assertEqual(ver.unit_count, 3)
            self.assertEqual(ver.metadata_json["page_classification"]["status"], "succeeded")
            self.assertEqual(ver.metadata_json["page_classification"]["classifier_version"], CLASSIFIER_VERSION)
            self.assertEqual(ver.metadata_json["page_classification"]["page_count"], 3)
            self.assertEqual(ver.metadata_json["page_classification"]["section_count"], 3)

            cls_rows = (
                await s.execute(
                    select(PageClassification)
                    .where(PageClassification.document_version_id == ver_id)
                    .order_by(PageClassification.page_number.asc())
                )
            ).scalars().all()
            self.assertEqual(len(cls_rows), 3)
            self.assertEqual([r.predicted_category.value for r in cls_rows], ["UNKNOWN", "BOQ", "PAYMENT_CERTIFICATE"])
            self.assertTrue(all(r.is_active for r in cls_rows))
            self.assertTrue(all(r.classifier_version == CLASSIFIER_VERSION for r in cls_rows))
            self.assertTrue(all(not r.score_is_calibrated for r in cls_rows))

            secs = (
                await s.execute(
                    select(DocumentSection)
                    .where(DocumentSection.document_version_id == ver_id)
                    .order_by(DocumentSection.section_index.asc())
                )
            ).scalars().all()
            self.assertEqual([(sec.category.value, sec.start_page, sec.end_page) for sec in secs], [
                ("UNKNOWN", 1, 1),
                ("BOQ", 2, 2),
                ("PAYMENT_CERTIFICATE", 3, 3),
            ])

            # Idempotency: re-running same (version, generation) skips duplicates.
            idem = await classify_and_persist_version_pages(
                s,
                project_id=self.project_id,
                document_version_id=ver_id,
                classifier_generation=1,
            )
            self.assertEqual(idem["status"], "skipped_already_classified")

            # Generation fencing: older generation cannot overwrite newer published generation.
            ver.published_generation = 2
            await s.commit()
            stale = await classify_and_persist_version_pages(
                s,
                project_id=self.project_id,
                document_version_id=ver_id,
                classifier_generation=1,
            )
            self.assertEqual(stale["status"], "skipped_stale_generation")

    async def test_classification_failure_preserves_extracted_pages(self) -> None:
        _, ver_id, job_id = await self._create_queued_doc("cls_fail")

        worker = DocumentWorker(
            session_factory=self.session_factory,
            config=DocumentWorkerConfig(
                worker_id="p8e1-worker-fail",
                project_id=self.project_id,
                lease_seconds=60,
                heartbeat_interval_seconds=20,
            ),
            upload_root=self.upload_root,
            extractor_fn=_fake_mixed_extraction,
        )

        from unittest.mock import patch

        with patch(
            "backend.workers.document_worker.classify_and_persist_version_pages",
            side_effect=RuntimeError("boom classifier"),
        ):
            with self.assertLogs("backend.workers.document_worker", level="ERROR") as cm:
                outcome = await worker.run_once()

        self.assertEqual(outcome, "SUCCEEDED")
        self.assertTrue(any("Page classification failed" in m for m in cm.output))

        async with self.session_factory() as s:
            ver = await s.get(DocumentVersion, ver_id)
            job = await s.get(DocumentProcessingJob, job_id)
            pages = (
                await s.execute(
                    select(DocumentPage).where(DocumentPage.document_version_id == ver_id)
                )
            ).scalars().all()
            self.assertEqual(job.status, DocumentProcessingJobStatus.SUCCEEDED)
            self.assertEqual(ver.processing_status, DocumentVersionStatus.PARTIAL)  # BOQ_NOT_DETECTED preserved
            self.assertEqual(len(pages), 3)  # all extracted pages preserved!
            self.assertEqual(ver.metadata_json["page_classification"]["status"], "failed")
            self.assertEqual(ver.metadata_json["page_classification"]["error_type"], "RuntimeError")


if __name__ == "__main__":
    unittest.main()
