from datetime import datetime, timedelta, timezone
import os
import unittest
import warnings
from uuid import uuid4

from backend.models.document import (
    Document,
    DocumentCategory,
    DocumentExtractionMethod,
    DocumentPage,
    DocumentProcessingJob,
    DocumentProcessingJobStatus,
    DocumentUnitType,
    DocumentVersion,
    DocumentVersionStatus,
    validate_document_job_transition,
)


class TestDocumentModelMetadata(unittest.TestCase):
    def test_tables_enums_and_constraints_registered(self):
        self.assertEqual(Document.__tablename__, "documents")
        self.assertEqual(DocumentVersion.__tablename__, "document_versions")
        self.assertEqual(DocumentProcessingJob.__tablename__, "document_processing_jobs")
        self.assertEqual(DocumentPage.__tablename__, "document_pages")

        dv_cons = {c.name for c in DocumentVersion.__table__.constraints}
        self.assertIn("fk_document_versions_document_project", dv_cons)
        self.assertIn("fk_document_versions_file_project", dv_cons)
        self.assertIn("fk_document_versions_latest_job_same_version", dv_cons)
        self.assertIn("ck_document_versions_sha256_hex64", dv_cons)
        self.assertIn("ck_document_versions_published_generation_non_negative", dv_cons)

        dpj_cons = {c.name for c in DocumentProcessingJob.__table__.constraints}
        self.assertIn("uq_document_processing_jobs_id_version", dpj_cons)
        self.assertIn("uq_document_processing_jobs_version_generation", dpj_cons)
        self.assertIn("fk_document_processing_jobs_version_project", dpj_cons)

        dp_idx = {i.name for i in DocumentPage.__table__.indexes}
        self.assertIn("ix_document_pages_search_tsv", dp_idx)

    def test_job_state_machine_transitions(self):
        now = datetime.now(timezone.utc)
        job = DocumentProcessingJob(
            id=uuid4(),
            project_id=uuid4(),
            document_version_id=uuid4(),
            generation=1,
            status=DocumentProcessingJobStatus.QUEUED,
            attempts=0,
            max_attempts=2,
        )
        job.transition_to(
            DocumentProcessingJobStatus.PROCESSING,
            worker_id="doc-w1",
            lease_expires_at=now + timedelta(seconds=60),
            at=now,
        )
        self.assertEqual(job.attempts, 1)
        self.assertEqual(job.status, DocumentProcessingJobStatus.PROCESSING)

        job.transition_to(DocumentProcessingJobStatus.QUEUED, error_code="TRANSIENT", at=now)
        self.assertIsNone(job.worker_id)

        job.transition_to(
            DocumentProcessingJobStatus.PROCESSING,
            worker_id="doc-w2",
            lease_expires_at=now + timedelta(seconds=60),
            at=now,
        )
        self.assertEqual(job.attempts, 2)

        with self.assertRaises(ValueError):
            validate_document_job_transition(
                DocumentProcessingJobStatus.PROCESSING,
                DocumentProcessingJobStatus.QUEUED,
                attempts=2,
                max_attempts=2,
            )

        job.transition_to(DocumentProcessingJobStatus.SUCCEEDED, at=now)
        self.assertEqual(job.status, DocumentProcessingJobStatus.SUCCEEDED)
        with self.assertRaises(ValueError):
            job.transition_to(DocumentProcessingJobStatus.FAILED, error_code="LATE", at=now)


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires dedicated TEST_DATABASE_URL pointing to sitesyncai_concurrency_test.",
)
class TestDocumentPostgreSQLIntegration(unittest.IsolatedAsyncioTestCase):
    async def _create_verified_engine(self):
        from sqlalchemy import text
        from sqlalchemy.engine import make_url
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        url = make_url(os.environ["TEST_DATABASE_URL"].strip())
        if url.get_backend_name() != "postgresql":
            self.fail("TEST_DATABASE_URL must be PostgreSQL.")
        if (url.database or "").strip().lower() != "sitesyncai_concurrency_test":
            self.fail("TEST_DATABASE_URL must target sitesyncai_concurrency_test.")

        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                db_name = (await conn.execute(text("SELECT current_database()"))).scalar_one()
                if str(db_name).strip().lower() != "sitesyncai_concurrency_test":
                    self.fail(f"Refusing to run against database {db_name!r}.")
        except BaseException:
            await engine.dispose()
            raise
        return engine, async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def test_constraints_generation_fencing_fts_and_restrict(self):
        from sqlalchemy import delete, func, select, text
        from sqlalchemy.exc import IntegrityError

        from backend.models.project import Project
        from backend.models.project_file import ProjectFile, ProjectFileType
        from backend.models.user import User

        engine = None
        sf = None
        user_id = None
        proj_ids: list = []
        file_ids: list = []
        doc_ids: list = []
        ver_ids: list = []
        job_ids: list = []
        try:
            engine, sf = await self._create_verified_engine()
            tag = uuid4().hex[:10]
            now = datetime.now(timezone.utc)
            user_id = uuid4()
            proj_a_id, proj_b_id = uuid4(), uuid4()
            file_a1_id, file_b1_id = uuid4(), uuid4()
            doc_a1_id, doc_a2_id = uuid4(), uuid4()
            ver_a1_id, ver_a2_id, ver_a2_doc2_id = uuid4(), uuid4(), uuid4()
            job_g1_id, job_g2_id, job_other_ver_id = uuid4(), uuid4(), uuid4()
            proj_ids = [proj_a_id, proj_b_id]
            file_ids = [file_a1_id, file_b1_id]
            doc_ids = [doc_a1_id, doc_a2_id]
            ver_ids = [ver_a1_id, ver_a2_id, ver_a2_doc2_id]
            job_ids = [job_g1_id, job_g2_id, job_other_ver_id]
            shared_sha = "a" * 64

            async with sf() as s:
                s.add(User(id=user_id, google_id=f"doc-{tag}", email=f"doc-{tag}@example.test", full_name="Doc Test", is_active=True, email_verified=True))
                await s.flush()
                s.add_all([
                    Project(id=proj_a_id, project_name=f"DA-{tag}", owner_id=user_id),
                    Project(id=proj_b_id, project_name=f"DB-{tag}", owner_id=user_id),
                ])
                await s.flush()
                s.add_all([
                    ProjectFile(id=file_a1_id, project_id=proj_a_id, uploaded_by=user_id, original_filename="boq.pdf", stored_filename=f"{file_a1_id}.pdf", file_type=ProjectFileType.REPORT, file_format="pdf", mime_type="application/pdf", storage_path=f"/nonexistent/{file_a1_id}.pdf", file_size=123),
                    ProjectFile(id=file_b1_id, project_id=proj_b_id, uploaded_by=user_id, original_filename="other.pdf", stored_filename=f"{file_b1_id}.pdf", file_type=ProjectFileType.REPORT, file_format="pdf", mime_type="application/pdf", storage_path=f"/nonexistent/{file_b1_id}.pdf", file_size=456),
                    Document(id=doc_a1_id, project_id=proj_a_id, title="Foundation Spec", category=DocumentCategory.SPECIFICATION, created_by=user_id),
                    Document(id=doc_a2_id, project_id=proj_a_id, title="BOQ Register", category=DocumentCategory.BOQ, created_by=user_id),
                ])
                await s.flush()
                # Identical SHA-256 allowed on new revision of same doc AND on different doc in same project
                s.add_all([
                    DocumentVersion(id=ver_a1_id, project_id=proj_a_id, document_id=doc_a1_id, project_file_id=file_a1_id, version_number=1, sha256=shared_sha, is_active=False),
                    DocumentVersion(id=ver_a2_id, project_id=proj_a_id, document_id=doc_a1_id, project_file_id=file_a1_id, version_number=2, sha256=shared_sha, is_active=True),
                    DocumentVersion(id=ver_a2_doc2_id, project_id=proj_a_id, document_id=doc_a2_id, project_file_id=file_a1_id, version_number=1, sha256=shared_sha, is_active=True),
                ])
                await s.flush()
                s.add_all([
                    DocumentProcessingJob(id=job_g1_id, project_id=proj_a_id, document_version_id=ver_a2_id, generation=1, idempotency_key=f"ik-{tag}", status=DocumentProcessingJobStatus.PROCESSING, attempts=1, worker_id="w1", lease_expires_at=now + timedelta(minutes=5)),
                    DocumentProcessingJob(id=job_g2_id, project_id=proj_a_id, document_version_id=ver_a2_id, generation=2, status=DocumentProcessingJobStatus.SUCCEEDED, attempts=1, completed_at=now),
                    DocumentProcessingJob(id=job_other_ver_id, project_id=proj_a_id, document_version_id=ver_a1_id, generation=1, status=DocumentProcessingJobStatus.SUCCEEDED, attempts=1, completed_at=now),
                ])
                await s.flush()
                # Generalized content units + PG simple FTS
                s.add_all([
                    DocumentPage(
                        id=uuid4(),
                        document_version_id=ver_a2_id,
                        unit_type=DocumentUnitType.PDF_PAGE,
                        unit_index=1,
                        unit_label="Page 1 - Concrete Grade Specifications",
                        raw_text="Use M25 RCC with Fe500 steel reinforcement per IS456. Ref BOQ-2026-01. Material descriptions: OPC 53 grade cement.",
                        extraction_method=DocumentExtractionMethod.DIGITAL_TEXT,
                        extraction_confidence=0.99,
                    ),
                    DocumentPage(
                        id=uuid4(),
                        document_version_id=ver_a2_id,
                        unit_type=DocumentUnitType.SPREADSHEET_SHEET,
                        unit_index=1,
                        unit_label="BOQ - Concrete",
                        raw_text="Column concrete M25 cum 42.5",
                        extraction_method=DocumentExtractionMethod.SPREADSHEET,
                        metadata_json={"sheet_name": "BOQ - Concrete", "row_start": 1, "row_end": 50, "column_count": 6},
                    ),
                    DocumentPage(
                        id=uuid4(),
                        document_version_id=ver_a2_id,
                        unit_type=DocumentUnitType.DOCX_SECTION,
                        unit_index=1,
                        unit_label="Section 2.4",
                        raw_text="Waterproofing method statement",
                        extraction_method=DocumentExtractionMethod.DOCX,
                    ),
                ])
                await s.commit()

            # 1. Cross-project ProjectFile rejected on DocumentVersion
            async with sf() as s:
                s.add(DocumentVersion(id=uuid4(), project_id=proj_a_id, document_id=doc_a1_id, project_file_id=file_b1_id, version_number=3, sha256="b" * 64))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 2. Cross-project DocumentVersion rejected on DocumentProcessingJob
            async with sf() as s:
                s.add(DocumentProcessingJob(id=uuid4(), project_id=proj_b_id, document_version_id=ver_a2_id, generation=3))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 3. Invalid SHA-256 rejected
            async with sf() as s:
                s.add(DocumentVersion(id=uuid4(), project_id=proj_a_id, document_id=doc_a1_id, project_file_id=file_a1_id, version_number=4, sha256="UPPER" * 10))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 4. Duplicate version_number and duplicate active version rejected
            for kwargs in (
                dict(id=uuid4(), project_id=proj_a_id, document_id=doc_a1_id, project_file_id=file_a1_id, version_number=2, sha256="c" * 64, is_active=False),
                dict(id=uuid4(), project_id=proj_a_id, document_id=doc_a1_id, project_file_id=file_a1_id, version_number=5, sha256="c" * 64, is_active=True),
            ):
                async with sf() as s:
                    s.add(DocumentVersion(**kwargs))
                    with self.assertRaises(IntegrityError):
                        await s.commit()
                    await s.rollback()

            # 5. Soft archival CHECK: is_archived=True requires archived_at IS NOT NULL
            async with sf() as s:
                s.add(Document(id=uuid4(), project_id=proj_a_id, title="Bad Arch", is_archived=True, archived_at=None))
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 6. Circular latest_job_id FK rejects job from another version; accepts same-version job
            async with sf() as s:
                ver = await s.get(DocumentVersion, ver_a2_id)
                ver.latest_job_id = job_other_ver_id
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            async with sf() as s:
                ver = await s.get(DocumentVersion, ver_a2_id)
                ver.latest_job_id = job_g2_id
                ver.published_generation = 2
                ver.processing_status = DocumentVersionStatus.READY
                await s.commit()

            # 7. Duplicate generation and duplicate idempotency_key rejected
            for kwargs in (
                dict(id=uuid4(), project_id=proj_a_id, document_version_id=ver_a2_id, generation=2),
                dict(id=uuid4(), project_id=proj_a_id, document_version_id=ver_a2_id, generation=3, idempotency_key=f"ik-{tag}"),
            ):
                async with sf() as s:
                    s.add(DocumentProcessingJob(**kwargs))
                    with self.assertRaises(IntegrityError):
                        await s.commit()
                    await s.rollback()

            # 8. Stale generation fencing check (gen 1 <= published_generation 2 -> refused)
            async with sf() as s:
                stale_ok = (
                    await s.execute(
                        select(DocumentProcessingJob.id)
                        .join(DocumentVersion, DocumentVersion.id == DocumentProcessingJob.document_version_id)
                        .where(
                            DocumentProcessingJob.id == job_g1_id,
                            DocumentProcessingJob.generation > DocumentVersion.published_generation,
                        )
                    )
                ).scalar_one_or_none()
                self.assertIsNone(stale_ok)

            # 9. Duplicate (document_version_id, unit_type, unit_index) rejected
            async with sf() as s:
                s.add(
                    DocumentPage(
                        id=uuid4(),
                        document_version_id=ver_a2_id,
                        unit_type=DocumentUnitType.PDF_PAGE,
                        unit_index=1,
                        extraction_method=DocumentExtractionMethod.DIGITAL_TEXT,
                    )
                )
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # 10. PostgreSQL simple FTS queries on representative construction tokens
            async with sf() as s:
                for q in ("m25", "fe500", "is456", "rcc", "boq-2026-01", "concrete & grade & specifications", "material & descriptions"):
                    hits = (
                        await s.execute(
                            select(DocumentPage.unit_label).where(
                                DocumentPage.document_version_id == ver_a2_id,
                                DocumentPage.search_tsv.op("@@")(func.plainto_tsquery("simple", q) if "&" not in q else func.to_tsquery("simple", q)),
                            )
                        )
                    ).scalars().all()
                    self.assertGreaterEqual(len(hits), 1, f"FTS simple query returned 0 hits for {q!r}")

                tok = (await s.execute(text("SELECT to_tsvector('simple', 'BOQ-2026-01 M25 Fe500 IS456 RCC')::text"))).scalar_one()
                print(f"\n[FTS simple tokens] {tok}")

            # 11. ON DELETE RESTRICT protects document history
            for stmt in (
                delete(Project).where(Project.id == proj_a_id),
                delete(Document).where(Document.id == doc_a1_id),
                delete(ProjectFile).where(ProjectFile.id == file_a1_id),
                delete(DocumentVersion).where(DocumentVersion.id == ver_a2_id),
            ):
                async with sf() as s:
                    with self.assertRaises(IntegrityError):
                        await s.execute(stmt)
                        await s.commit()
                    await s.rollback()
        finally:
            if sf is not None and user_id is not None:
                try:
                    async with sf() as s:
                        # Clean up only rows created by this test run in FK-safe order.
                        await s.execute(
                            delete(DocumentPage).where(DocumentPage.document_version_id.in_(ver_ids))
                        )
                        await s.execute(
                            text("UPDATE document_versions SET latest_job_id = NULL WHERE id = ANY(:ids)"),
                            {"ids": ver_ids},
                        )
                        await s.execute(
                            delete(DocumentProcessingJob).where(DocumentProcessingJob.id.in_(job_ids))
                        )
                        await s.execute(
                            delete(DocumentVersion).where(DocumentVersion.id.in_(ver_ids))
                        )
                        await s.execute(delete(Document).where(Document.id.in_(doc_ids)))
                        await s.execute(delete(ProjectFile).where(ProjectFile.id.in_(file_ids)))
                        await s.execute(delete(Project).where(Project.id.in_(proj_ids)))
                        await s.execute(delete(User).where(User.id == user_id))
                        await s.commit()
                except Exception as cleanup_exc:
                    warnings.warn(f"TestDocumentPostgreSQLIntegration cleanup failed: {cleanup_exc}")
            if engine is not None:
                await engine.dispose()


if __name__ == "__main__":
    unittest.main()
