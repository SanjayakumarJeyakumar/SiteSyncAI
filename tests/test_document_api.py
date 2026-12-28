"""Phase 5A FastAPI tests for authenticated Document Intelligence endpoints.

Targets EXCLUSIVELY ``sitesyncai_concurrency_test`` — never runs FastAPI lifespan
against ``sitesyncai`` and overrides ``get_db`` / ``get_current_user`` cleanly.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import URL, delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.api.dependencies import get_current_user
from backend.api.routes import documents as doc_routes
from backend.database.connection import DB_HOST, DB_PASSWORD, DB_PORT, DB_USER, get_db
from backend.main import app
from backend.models.boq import (
    BOQExtraction,
    BOQLineItem,
    BOQReconciliationStatus,
    BOQReviewStatus,
    BOQSummary,
)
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
from backend.models.project_member import ProjectMember, ProjectRole
from backend.models.user import User
from backend.schemas.document import (
    DocumentBOQResponse,
    DocumentDetailResponse,
    DocumentJobStatusResponse,
    DocumentListItemResponse,
    DocumentUploadResponse,
    DocumentVersionSummaryResponse,
)

TEST_DB_NAME = "sitesyncai_concurrency_test"
VALID_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
VALID_PDF_2 = b"%PDF-1.7\n1 0 obj<< /Type /Catalog >>endobj\n%%EOF\n"

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


class TestDocumentAPIRoutesAndSchemas(unittest.TestCase):
    def test_all_phase5a_routes_registered(self):
        paths = set(app.openapi()["paths"].keys())
        expected = {
            "/api/v1/projects/{project_id}/documents",
            "/api/v1/documents/{document_id}",
            "/api/v1/documents/{document_id}/versions",
            "/api/v1/documents/{document_id}/jobs/{job_id}",
            "/api/v1/documents/{document_id}/boq",
        }
        self.assertTrue(expected.issubset(paths))

    def test_schemas_expose_no_storage_paths_or_secrets(self):
        for schema in (
            DocumentUploadResponse,
            DocumentListItemResponse,
            DocumentDetailResponse,
            DocumentVersionSummaryResponse,
            DocumentJobStatusResponse,
            DocumentBOQResponse,
        ):
            fields = set(schema.model_fields.keys())
            for forbidden in ("storage_path", "stored_filename", "file_path", "password", "traceback"):
                self.assertNotIn(forbidden, fields)

    def test_unauthenticated_requests_rejected(self):
        # Do NOT use context manager (skips lifespan so dev DB is never touched).
        client = TestClient(app, raise_server_exceptions=False)
        pid, did, jid = uuid4(), uuid4(), uuid4()
        self.assertEqual(
            client.post(
                f"/api/v1/projects/{pid}/documents",
                files={"file": ("test.pdf", VALID_PDF, "application/pdf")},
            ).status_code,
            401,
        )
        self.assertEqual(client.get(f"/api/v1/projects/{pid}/documents").status_code, 401)
        self.assertEqual(client.get(f"/api/v1/documents/{did}").status_code, 401)
        self.assertEqual(client.get(f"/api/v1/documents/{did}/versions").status_code, 401)
        self.assertEqual(client.get(f"/api/v1/documents/{did}/jobs/{jid}").status_code, 401)
        self.assertEqual(client.get(f"/api/v1/documents/{did}/boq").status_code, 401)


class TestDocumentAPIIntegrationPostgreSQL(unittest.IsolatedAsyncioTestCase):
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
        self.engine = create_async_engine(url, poolclass=NullPool)
        self.Session = async_sessionmaker(bind=self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.connect() as conn:
            actual = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            if actual != TEST_DB_NAME:
                raise RuntimeError(f"Refusing to run against {actual!r}; expected {TEST_DB_NAME!r}.")

        self.tmpdir = tempfile.TemporaryDirectory()
        self.upload_root = Path(self.tmpdir.name) / "uploads"
        self.upload_root.mkdir(parents=True, exist_ok=True)

        tag = uuid4().hex[:8]
        self.owner_a = User(id=uuid4(), google_id=f"p5a-oa-{tag}", email=f"p5a-oa-{tag}@example.test", full_name="Owner A", is_active=True, email_verified=True)
        self.eng_a = User(id=uuid4(), google_id=f"p5a-ea-{tag}", email=f"p5a-ea-{tag}@example.test", full_name="Eng A", is_active=True, email_verified=True)
        self.viewer_a = User(id=uuid4(), google_id=f"p5a-va-{tag}", email=f"p5a-va-{tag}@example.test", full_name="Viewer A", is_active=True, email_verified=True)
        self.owner_b = User(id=uuid4(), google_id=f"p5a-ob-{tag}", email=f"p5a-ob-{tag}@example.test", full_name="Owner B", is_active=True, email_verified=True)
        self.proj_a = Project(id=uuid4(), project_name=f"P5A-A-{tag}", owner_id=self.owner_a.id)
        self.proj_b = Project(id=uuid4(), project_name=f"P5A-B-{tag}", owner_id=self.owner_b.id)

        async with self.Session() as s:
            s.add_all([self.owner_a, self.eng_a, self.viewer_a, self.owner_b])
            await s.flush()
            s.add_all([self.proj_a, self.proj_b])
            await s.flush()
            s.add_all([
                ProjectMember(project_id=self.proj_a.id, user_id=self.eng_a.id, role=ProjectRole.ENGINEER),
                ProjectMember(project_id=self.proj_a.id, user_id=self.viewer_a.id, role=ProjectRole.VIEWER),
            ])
            await s.commit()

        self.active_user = self.owner_a
        self._orig_overrides = dict(app.dependency_overrides)

        async def _override_db():
            async with self.Session() as session:
                yield session

        async def _override_user():
            return self.active_user

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_current_user] = _override_user
        self._upload_patch = patch.object(doc_routes, "UPLOAD_DIR", self.upload_root)
        self._upload_patch.start()
        self.client = TestClient(app, raise_server_exceptions=False)

    async def asyncTearDown(self) -> None:
        # Mark queued jobs created by this test project terminal so other suites' FIFO claims stay clean.
        async with self.Session() as s:
            await s.execute(
                text(
                    "UPDATE document_processing_jobs "
                    "SET status = 'failed', error_code = 'TEST_CLEANUP', completed_at = now() "
                    "WHERE status = 'queued' AND project_id = ANY(:pids)"
                ),
                {"pids": [self.proj_a.id, self.proj_b.id]},
            )
            await s.commit()
        self._upload_patch.stop()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(self._orig_overrides)
        self.tmpdir.cleanup()
        await self.engine.dispose()

    def test_upload_validation_security_rbac_duplicate_idempotency_and_failure(self):
        pid_a = self.proj_a.id
        pid_b = self.proj_b.id

        # 1. Unauthorized project access: Viewer -> 403, Owner B on Project A -> 404
        self.active_user = self.viewer_a
        r_view = self.client.post(
            f"/api/v1/projects/{pid_a}/documents",
            files={"file": ("doc.pdf", VALID_PDF, "application/pdf")},
        )
        self.assertEqual(r_view.status_code, 403)

        self.active_user = self.owner_b
        r_cross = self.client.post(
            f"/api/v1/projects/{pid_a}/documents",
            files={"file": ("doc.pdf", VALID_PDF, "application/pdf")},
        )
        self.assertEqual(r_cross.status_code, 404)

        # 2. Path traversal attempts -> 400 (no files created)
        self.active_user = self.owner_a
        for bad_name in ("../../evil.pdf", "..\\evil.pdf", "sub/dir.pdf", "notes.txt"):
            r_bad = self.client.post(
                f"/api/v1/projects/{pid_a}/documents",
                files={"file": (bad_name, VALID_PDF, "application/pdf")},
            )
            self.assertEqual(r_bad.status_code, 400, f"Expected 400 for filename {bad_name!r}, got {r_bad.status_code}")

        # Direct unit check for raw null-byte filename (httpx sanitizes NUL in multipart headers)
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as ctx_nul:
            doc_routes._validate_and_normalize_filename("bad\x00.pdf")
        self.assertEqual(ctx_nul.exception.status_code, 400)

        # 3. Wrong MIME type -> 415
        r_mime = self.client.post(
            f"/api/v1/projects/{pid_a}/documents",
            files={"file": ("doc.pdf", VALID_PDF, "text/plain")},
        )
        self.assertEqual(r_mime.status_code, 415)

        # 4. Invalid PDF signature -> 400 (no staged/final files left)
        r_sig = self.client.post(
            f"/api/v1/projects/{pid_a}/documents",
            files={"file": ("fake.pdf", b"NOT_A_REAL_PDF_FILE", "application/pdf")},
        )
        self.assertEqual(r_sig.status_code, 400)
        self.assertEqual(list(self.upload_root.glob("*.pdf")), [])
        staging = self.upload_root / ".staging"
        if staging.exists():
            self.assertEqual(list(staging.glob("*")), [])

        # 5. Oversized file -> 413 (no staged/final files left)
        with patch.object(doc_routes, "MAX_DOCUMENT_UPLOAD_BYTES", 16):
            r_big = self.client.post(
                f"/api/v1/projects/{pid_a}/documents",
                files={"file": ("big.pdf", VALID_PDF + b"x" * 100, "application/pdf")},
            )
        self.assertEqual(r_big.status_code, 413)
        self.assertEqual(list(self.upload_root.glob("*.pdf")), [])

        # 6. Authenticated upload with idempotency key (engineer role) -> 202
        self.active_user = self.eng_a
        r_up = self.client.post(
            f"/api/v1/projects/{pid_a}/documents",
            data={"title": "Main BOQ", "category": "boq", "idempotency_key": "idem-1"},
            files={"file": ("main_boq.pdf", VALID_PDF, "application/pdf")},
        )
        self.assertEqual(r_up.status_code, 202, r_up.text)
        up1 = r_up.json()
        expected_sha = hashlib.sha256(VALID_PDF).hexdigest()
        self.assertEqual(up1["sha256"], expected_sha)
        self.assertEqual(up1["processing_status"], "pending")
        self.assertEqual(up1["job_status"], "queued")
        self.assertFalse(up1["duplicate_content_warning"])
        self.assertFalse(up1["idempotent_replay"])
        self.assertEqual(len(list(self.upload_root.glob("*.pdf"))), 1)

        # 7. Idempotency replay (same key, same content) -> 202, identical IDs, no extra file
        r_replay = self.client.post(
            f"/api/v1/projects/{pid_a}/documents",
            headers={"Idempotency-Key": "idem-1"},
            files={"file": ("main_boq.pdf", VALID_PDF, "application/pdf")},
        )
        self.assertEqual(r_replay.status_code, 202, r_replay.text)
        rep = r_replay.json()
        self.assertTrue(rep["idempotent_replay"])
        self.assertEqual(rep["document_id"], up1["document_id"])
        self.assertEqual(rep["version_id"], up1["version_id"])
        self.assertEqual(rep["job_id"], up1["job_id"])
        self.assertEqual(len(list(self.upload_root.glob("*.pdf"))), 1)

        # 8. Idempotency conflict (same key, different bytes) -> 409
        r_conf = self.client.post(
            f"/api/v1/projects/{pid_a}/documents",
            headers={"Idempotency-Key": "idem-1"},
            files={"file": ("other.pdf", VALID_PDF_2, "application/pdf")},
        )
        self.assertEqual(r_conf.status_code, 409)
        self.assertEqual(len(list(self.upload_root.glob("*.pdf"))), 1)

        # 9. Duplicate SHA-256 upload (new key) -> allowed with duplicate_content_warning=True
        r_dup = self.client.post(
            f"/api/v1/projects/{pid_a}/documents",
            data={"title": "Copy BOQ", "category": "boq", "idempotency_key": "idem-2"},
            files={"file": ("copy_boq.pdf", VALID_PDF, "application/pdf")},
        )
        self.assertEqual(r_dup.status_code, 202, r_dup.text)
        dup = r_dup.json()
        self.assertTrue(dup["duplicate_content_warning"])
        self.assertEqual(dup["existing_version_id"], up1["version_id"])
        self.assertNotEqual(dup["document_id"], up1["document_id"])
        self.assertEqual(len(list(self.upload_root.glob("*.pdf"))), 2)

        # 10. DB commit failure reconciliation -> 500 and promoted file removed cleanly
        with patch.object(AsyncSession, "commit", side_effect=RuntimeError("simulated DB failure")):
            r_fail = self.client.post(
                f"/api/v1/projects/{pid_a}/documents",
                data={"title": "Fail Doc"},
                files={"file": ("fail.pdf", VALID_PDF_2, "application/pdf")},
            )
        self.assertEqual(r_fail.status_code, 500)
        self.assertEqual(len(list(self.upload_root.glob("*.pdf"))), 2)  # no orphan file!

        # 11. Upload to Project B for cross-project isolation checks
        self.active_user = self.owner_b
        r_b = self.client.post(
            f"/api/v1/projects/{pid_b}/documents",
            data={"title": "Secret B", "category": "contract"},
            files={"file": ("b.pdf", VALID_PDF_2, "application/pdf")},
        )
        self.assertEqual(r_b.status_code, 202, r_b.text)
        up_b = r_b.json()

        # List pagination, filtering, and zero cross-project leakage
        self.active_user = self.viewer_a
        r_list = self.client.get(f"/api/v1/projects/{pid_a}/documents?limit=1&offset=0&category=boq&status=pending&is_archived=false")
        self.assertEqual(r_list.status_code, 200, r_list.text)
        ls1 = r_list.json()
        self.assertEqual(ls1["total"], 2)
        self.assertEqual(len(ls1["items"]), 1)
        self.assertEqual(ls1["items"][0]["project_id"], str(pid_a))
        r_list2 = self.client.get(f"/api/v1/projects/{pid_a}/documents?limit=1&offset=1&category=boq")
        self.assertEqual(r_list2.status_code, 200)
        self.assertNotEqual(r_list2.json()["items"][0]["id"], ls1["items"][0]["id"])

        # Cross-project retrieval rejection (404)
        self.assertEqual(self.client.get(f"/api/v1/documents/{up_b['document_id']}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/documents/{up_b['document_id']}/versions").status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/documents/{up_b['document_id']}/jobs/{up_b['job_id']}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/documents/{up_b['document_id']}/boq").status_code, 404)
        # Job belonging to another document under valid doc_id -> 404
        self.assertEqual(self.client.get(f"/api/v1/documents/{up1['document_id']}/jobs/{up_b['job_id']}").status_code, 404)

        # Missing BOQ extraction -> 404
        self.assertEqual(self.client.get(f"/api/v1/documents/{up1['document_id']}/boq").status_code, 404)

    async def test_details_versions_job_status_failed_extraction_and_boq_retrieval(self):
        # Seed a document with v1 (failed OCR_NO_READABLE_TEXT) and v2 (active READY BOQ with corrected+approved item)
        sha1 = hashlib.sha256(b"v1-empty").hexdigest()
        sha2 = hashlib.sha256(b"v2-boq").hexdigest()
        now = datetime.now(timezone.utc)

        async with self.Session() as s:
            pf1 = ProjectFile(
                id=uuid4(),
                project_id=self.proj_a.id,
                uploaded_by=self.owner_a.id,
                original_filename="scan_v1.pdf",
                stored_filename=f"{uuid4()}.pdf",
                file_type=ProjectFileType.DOCUMENT,
                file_format="pdf",
                mime_type="application/pdf",
                storage_path=f"/secret/internal/{uuid4()}.pdf",
                file_size=100,
            )
            pf2 = ProjectFile(
                id=uuid4(),
                project_id=self.proj_a.id,
                uploaded_by=self.owner_a.id,
                original_filename="boq_v2.pdf",
                stored_filename=f"{uuid4()}.pdf",
                file_type=ProjectFileType.DOCUMENT,
                file_format="pdf",
                mime_type="application/pdf",
                storage_path=f"/secret/internal/{uuid4()}.pdf",
                file_size=200,
            )
            doc = Document(
                id=uuid4(),
                project_id=self.proj_a.id,
                title="Bridge BOQ",
                category=DocumentCategory.BOQ,
                description="Main bridge BOQ",
                created_by=self.owner_a.id,
            )
            v1 = DocumentVersion(
                id=uuid4(),
                project_id=self.proj_a.id,
                document_id=doc.id,
                project_file_id=pf1.id,
                version_number=1,
                sha256=sha1,
                is_active=False,
                unit_count=1,
                processing_status=DocumentVersionStatus.FAILED,
                published_generation=1,
                metadata_json={"extraction_engine": "paddleocr", "extraction_status": "EMPTY_EXTRACTION", "outcome_code": "OCR_NO_READABLE_TEXT"},
                processed_at=now,
            )
            v2 = DocumentVersion(
                id=uuid4(),
                project_id=self.proj_a.id,
                document_id=doc.id,
                project_file_id=pf2.id,
                version_number=2,
                sha256=sha2,
                is_active=True,
                unit_count=1,
                processing_status=DocumentVersionStatus.READY,
                published_generation=1,
                metadata_json={"extraction_engine": "docling", "extraction_status": "SUCCESS", "outcome_code": "BOQ_EXTRACTED"},
                processed_at=now,
            )
            j1 = DocumentProcessingJob(
                id=uuid4(),
                project_id=self.proj_a.id,
                document_version_id=v1.id,
                generation=1,
                status=DocumentProcessingJobStatus.FAILED,
                attempts=3,
                max_attempts=3,
                error_code="SUBPROCESS_TIMEOUT",
                started_at=now,
                completed_at=now,
            )
            j2 = DocumentProcessingJob(
                id=uuid4(),
                project_id=self.proj_a.id,
                document_version_id=v2.id,
                generation=1,
                status=DocumentProcessingJobStatus.SUCCEEDED,
                attempts=1,
                max_attempts=3,
                started_at=now,
                completed_at=now,
            )
            ext2 = BOQExtraction(
                id=uuid4(),
                project_id=self.proj_a.id,
                document_id=doc.id,
                document_version_id=v2.id,
                processing_job_id=j2.id,
                extraction_generation=1,
                extraction_engine="docling",
                extraction_status="SUCCESS",
                outcome_code="BOQ_EXTRACTED",
                validation_json={
                    "quantity_rate_check": [{"item": "1.1", "valid": True}],
                    "subtotal_check": True,
                    "gst_check": True,
                    "grand_total_check": True,
                    "page_results": [{"page_number": 1, "status": "ok", "text_element_count": 5, "text_char_count": 120, "has_readable_content": True, "error": {"code": "NONE", "message": "/secret/path/leak"}}],
                    "warnings": [],
                },
                review_status=BOQReviewStatus.EXTRACTED,
            )
            item = BOQLineItem(
                id=uuid4(),
                extraction_id=ext2.id,
                project_id=self.proj_a.id,
                row_index=0,
                page_number=1,
                item_code="1.1",
                original_description="RCC Column M25",
                original_quantity="10.500000",
                original_rate="5000.0000",
                original_amount="52500.00",
                normalized_quantity=Decimal("10.500000"),
                normalized_rate=Decimal("5000.0000"),
                normalized_amount=Decimal("52500.00"),
                corrected_quantity=Decimal("11.000000"),
                provenance_json={"amount": {"source_page": 1, "bbox": [10, 20, 30, 40]}},
                review_status=BOQReviewStatus.UNDER_REVIEW,
            )
            summ = BOQSummary(
                id=uuid4(),
                extraction_id=ext2.id,
                project_id=self.proj_a.id,
                normalized_items_sum=Decimal("52500.00"),
                normalized_subtotal=Decimal("52500.00"),
                normalized_gst_rate_pct=Decimal("18.000"),
                normalized_gst_amount=Decimal("9450.00"),
                normalized_grand_total=Decimal("61950.00"),
                subtotal_valid=True,
                gst_valid=True,
                grand_total_valid=True,
                reconciliation_status=BOQReconciliationStatus.MATCHED,
                provenance_json={"grand_total": {"source_page": 1, "source_text": "Grand Total 61,950.00"}},
                review_status=BOQReviewStatus.EXTRACTED,
            )
            s.add_all([pf1, pf2, doc])
            await s.flush()
            s.add_all([v1, v2])
            await s.flush()
            s.add_all([j1, j2])
            await s.flush()
            v1.latest_job_id = j1.id
            v2.latest_job_id = j2.id
            s.add(ext2)
            await s.flush()
            s.add_all([item, summ])
            await s.commit()

            doc_id, v1_id, v2_id, j1_id, j2_id = doc.id, v1.id, v2.id, j1.id, j2.id

        self.active_user = self.viewer_a

        # Document details (safe metadata, no storage_path)
        r_det = self.client.get(f"/api/v1/documents/{doc_id}")
        self.assertEqual(r_det.status_code, 200, r_det.text)
        det = r_det.json()
        self.assertEqual(det["id"], str(doc_id))
        self.assertEqual(det["current_version"]["version_number"], 2)
        self.assertEqual(det["current_version"]["outcome_code"], "BOQ_EXTRACTED")
        self.assertEqual(det["current_version"]["published_generation"], 1)
        self.assertNotIn("/secret/internal", r_det.text)

        # Version history (newest first, includes failed v1)
        r_vers = self.client.get(f"/api/v1/documents/{doc_id}/versions")
        self.assertEqual(r_vers.status_code, 200)
        vers = r_vers.json()
        self.assertEqual([v["version_number"] for v in vers], [2, 1])
        self.assertEqual(vers[1]["processing_status"], "failed")
        self.assertEqual(vers[1]["outcome_code"], "OCR_NO_READABLE_TEXT")
        self.assertEqual(vers[1]["sha256"], sha1)

        # Failed job status + succeeded job status (sanitized page_summary, NO raw path leak!)
        r_j1 = self.client.get(f"/api/v1/documents/{doc_id}/jobs/{j1_id}")
        self.assertEqual(r_j1.status_code, 200)
        j1_data = r_j1.json()
        self.assertEqual(j1_data["status"], "failed")
        self.assertEqual(j1_data["attempts"], 3)
        self.assertEqual(j1_data["error_code"], "SUBPROCESS_TIMEOUT")

        r_j2 = self.client.get(f"/api/v1/documents/{doc_id}/jobs/{j2_id}")
        self.assertEqual(r_j2.status_code, 200)
        j2_data = r_j2.json()
        self.assertEqual(j2_data["status"], "succeeded")
        self.assertEqual(j2_data["page_summary"][0]["text_element_count"], 5)
        self.assertNotIn("/secret/path/leak", r_j2.text)

        # BOQ retrieval (exact Decimal strings, separate original/corrected/approved, eligibility flag)
        r_boq = self.client.get(f"/api/v1/documents/{doc_id}/boq")
        self.assertEqual(r_boq.status_code, 200, r_boq.text)
        boq = r_boq.json()
        self.assertEqual(boq["extraction"]["outcome_code"], "BOQ_EXTRACTED")
        self.assertEqual(boq["extraction"]["review_status"], "extracted")
        self.assertFalse(boq["extraction"]["is_eligible_for_downstream"])
        self.assertEqual(len(boq["items"]), 1)
        it0 = boq["items"][0]
        self.assertEqual(it0["original"]["normalized_quantity"], "10.500000")
        self.assertEqual(it0["corrected"]["quantity"], "11.000000")
        self.assertIsNone(it0["approved"]["quantity"])
        self.assertEqual(it0["provenance"]["amount"]["bbox"], [10, 20, 30, 40])
        self.assertFalse(it0["is_eligible_for_downstream"])
        self.assertEqual(boq["summary"]["normalized_grand_total"], "61950.00")
        self.assertEqual(boq["summary"]["reconciliation_status"], "matched")
        self.assertNotIn("/secret/path/leak", r_boq.text)

        # Requesting BOQ on failed v1 (no extraction) -> 404
        self.assertEqual(self.client.get(f"/api/v1/documents/{doc_id}/boq?version_id={v1_id}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
