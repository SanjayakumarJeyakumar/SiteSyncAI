"""Phase 4.1 PostgreSQL integration tests for project_file_type='document' and BOQ approval invariants.

Targets EXCLUSIVELY ``sitesyncai_concurrency_test`` — refuses to run against ``sitesyncai``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import sys
import unittest
from uuid import uuid4

from sqlalchemy import URL, delete, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.database.connection import DB_HOST, DB_PASSWORD, DB_PORT, DB_USER
from backend.models.boq import (
    BOQExtraction,
    BOQLineItem,
    BOQReconciliationStatus,
    BOQReviewEvent,
    BOQReviewEventType,
    BOQReviewStatus,
    BOQSummary,
)
from backend.models.document import (
    Document,
    DocumentCategory,
    DocumentProcessingJob,
    DocumentProcessingJobStatus,
    DocumentVersion,
)
from backend.models.project import Project
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.project_member import ProjectMember, ProjectRole
from backend.models.user import User
from backend.services.boq_review_service import (
    BOQApprovalValidationError,
    BOQStateTransitionError,
    BOQUnauthorizedError,
    approve_boq_extraction,
    approve_boq_line_item,
    approve_boq_summary,
    start_extraction_review,
)

TEST_DB_NAME = "sitesyncai_concurrency_test"

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


class TestPhase41Integrity(unittest.IsolatedAsyncioTestCase):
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
        self.ac_engine = create_async_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        self.Session = async_sessionmaker(bind=self.engine, expire_on_commit=False)
        async with self.engine.connect() as conn:
            actual = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            if actual != TEST_DB_NAME:
                raise RuntimeError(f"Refusing to run against {actual!r}; expected {TEST_DB_NAME!r}.")

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()
        await self.ac_engine.dispose()

    async def _seed_boq(self, *, label: str, item_count: int = 2, with_summary: bool = True):
        tag = uuid4().hex[:8]
        owner = User(id=uuid4(), google_id=f"p41-own-{label}-{tag}", email=f"p41-own-{label}-{tag}@example.test", full_name="Owner", is_active=True, email_verified=True)
        eng_user = User(id=uuid4(), google_id=f"p41-eng-{label}-{tag}", email=f"p41-eng-{label}-{tag}@example.test", full_name="Engineer", is_active=True, email_verified=True)
        viewer = User(id=uuid4(), google_id=f"p41-view-{label}-{tag}", email=f"p41-view-{label}-{tag}@example.test", full_name="Viewer", is_active=True, email_verified=True)
        outsider = User(id=uuid4(), google_id=f"p41-out-{label}-{tag}", email=f"p41-out-{label}-{tag}@example.test", full_name="Outsider", is_active=True, email_verified=True)

        proj = Project(id=uuid4(), project_name=f"P41-{label}-{tag}", owner_id=owner.id)
        pf = ProjectFile(
            id=uuid4(),
            project_id=proj.id,
            uploaded_by=owner.id,
            original_filename="boq_doc.pdf",
            stored_filename=f"{uuid4()}.pdf",
            file_type=ProjectFileType.DOCUMENT,
            file_format="pdf",
            mime_type="application/pdf",
            storage_path=f"/nonexistent/{uuid4()}.pdf",
            file_size=512,
        )
        doc = Document(id=uuid4(), project_id=proj.id, title=f"P41 BOQ {label}", category=DocumentCategory.BOQ, created_by=owner.id)
        ver = DocumentVersion(
            id=uuid4(),
            project_id=proj.id,
            document_id=doc.id,
            project_file_id=pf.id,
            version_number=1,
            sha256=hashlib.sha256(f"{label}-{tag}".encode()).hexdigest(),
            is_active=True,
        )
        job = DocumentProcessingJob(
            id=uuid4(),
            project_id=proj.id,
            document_version_id=ver.id,
            generation=1,
            status=DocumentProcessingJobStatus.SUCCEEDED,
            attempts=1,
            completed_at=datetime.now(timezone.utc),
        )
        ext = BOQExtraction(
            id=uuid4(),
            project_id=proj.id,
            document_id=doc.id,
            document_version_id=ver.id,
            processing_job_id=job.id,
            extraction_generation=1,
            extraction_engine="docling",
            extraction_status="SUCCESS",
            outcome_code="BOQ_EXTRACTED",
            review_status=BOQReviewStatus.EXTRACTED,
        )
        items = [
            BOQLineItem(
                id=uuid4(),
                extraction_id=ext.id,
                project_id=proj.id,
                row_index=i,
                page_number=1,
                item_code=f"1.{i+1}",
                original_description=f"Item {i+1}",
                normalized_quantity=Decimal("10.000000"),
                normalized_rate=Decimal("100.0000"),
                normalized_amount=Decimal("1000.00"),
                review_status=BOQReviewStatus.EXTRACTED,
            )
            for i in range(item_count)
        ]
        summary = (
            BOQSummary(
                id=uuid4(),
                extraction_id=ext.id,
                project_id=proj.id,
                normalized_items_sum=Decimal(str(item_count * 1000)) + Decimal("0.00"),
                normalized_subtotal=Decimal(str(item_count * 1000)) + Decimal("0.00"),
                reconciliation_status=BOQReconciliationStatus.INCOMPLETE,
                review_status=BOQReviewStatus.EXTRACTED,
            )
            if with_summary
            else None
        )

        async with self.Session() as s:
            s.add_all([owner, eng_user, viewer, outsider])
            await s.flush()
            s.add(proj)
            await s.flush()
            s.add_all([
                ProjectMember(project_id=proj.id, user_id=eng_user.id, role=ProjectRole.ENGINEER),
                ProjectMember(project_id=proj.id, user_id=viewer.id, role=ProjectRole.VIEWER),
                pf,
                doc,
            ])
            await s.flush()
            s.add(ver)
            await s.flush()
            s.add(job)
            await s.flush()
            s.add(ext)
            await s.flush()
            s.add_all(items)
            if summary is not None:
                s.add(summary)
            await s.commit()

        return {
            "owner": owner,
            "engineer": eng_user,
            "viewer": viewer,
            "outsider": outsider,
            "project": proj,
            "project_file": pf,
            "extraction": ext,
            "items": items,
            "summary": summary,
        }

    async def test_01_document_enum_insert_retrieve_and_idempotency(self):
        # Verify PostgreSQL enum contains 'document'
        async with self.engine.connect() as conn:
            vals = (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'project_file_type' "
                        "ORDER BY enumsortorder"
                    )
                )
            ).scalars().all()
        self.assertIn("document", vals)
        self.assertEqual(vals.count("document"), 1)

        # Idempotent re-execution of ALTER TYPE ... ADD VALUE IF NOT EXISTS
        async with self.ac_engine.connect() as conn:
            await conn.execute(text("ALTER TYPE project_file_type ADD VALUE IF NOT EXISTS 'document'"))
            vals_after = (
                await conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE pg_type.typname = 'project_file_type' "
                        "ORDER BY enumsortorder"
                    )
                )
            ).scalars().all()
        self.assertEqual(vals_after.count("document"), 1)

        # Insert & retrieve a ProjectFile with ProjectFileType.DOCUMENT
        tag = uuid4().hex[:8]
        uid, pid, fid = uuid4(), uuid4(), uuid4()
        async with self.Session() as s:
            s.add(User(id=uid, google_id=f"p41-doc-{tag}", email=f"p41-doc-{tag}@example.test", full_name="Doc Enum", is_active=True, email_verified=True))
            await s.flush()
            s.add(Project(id=pid, project_name=f"P41-ENUM-{tag}", owner_id=uid))
            await s.flush()
            s.add(
                ProjectFile(
                    id=fid,
                    project_id=pid,
                    uploaded_by=uid,
                    original_filename="spec.pdf",
                    stored_filename=f"{fid}.pdf",
                    file_type=ProjectFileType.DOCUMENT,
                    file_format="pdf",
                    mime_type="application/pdf",
                    storage_path=f"/nonexistent/{fid}.pdf",
                    file_size=123,
                )
            )
            await s.commit()

        try:
            async with self.Session() as s:
                pf = await s.get(ProjectFile, fid)
                self.assertIsNotNone(pf)
                self.assertEqual(pf.file_type, ProjectFileType.DOCUMENT)
                raw = (await s.execute(text("SELECT file_type::text FROM project_files WHERE id = :fid"), {"fid": fid})).scalar_one()
                self.assertEqual(raw, "document")
        finally:
            async with self.Session() as s:
                await s.execute(delete(ProjectFile).where(ProjectFile.id == fid))
                await s.execute(delete(Project).where(Project.id == pid))
                await s.execute(delete(User).where(User.id == uid))
                await s.commit()

    async def test_02_approval_happy_path_all_items_and_summary_approved(self):
        fx = await self._seed_boq(label="ok", item_count=2, with_summary=True)
        pid, eid, eng_id = fx["project"].id, fx["extraction"].id, fx["engineer"].id

        async with self.Session() as s:
            await start_extraction_review(s, project_id=pid, extraction_id=eid, reviewer_id=eng_id)
            for it in fx["items"]:
                await s.execute(
                    update(BOQLineItem).where(BOQLineItem.id == it.id).values(review_status=BOQReviewStatus.UNDER_REVIEW)
                )
            await s.execute(
                update(BOQSummary).where(BOQSummary.extraction_id == eid).values(review_status=BOQReviewStatus.UNDER_REVIEW)
            )
            await s.commit()

        for it in fx["items"]:
            async with self.Session() as s:
                await approve_boq_line_item(s, project_id=pid, extraction_id=eid, line_item_id=it.id, reviewer_id=eng_id)
        async with self.Session() as s:
            await approve_boq_summary(s, project_id=pid, extraction_id=eid, reviewer_id=eng_id)
        async with self.Session() as s:
            ext = await approve_boq_extraction(s, project_id=pid, extraction_id=eid, reviewer_id=eng_id, comment="Verified")
            self.assertEqual(ext.review_status, BOQReviewStatus.APPROVED)
            self.assertTrue(ext.is_eligible_for_downstream)
            self.assertEqual(ext.approved_by, eng_id)

        async with self.Session() as s:
            evs = (
                await s.execute(
                    select(BOQReviewEvent.event_type)
                    .where(BOQReviewEvent.extraction_id == eid)
                    .order_by(BOQReviewEvent.created_at)
                )
            ).scalars().all()
            self.assertEqual(evs.count(BOQReviewEventType.EXTRACTION_APPROVED), 1)
            self.assertEqual(evs.count(BOQReviewEventType.ITEM_APPROVED), 2)

    async def test_03_rejects_unreviewed_rejected_item_and_unapproved_summary(self):
        # Case A: one unreviewed line item (service + direct SQL trigger + rollback check)
        fx_a = await self._seed_boq(label="unrev", item_count=2, with_summary=False)
        pid, eid, owner_id = fx_a["project"].id, fx_a["extraction"].id, fx_a["owner"].id
        async with self.Session() as s:
            await start_extraction_review(s, project_id=pid, extraction_id=eid, reviewer_id=owner_id)
            await s.execute(update(BOQLineItem).where(BOQLineItem.id == fx_a["items"][0].id).values(review_status=BOQReviewStatus.UNDER_REVIEW))
            await s.commit()
        async with self.Session() as s:
            await approve_boq_line_item(s, project_id=pid, extraction_id=eid, line_item_id=fx_a["items"][0].id, reviewer_id=owner_id)

        async with self.Session() as s:
            with self.assertRaises(BOQApprovalValidationError):
                await approve_boq_extraction(s, project_id=pid, extraction_id=eid, reviewer_id=owner_id)
        # Direct SQL UPDATE must also be rejected by trigger
        async with self.Session() as s:
            with self.assertRaises(DBAPIError):
                await s.execute(
                    update(BOQExtraction)
                    .where(BOQExtraction.id == eid)
                    .values(review_status=BOQReviewStatus.APPROVED, approved_by=owner_id, approved_at=datetime.now(timezone.utc))
                )
                await s.commit()
            await s.rollback()
        # Verify transaction rollback left extraction untouched with zero EXTRACTION_APPROVED events
        async with self.Session() as s:
            ext_chk = await s.get(BOQExtraction, eid)
            self.assertEqual(ext_chk.review_status, BOQReviewStatus.UNDER_REVIEW)
            self.assertIsNone(ext_chk.approved_by)
            appr_evs = (
                await s.execute(
                    select(BOQReviewEvent)
                    .where(BOQReviewEvent.extraction_id == eid, BOQReviewEvent.event_type == BOQReviewEventType.EXTRACTION_APPROVED)
                )
            ).scalars().all()
            self.assertEqual(len(appr_evs), 0)

        # Case B: one rejected line item (service + direct SQL trigger)
        fx_b = await self._seed_boq(label="rejitem", item_count=2, with_summary=False)
        pid_b, eid_b, owner_b = fx_b["project"].id, fx_b["extraction"].id, fx_b["owner"].id
        now = datetime.now(timezone.utc)
        async with self.Session() as s:
            await start_extraction_review(s, project_id=pid_b, extraction_id=eid_b, reviewer_id=owner_b)
            for it in fx_b["items"]:
                await s.execute(update(BOQLineItem).where(BOQLineItem.id == it.id).values(review_status=BOQReviewStatus.UNDER_REVIEW))
            await s.commit()
        async with self.Session() as s:
            await approve_boq_line_item(s, project_id=pid_b, extraction_id=eid_b, line_item_id=fx_b["items"][0].id, reviewer_id=owner_b)
            await s.execute(
                update(BOQLineItem)
                .where(BOQLineItem.id == fx_b["items"][1].id)
                .values(review_status=BOQReviewStatus.REJECTED, reviewed_by=owner_b, reviewed_at=now)
            )
            await s.commit()
        async with self.Session() as s:
            with self.assertRaises(BOQApprovalValidationError):
                await approve_boq_extraction(s, project_id=pid_b, extraction_id=eid_b, reviewer_id=owner_b)
        async with self.Session() as s:
            with self.assertRaises(DBAPIError):
                await s.execute(
                    update(BOQExtraction)
                    .where(BOQExtraction.id == eid_b)
                    .values(review_status=BOQReviewStatus.APPROVED, approved_by=owner_b, approved_at=now)
                )
                await s.commit()
            await s.rollback()

        # Case C: all items approved, but summary unapproved (service + direct SQL trigger)
        fx_c = await self._seed_boq(label="unappsum", item_count=1, with_summary=True)
        pid_c, eid_c, owner_c = fx_c["project"].id, fx_c["extraction"].id, fx_c["owner"].id
        async with self.Session() as s:
            await start_extraction_review(s, project_id=pid_c, extraction_id=eid_c, reviewer_id=owner_c)
            await s.execute(update(BOQLineItem).where(BOQLineItem.id == fx_c["items"][0].id).values(review_status=BOQReviewStatus.UNDER_REVIEW))
            await s.commit()
        async with self.Session() as s:
            await approve_boq_line_item(s, project_id=pid_c, extraction_id=eid_c, line_item_id=fx_c["items"][0].id, reviewer_id=owner_c)
        async with self.Session() as s:
            with self.assertRaises(BOQApprovalValidationError):
                await approve_boq_extraction(s, project_id=pid_c, extraction_id=eid_c, reviewer_id=owner_c)
        async with self.Session() as s:
            with self.assertRaises(DBAPIError):
                await s.execute(
                    update(BOQExtraction)
                    .where(BOQExtraction.id == eid_c)
                    .values(review_status=BOQReviewStatus.APPROVED, approved_by=owner_c, approved_at=datetime.now(timezone.utc))
                )
                await s.commit()
            await s.rollback()

    async def test_04_unauthorized_reviewer_blocked_by_service_and_trigger(self):
        fx = await self._seed_boq(label="auth", item_count=0, with_summary=False)
        pid, eid = fx["project"].id, fx["extraction"].id
        owner_id, viewer_id, outsider_id = fx["owner"].id, fx["viewer"].id, fx["outsider"].id
        async with self.Session() as s:
            await start_extraction_review(s, project_id=pid, extraction_id=eid, reviewer_id=owner_id)

        for bad_uid in (viewer_id, outsider_id):
            async with self.Session() as s:
                with self.assertRaises(BOQUnauthorizedError):
                    await approve_boq_extraction(s, project_id=pid, extraction_id=eid, reviewer_id=bad_uid)
            async with self.Session() as s:
                with self.assertRaises(DBAPIError):
                    await s.execute(
                        update(BOQExtraction)
                        .where(BOQExtraction.id == eid)
                        .values(review_status=BOQReviewStatus.APPROVED, approved_by=bad_uid, approved_at=datetime.now(timezone.utc))
                    )
                    await s.commit()
                await s.rollback()

    async def test_05_concurrent_approval_attempts_only_one_succeeds(self):
        fx = await self._seed_boq(label="conc", item_count=1, with_summary=True)
        pid, eid = fx["project"].id, fx["extraction"].id
        owner_id, eng_id = fx["owner"].id, fx["engineer"].id
        async with self.Session() as s:
            await start_extraction_review(s, project_id=pid, extraction_id=eid, reviewer_id=owner_id)
            await s.execute(update(BOQLineItem).where(BOQLineItem.id == fx["items"][0].id).values(review_status=BOQReviewStatus.UNDER_REVIEW))
            await s.execute(update(BOQSummary).where(BOQSummary.extraction_id == eid).values(review_status=BOQReviewStatus.UNDER_REVIEW))
            await s.commit()
        async with self.Session() as s:
            await approve_boq_line_item(s, project_id=pid, extraction_id=eid, line_item_id=fx["items"][0].id, reviewer_id=owner_id)
            await approve_boq_summary(s, project_id=pid, extraction_id=eid, reviewer_id=owner_id)

        async def _try_approve(uid):
            async with self.Session() as s:
                return await approve_boq_extraction(s, project_id=pid, extraction_id=eid, reviewer_id=uid)

        results = await asyncio.gather(_try_approve(owner_id), _try_approve(eng_id), return_exceptions=True)
        successes = [r for r in results if isinstance(r, BOQExtraction)]
        failures = [r for r in results if isinstance(r, BOQStateTransitionError)]
        self.assertEqual(len(successes), 1, f"Expected 1 success, got {results}")
        self.assertEqual(len(failures), 1, f"Expected 1 state-transition conflict, got {results}")

        async with self.Session() as s:
            evs = (
                await s.execute(
                    select(BOQReviewEvent)
                    .where(BOQReviewEvent.extraction_id == eid, BOQReviewEvent.event_type == BOQReviewEventType.EXTRACTION_APPROVED)
                )
            ).scalars().all()
            self.assertEqual(len(evs), 1)


if __name__ == "__main__":
    unittest.main()
