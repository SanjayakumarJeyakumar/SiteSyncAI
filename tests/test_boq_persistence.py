"""PostgreSQL integration tests for Phase 4 BOQ persistence layer.

Targets EXCLUSIVELY ``sitesyncai_concurrency_test`` — refuses to run against ``sitesyncai``.
Covers all 16 integrity, precision, immutability, review lifecycle, fencing, rollback,
composite project-isolation, and deletion-restriction requirements.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import sys
import unittest
from unittest import mock
from uuid import uuid4

from sqlalchemy import URL, delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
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
    validate_boq_review_transition,
)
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
    claim_next_document_job,
    create_document_processing_job,
    persist_and_finalize_document_job,
)

TEST_DB_NAME = "sitesyncai_concurrency_test"

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _sample_boq_extraction_payload(*, status: str = "SUCCESS", outcome_code: str = "BOQ_EXTRACTED") -> dict:
    return {
        "document": {
            "document_id": str(uuid4()),
            "filename": "boq_sample.pdf",
            "page_count": 2,
            "document_type": "BOQ",
            "extraction_engine": "paddleocr",
            "extraction_status": status,
            "outcome_code": outcome_code,
            "duration_seconds": 1.23,
        },
        "classification": {
            "page_count": 2,
            "route": "paddleocr",
            "pages": [
                {"page_number": 1, "char_count": 0, "image_coverage": 0.99, "classification": "scanned", "deskew": {"applied": False}},
                {"page_number": 2, "char_count": 0, "image_coverage": 0.99, "classification": "scanned", "deskew": {"applied": False}},
            ],
        },
        "items": [
            {
                "item": "1.1",
                "description": "PCC M15 Foundation Concrete",
                "grade": "M15",
                "unit": "cum",
                "quantity": "123.456789",
                "rate": "5432.1234",
                "amount": "670632.51",
                "confidence": {"average_ocr_confidence": 0.975},
                "flags": ["ocr_verified"],
                "provenance": {
                    "item": {"source_page": 1, "source_text": "1.1", "bbox": [10, 20, 40, 35], "source_ref": "region:1"},
                    "description": {"source_page": 1, "source_text": "PCC M15 Foundation Concrete", "bbox": [45, 20, 240, 35], "source_ref": "region:2"},
                    "quantity": {"source_page": 1, "source_text": "123.456789", "bbox": [310, 20, 360, 35], "source_ref": "region:5"},
                    "rate": {"source_page": 1, "source_text": "₹ 5,432.1234", "bbox": [370, 20, 430, 35], "source_ref": "region:6"},
                    "amount": {"source_page": 1, "source_text": "₹ 670,632.51", "bbox": [440, 20, 520, 35], "source_ref": "region:7", "regions": [{"polygon": [[440, 20], [520, 20], [520, 35], [440, 35]]}]},
                },
            },
            {
                "item": "2.1",
                "description": "TMT Steel Reinforcement Fe500",
                "grade": "Fe500",
                "unit": "mt",
                "quantity": "12.500000",
                "rate": "68000.0000",
                "amount": "850000.00",
                "confidence": {"average_ocr_confidence": 0.99},
                "flags": [],
                "provenance": {
                    "item": {"source_page": 2, "source_text": "2.1", "bbox": [10, 50, 40, 65], "source_ref": "region:11"},
                    "amount": {"source_page": 2, "source_text": "8,50,000.00", "bbox": [440, 50, 520, 65], "source_ref": "region:17"},
                },
            },
        ],
        "summary": {
            "items_sum": "1520632.51",
            "subtotal": "1520632.51",
            "gst_rate_pct": "18.000",
            "gst_amount": "273713.85",
            "grand_total": "1794346.36",
        },
        "validation": {
            "quantity_rate_check": [
                {"item": "1.1", "calculated_amount": "670632.51", "extracted_amount": "670632.51", "difference": "0.00", "valid": True, "needs_review": False},
                {"item": "2.1", "calculated_amount": "850000.00", "extracted_amount": "850000.00", "difference": "0.00", "valid": True, "needs_review": False},
            ],
            "subtotal_check": True,
            "gst_check": True,
            "grand_total_check": True,
            "outcome_code": outcome_code,
            "summary_provenance": {
                "subtotal": {"source_page": 2, "source_text": "Subtotal: ₹ 1,520,632.51"},
                "gst_rate_pct": {"source_page": 2, "source_text": "GST @ 18%"},
                "gst_amount": {"source_page": 2, "source_text": "₹ 273,713.85"},
                "grand_total": {"source_page": 2, "source_text": "Grand Total ₹ 1,794,346.36"},
            },
            "reconciliation": {"summary_scope_status": "single_summary", "duplicate_summary_detected": False},
            "page_results": [{"page_number": 1, "status": "ok", "raw_region_count": 10}, {"page_number": 2, "status": "ok", "raw_region_count": 10}],
            "warnings": [],
        },
        "error": None,
    }


class TestBOQPersistenceMetadata(unittest.TestCase):
    def test_review_state_machine_validation(self):
        self.assertEqual(
            validate_boq_review_transition(BOQReviewStatus.EXTRACTED, BOQReviewStatus.UNDER_REVIEW),
            BOQReviewStatus.UNDER_REVIEW,
        )
        self.assertEqual(
            validate_boq_review_transition(BOQReviewStatus.UNDER_REVIEW, BOQReviewStatus.APPROVED),
            BOQReviewStatus.APPROVED,
        )
        self.assertEqual(
            validate_boq_review_transition(BOQReviewStatus.UNDER_REVIEW, BOQReviewStatus.REJECTED),
            BOQReviewStatus.REJECTED,
        )
        with self.assertRaises(ValueError):
            validate_boq_review_transition(BOQReviewStatus.EXTRACTED, BOQReviewStatus.APPROVED)
        with self.assertRaises(ValueError):
            validate_boq_review_transition(BOQReviewStatus.APPROVED, BOQReviewStatus.REJECTED)
        with self.assertRaises(ValueError):
            validate_boq_review_transition(BOQReviewStatus.REJECTED, BOQReviewStatus.APPROVED)


class TestBOQPersistencePostgreSQL(unittest.IsolatedAsyncioTestCase):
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
        self.Session = async_sessionmaker(bind=self.engine, expire_on_commit=False)
        self._created_project_ids: list = []
        async with self.engine.connect() as conn:
            actual = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            if actual != TEST_DB_NAME:
                raise RuntimeError(f"Refusing to run against {actual!r}; expected {TEST_DB_NAME!r}.")

    async def asyncTearDown(self) -> None:
        if self._created_project_ids:
            async with self.Session() as s:
                await s.execute(
                    text(
                        "UPDATE document_processing_jobs "
                        "SET status = 'failed', error_code = 'TEST_CLEANUP', lease_expires_at = NULL, completed_at = now() "
                        "WHERE project_id = ANY(:pids) AND status IN ('queued', 'processing')"
                    ),
                    {"pids": self._created_project_ids},
                )
                await s.commit()
        await self.engine.dispose()

    async def _seed_project_doc(self, s, *, label: str):
        tag = uuid4().hex[:8]
        user = User(id=uuid4(), google_id=f"boq-{label}-{tag}", email=f"boq-{label}-{tag}@example.test", full_name="BOQ Tester", is_active=True, email_verified=True)
        proj = Project(id=uuid4(), project_name=f"BOQ-{label}-{tag}", owner_id=user.id)
        pf = ProjectFile(
            id=uuid4(),
            project_id=proj.id,
            uploaded_by=user.id,
            original_filename="boq.pdf",
            stored_filename=f"{uuid4()}.pdf",
            file_type=ProjectFileType.REPORT,
            file_format="pdf",
            mime_type="application/pdf",
            storage_path=f"/nonexistent/{uuid4()}.pdf",
            file_size=1024,
        )
        doc = Document(id=uuid4(), project_id=proj.id, title=f"BOQ {label}", category=DocumentCategory.BOQ, created_by=user.id)
        doc2 = Document(id=uuid4(), project_id=proj.id, title=f"BOQ2 {label}", category=DocumentCategory.BOQ, created_by=user.id)
        sha = hashlib.sha256(f"{label}-{tag}".encode()).hexdigest()
        ver = DocumentVersion(id=uuid4(), project_id=proj.id, document_id=doc.id, project_file_id=pf.id, version_number=1, sha256=sha, is_active=True)
        s.add(user)
        await s.flush()
        s.add(proj)
        await s.flush()
        s.add_all([pf, doc, doc2])
        await s.flush()
        s.add(ver)
        await s.commit()
        self._created_project_ids.append(proj.id)
        return user, proj, doc, doc2, ver

    async def _create_and_publish(self, *, label: str, payload: dict | None = None):
        async with self.Session() as s:
            user, proj, doc, doc2, ver = await self._seed_project_doc(s, label=label)
        async with self.Session() as s:
            job, _ = await create_document_processing_job(s, project_id=proj.id, document_version_id=ver.id)
            claimed = await claim_next_document_job(s, worker_id=f"w-boq-{label}", lease_seconds=120, project_id=proj.id)
            # Note: claim uses global FIFO; ensure we test on the claimed job belonging to this fixture if clean queue.
            target_job = claimed if claimed and claimed.id == job.id else job
            if target_job.id != job.id:
                raise RuntimeError(f"Queue unexpectedly contained job {claimed.id}; expected {job.id}")
            outcome = await persist_and_finalize_document_job(
                s,
                job_id=target_job.id,
                worker_id=f"w-boq-{label}",
                claimed_attempts=target_job.attempts,
                extraction_result=payload or _sample_boq_extraction_payload(),
            )
            self.assertTrue(outcome.published)
        return user, proj, doc, doc2, ver, job, outcome

    async def test_01_extraction_items_decimal_precision_summary_and_provenance(self):
        user, proj, doc, doc2, ver, job, outcome = await self._create_and_publish(label="full")
        self.assertIsNotNone(outcome.boq_extraction_id)
        self.assertEqual(outcome.boq_item_count, 2)

        async with self.Session() as s:
            ext = await s.get(BOQExtraction, outcome.boq_extraction_id)
            self.assertEqual(ext.project_id, proj.id)
            self.assertEqual(ext.document_id, doc.id)
            self.assertEqual(ext.document_version_id, ver.id)
            self.assertEqual(ext.processing_job_id, job.id)
            self.assertEqual(ext.extraction_generation, 1)
            self.assertEqual(ext.outcome_code, "BOQ_EXTRACTED")
            self.assertEqual(ext.review_status, BOQReviewStatus.EXTRACTED)
            self.assertFalse(ext.is_eligible_for_downstream)

            items = (
                await s.execute(
                    select(BOQLineItem)
                    .where(BOQLineItem.extraction_id == ext.id)
                    .order_by(BOQLineItem.row_index.asc())
                )
            ).scalars().all()
            self.assertEqual(len(items), 2)
            # Exact Decimal precision preserved (zero float drift)
            self.assertEqual(items[0].normalized_quantity, Decimal("123.456789"))
            self.assertEqual(items[0].normalized_rate, Decimal("5432.1234"))
            self.assertEqual(items[0].normalized_amount, Decimal("670632.51"))
            self.assertEqual(items[0].original_rate, "₹ 5,432.1234")
            self.assertEqual(items[0].original_amount, "₹ 670,632.51")
            self.assertEqual(items[0].page_number, 1)
            self.assertEqual(items[0].provenance_json["amount"]["source_ref"], "region:7")
            self.assertEqual(items[0].provenance_json["amount"]["regions"][0]["polygon"][0], [440, 20])
            self.assertEqual(items[0].validation_flags_json, ["ocr_verified"])
            self.assertAlmostEqual(items[0].extraction_confidence, 0.975, places=6)
            self.assertEqual(items[1].page_number, 2)
            self.assertEqual(items[1].row_index, 1)

            summ = (
                await s.execute(select(BOQSummary).where(BOQSummary.extraction_id == ext.id))
            ).scalar_one()
            self.assertEqual(summ.reconciliation_status, BOQReconciliationStatus.MATCHED)
            self.assertEqual(summ.normalized_items_sum, Decimal("1520632.51"))
            self.assertEqual(summ.normalized_subtotal, Decimal("1520632.51"))
            self.assertEqual(summ.normalized_gst_rate_pct, Decimal("18.000"))
            self.assertEqual(summ.normalized_gst_amount, Decimal("273713.85"))
            self.assertEqual(summ.normalized_grand_total, Decimal("1794346.36"))
            self.assertEqual(summ.original_subtotal_text, "Subtotal: ₹ 1,520,632.51")
            self.assertEqual(summ.original_grand_total_text, "Grand Total ₹ 1,794,346.36")
            self.assertTrue(summ.subtotal_valid)
            self.assertTrue(summ.gst_valid)
            self.assertTrue(summ.grand_total_valid)
            self.assertIn("grand_total", summ.provenance_json)

    async def test_02_duplicate_prevention_composite_fks_and_cross_project_isolation(self):
        user_a, proj_a, doc_a, doc_a2, ver_a, job_a, out_a = await self._create_and_publish(label="isoA")
        user_b, proj_b, doc_b, _, ver_b, job_b, out_b = await self._create_and_publish(label="isoB")

        async with self.Session() as s:
            item_b = (
                await s.execute(select(BOQLineItem).where(BOQLineItem.extraction_id == out_b.boq_extraction_id).limit(1))
            ).scalar_one()
            item_b_id = item_b.id

        # Duplicate processing_job_id rejected
        async with self.Session() as s:
            s.add(
                BOQExtraction(
                    id=uuid4(),
                    project_id=proj_a.id,
                    document_id=doc_a.id,
                    document_version_id=ver_a.id,
                    processing_job_id=job_a.id,
                    extraction_generation=1,
                    extraction_engine="paddleocr",
                    extraction_status="SUCCESS",
                    outcome_code="BOQ_EXTRACTED",
                )
            )
            with self.assertRaises(IntegrityError):
                await s.commit()
            await s.rollback()

        # Cross-project document_version_id / project_id rejected
        async with self.Session() as s:
            j_tmp, _ = await create_document_processing_job(s, project_id=proj_a.id, document_version_id=ver_a.id)
            j_tmp_id, j_tmp_gen = j_tmp.id, j_tmp.generation
            try:
                s.add(
                    BOQExtraction(
                        id=uuid4(),
                        project_id=proj_b.id,  # wrong project!
                        document_id=doc_a.id,
                        document_version_id=ver_a.id,
                        processing_job_id=j_tmp_id,
                        extraction_generation=j_tmp_gen,
                        extraction_engine="docling",
                        extraction_status="SUCCESS",
                        outcome_code="BOQ_EXTRACTED",
                    )
                )
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

                # Wrong document_id for same version/project rejected
                s.add(
                    BOQExtraction(
                        id=uuid4(),
                        project_id=proj_a.id,
                        document_id=doc_a2.id,  # wrong doc!
                        document_version_id=ver_a.id,
                        processing_job_id=j_tmp_id,
                        extraction_generation=j_tmp_gen,
                        extraction_engine="docling",
                        extraction_status="SUCCESS",
                        outcome_code="BOQ_EXTRACTED",
                    )
                )
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

                # Mismatched extraction_generation vs job.generation rejected
                s.add(
                    BOQExtraction(
                        id=uuid4(),
                        project_id=proj_a.id,
                        document_id=doc_a.id,
                        document_version_id=ver_a.id,
                        processing_job_id=j_tmp_id,
                        extraction_generation=99,  # mismatches job.generation!
                        extraction_engine="docling",
                        extraction_status="SUCCESS",
                        outcome_code="BOQ_EXTRACTED",
                    )
                )
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()
            finally:
                # Mark j_tmp terminal so it does not stay queued for subsequent tests.
                await s.execute(
                    text("UPDATE document_processing_jobs SET status = 'failed', error_code = 'TEST_CLEANUP', completed_at = now() WHERE id = :jid"),
                    {"jid": j_tmp_id},
                )
                await s.commit()

        # Cross-project line_item_id on BOQReviewEvent rejected
        async with self.Session() as s:
            s.add(
                BOQReviewEvent(
                    id=uuid4(),
                    project_id=proj_a.id,
                    extraction_id=out_a.boq_extraction_id,
                    line_item_id=item_b_id,  # belongs to proj_b / out_b!
                    reviewer_id=user_a.id,
                    event_type=BOQReviewEventType.ITEM_APPROVED,
                )
            )
            with self.assertRaises(IntegrityError):
                await s.commit()
            await s.rollback()

        # Cross-project extraction_id on BOQLineItem rejected
        async with self.Session() as s:
            s.add(
                BOQLineItem(
                    id=uuid4(),
                    extraction_id=out_a.boq_extraction_id,
                    project_id=proj_b.id,  # wrong project!
                    row_index=99,
                )
            )
            with self.assertRaises(IntegrityError):
                await s.commit()
            await s.rollback()

        # Duplicate row_index inside same extraction rejected
        async with self.Session() as s:
            s.add(
                BOQLineItem(
                    id=uuid4(),
                    extraction_id=out_a.boq_extraction_id,
                    project_id=proj_a.id,
                    row_index=0,  # duplicate!
                )
            )
            with self.assertRaises(IntegrityError):
                await s.commit()
            await s.rollback()

    async def test_03_immutability_triggers_and_append_only_review_events(self):
        user, proj, doc, _, ver, job, out = await self._create_and_publish(label="imm")
        ext_id = out.boq_extraction_id

        async with self.Session() as s:
            item = (await s.execute(select(BOQLineItem).where(BOQLineItem.extraction_id == ext_id).limit(1))).scalar_one()
            summ = (await s.execute(select(BOQSummary).where(BOQSummary.extraction_id == ext_id))).scalar_one()
            item_id, summ_id = item.id, summ.id

            # Record one review event
            ev = BOQReviewEvent(
                id=uuid4(),
                project_id=proj.id,
                extraction_id=ext_id,
                line_item_id=item_id,
                reviewer_id=user.id,
                event_type=BOQReviewEventType.FIELD_CORRECTED,
                field_name="quantity",
                original_value="123.456789",
                corrected_value="125.000000",
                review_comment="Verified against site drawing",
            )
            s.add(ev)
            await s.commit()
            ev_id = ev.id

        # Original columns & deletes MUST be rejected by DB triggers on all 4 tables
        blocked_statements = [
            update(BOQExtraction).where(BOQExtraction.id == ext_id).values(outcome_code="TAMPERED"),
            delete(BOQExtraction).where(BOQExtraction.id == ext_id),
            update(BOQLineItem).where(BOQLineItem.id == item_id).values(original_description="TAMPERED"),
            update(BOQLineItem).where(BOQLineItem.id == item_id).values(normalized_amount=Decimal("1.00")),
            delete(BOQLineItem).where(BOQLineItem.id == item_id),
            update(BOQSummary).where(BOQSummary.id == summ_id).values(normalized_grand_total=Decimal("1.00")),
            delete(BOQSummary).where(BOQSummary.id == summ_id),
            update(BOQReviewEvent).where(BOQReviewEvent.id == ev_id).values(review_comment="TAMPERED"),
            delete(BOQReviewEvent).where(BOQReviewEvent.id == ev_id),
        ]
        for stmt in blocked_statements:
            async with self.Session() as s:
                with self.assertRaises(DBAPIError):
                    await s.execute(stmt)
                    await s.commit()
                await s.rollback()

        # Check constraint: field_corrected requires field_name + corrected_value
        async with self.Session() as s:
            s.add(
                BOQReviewEvent(
                    id=uuid4(),
                    project_id=proj.id,
                    extraction_id=ext_id,
                    line_item_id=item_id,
                    reviewer_id=user.id,
                    event_type=BOQReviewEventType.FIELD_CORRECTED,
                    field_name=None,
                    corrected_value=None,
                )
            )
            with self.assertRaises(IntegrityError):
                await s.commit()
            await s.rollback()

        # Check constraint: extraction_approved forbids line_item_id
        async with self.Session() as s:
            s.add(
                BOQReviewEvent(
                    id=uuid4(),
                    project_id=proj.id,
                    extraction_id=ext_id,
                    line_item_id=item_id,
                    reviewer_id=user.id,
                    event_type=BOQReviewEventType.EXTRACTION_APPROVED,
                )
            )
            with self.assertRaises(IntegrityError):
                await s.commit()
            await s.rollback()

    async def test_04_corrections_approval_workflow_and_rejection_lifecycle(self):
        user, proj, _, _, _, _, out = await self._create_and_publish(label="wf_appr")
        ext_id = out.boq_extraction_id
        now = datetime.now(timezone.utc)

        async with self.Session() as s:
            item = (
                await s.execute(
                    select(BOQLineItem).where(BOQLineItem.extraction_id == ext_id).order_by(BOQLineItem.row_index)
                )
            ).scalars().first()
            item_id = item.id

        # Cannot jump directly EXTRACTED -> APPROVED
        async with self.Session() as s:
            with self.assertRaises(DBAPIError):
                await s.execute(
                    update(BOQLineItem)
                    .where(BOQLineItem.id == item_id)
                    .values(
                        review_status=BOQReviewStatus.APPROVED,
                        approved_quantity=Decimal("125.000000"),
                        approved_by=user.id,
                        approved_at=now,
                    )
                )
                await s.commit()
            await s.rollback()

        # Cannot populate approved_* values while still UNDER_REVIEW
        async with self.Session() as s:
            await s.execute(
                update(BOQLineItem).where(BOQLineItem.id == item_id).values(review_status=BOQReviewStatus.UNDER_REVIEW)
            )
            await s.commit()
        async with self.Session() as s:
            with self.assertRaises(IntegrityError):
                await s.execute(
                    update(BOQLineItem).where(BOQLineItem.id == item_id).values(approved_quantity=Decimal("125.000000"))
                )
                await s.commit()
            await s.rollback()

        # Apply human correction separately from untouched original values + approve line item & extraction
        async with self.Session() as s:
            await s.execute(
                update(BOQLineItem)
                .where(BOQLineItem.id == item_id)
                .values(
                    corrected_quantity=Decimal("125.000000"),
                    corrected_rate=Decimal("5432.1234"),
                    corrected_amount=Decimal("679015.43"),
                )
            )
            s.add(
                BOQReviewEvent(
                    id=uuid4(),
                    project_id=proj.id,
                    extraction_id=ext_id,
                    line_item_id=item_id,
                    reviewer_id=user.id,
                    event_type=BOQReviewEventType.FIELD_CORRECTED,
                    field_name="quantity",
                    original_value="123.456789",
                    corrected_value="125.000000",
                    review_comment="Site remeasurement",
                )
            )
            await s.execute(
                update(BOQLineItem)
                .where(BOQLineItem.id == item_id)
                .values(
                    review_status=BOQReviewStatus.APPROVED,
                    approved_quantity=Decimal("125.000000"),
                    approved_rate=Decimal("5432.1234"),
                    approved_amount=Decimal("679015.43"),
                    reviewed_by=user.id,
                    reviewed_at=now,
                    approved_by=user.id,
                    approved_at=now,
                )
            )
            s.add(
                BOQReviewEvent(
                    id=uuid4(),
                    project_id=proj.id,
                    extraction_id=ext_id,
                    line_item_id=item_id,
                    reviewer_id=user.id,
                    event_type=BOQReviewEventType.ITEM_APPROVED,
                )
            )
            # Approve all remaining line items and summary to satisfy Phase 4.1 extraction approval invariant.
            remaining_items = (
                await s.execute(
                    select(BOQLineItem)
                    .where(BOQLineItem.extraction_id == ext_id, BOQLineItem.id != item_id)
                )
            ).scalars().all()
            for rem in remaining_items:
                await s.execute(
                    update(BOQLineItem)
                    .where(BOQLineItem.id == rem.id)
                    .values(review_status=BOQReviewStatus.UNDER_REVIEW)
                )
                await s.execute(
                    update(BOQLineItem)
                    .where(BOQLineItem.id == rem.id)
                    .values(
                        review_status=BOQReviewStatus.APPROVED,
                        approved_quantity=rem.normalized_quantity,
                        approved_rate=rem.normalized_rate,
                        approved_amount=rem.normalized_amount,
                        reviewed_by=user.id,
                        reviewed_at=now,
                        approved_by=user.id,
                        approved_at=now,
                    )
                )
            await s.execute(
                update(BOQSummary)
                .where(BOQSummary.extraction_id == ext_id)
                .values(review_status=BOQReviewStatus.UNDER_REVIEW)
            )
            await s.execute(
                update(BOQSummary)
                .where(BOQSummary.extraction_id == ext_id)
                .values(
                    review_status=BOQReviewStatus.APPROVED,
                    reviewed_by=user.id,
                    reviewed_at=now,
                    approved_by=user.id,
                    approved_at=now,
                )
            )
            await s.execute(
                update(BOQExtraction)
                .where(BOQExtraction.id == ext_id)
                .values(review_status=BOQReviewStatus.UNDER_REVIEW, reviewed_by=user.id, reviewed_at=now)
            )
            await s.execute(
                update(BOQExtraction)
                .where(BOQExtraction.id == ext_id)
                .values(
                    review_status=BOQReviewStatus.APPROVED,
                    approved_by=user.id,
                    approved_at=now,
                    review_comment="All line items verified",
                )
            )
            s.add(
                BOQReviewEvent(
                    id=uuid4(),
                    project_id=proj.id,
                    extraction_id=ext_id,
                    line_item_id=None,
                    reviewer_id=user.id,
                    event_type=BOQReviewEventType.EXTRACTION_APPROVED,
                )
            )
            await s.commit()

        async with self.Session() as s:
            ext_a = await s.get(BOQExtraction, ext_id)
            item_a = await s.get(BOQLineItem, item_id)
            self.assertTrue(ext_a.is_eligible_for_downstream)
            self.assertTrue(item_a.is_eligible_for_downstream)
            # Original stays intact; corrected and approved are separate
            self.assertEqual(item_a.normalized_quantity, Decimal("123.456789"))
            self.assertEqual(item_a.corrected_quantity, Decimal("125.000000"))
            self.assertEqual(item_a.approved_quantity, Decimal("125.000000"))

        # Post-approval edits MUST be rejected
        async with self.Session() as s:
            with self.assertRaises(DBAPIError):
                await s.execute(
                    update(BOQLineItem).where(BOQLineItem.id == item_id).values(approved_quantity=Decimal("999.000000"))
                )
                await s.commit()
            await s.rollback()

        # Rejection lifecycle: EXTRACTED -> UNDER_REVIEW -> REJECTED (ineligible for downstream, terminal)
        user_r, proj_r, _, _, _, _, out_r = await self._create_and_publish(label="wf_rej")
        ext_r_id = out_r.boq_extraction_id
        async with self.Session() as s:
            await s.execute(
                update(BOQExtraction).where(BOQExtraction.id == ext_r_id).values(review_status=BOQReviewStatus.UNDER_REVIEW)
            )
            await s.execute(
                update(BOQExtraction)
                .where(BOQExtraction.id == ext_r_id)
                .values(
                    review_status=BOQReviewStatus.REJECTED,
                    reviewed_by=user_r.id,
                    reviewed_at=now,
                    review_comment="Wrong BOQ revision",
                )
            )
            s.add(
                BOQReviewEvent(
                    id=uuid4(),
                    project_id=proj_r.id,
                    extraction_id=ext_r_id,
                    line_item_id=None,
                    reviewer_id=user_r.id,
                    event_type=BOQReviewEventType.EXTRACTION_REJECTED,
                    review_comment="Wrong BOQ revision",
                )
            )
            await s.commit()

        async with self.Session() as s:
            ext_r = await s.get(BOQExtraction, ext_r_id)
            self.assertEqual(ext_r.review_status, BOQReviewStatus.REJECTED)
            self.assertFalse(ext_r.is_eligible_for_downstream)
            with self.assertRaises(DBAPIError):
                await s.execute(
                    update(BOQExtraction).where(BOQExtraction.id == ext_r_id).values(review_status=BOQReviewStatus.APPROVED)
                )
                await s.commit()
            await s.rollback()

    async def test_05_worker_rollback_generation_fencing_and_deletion_restrictions(self):
        async with self.Session() as s:
            user, proj, doc, _, ver = await self._seed_project_doc(s, label="rb_fence")
        async with self.Session() as s:
            j_old, _ = await create_document_processing_job(s, project_id=proj.id, document_version_id=ver.id)  # gen 1
            j_new, _ = await create_document_processing_job(s, project_id=proj.id, document_version_id=ver.id)  # gen 2
            c_old = await claim_next_document_job(s, worker_id="w-old", lease_seconds=120, project_id=proj.id)
            c_new = await claim_next_document_job(s, worker_id="w-new", lease_seconds=120, project_id=proj.id)
            self.assertEqual((c_old.id, c_new.id), (j_old.id, j_new.id))

        # 1. Publication rollback when BOQLineItem violates CHECK constraint
        bad_payload = _sample_boq_extraction_payload()
        bad_payload["items"][0]["confidence"]["average_ocr_confidence"] = 9.9  # violates 0..1 CHECK!
        async with self.Session() as s:
            with self.assertRaises(IntegrityError):
                await persist_and_finalize_document_job(
                    s,
                    job_id=c_new.id,
                    worker_id="w-new",
                    claimed_attempts=c_new.attempts,
                    extraction_result=bad_payload,
                )
            await s.rollback()

        async with self.Session() as s:
            cnt_ext = (await s.execute(select(BOQExtraction).where(BOQExtraction.document_version_id == ver.id))).scalars().all()
            cnt_pg = (await s.execute(select(DocumentPage).where(DocumentPage.document_version_id == ver.id))).scalars().all()
            v_chk = await s.get(DocumentVersion, ver.id)
            self.assertEqual(len(cnt_ext), 0)
            self.assertEqual(len(cnt_pg), 0)
            self.assertEqual(v_chk.published_generation, 0)

        # 2. Valid gen 2 publishes; stale gen 1 with valid lease is fenced out and writes NO BOQExtraction
        async with self.Session() as s:
            pub_new = await persist_and_finalize_document_job(
                s,
                job_id=c_new.id,
                worker_id="w-new",
                claimed_attempts=c_new.attempts,
                extraction_result=_sample_boq_extraction_payload(),
            )
            self.assertTrue(pub_new.published)
            pub_old = await persist_and_finalize_document_job(
                s,
                job_id=c_old.id,
                worker_id="w-old",
                claimed_attempts=c_old.attempts,
                extraction_result=_sample_boq_extraction_payload(),
            )
            self.assertFalse(pub_old.published)
            self.assertEqual(pub_old.reason, "stale_generation")

        async with self.Session() as s:
            exts = (await s.execute(select(BOQExtraction).where(BOQExtraction.document_version_id == ver.id))).scalars().all()
            self.assertEqual(len(exts), 1)
            self.assertEqual(exts[0].processing_job_id, c_new.id)

        # 3. Parent deletions blocked by ON DELETE RESTRICT
        for stmt in (
            delete(Project).where(Project.id == proj.id),
            delete(Document).where(Document.id == doc.id),
            delete(DocumentVersion).where(DocumentVersion.id == ver.id),
            delete(DocumentProcessingJob).where(DocumentProcessingJob.id == c_new.id),
        ):
            async with self.Session() as s:
                with self.assertRaises(IntegrityError):
                    await s.execute(stmt)
                    await s.commit()
                await s.rollback()

    async def test_06_mismatched_summary_reconciliation_status(self):
        bad_math = _sample_boq_extraction_payload()
        bad_math["validation"]["subtotal_check"] = False
        _, _, _, _, _, _, out = await self._create_and_publish(label="mismatch", payload=bad_math)
        async with self.Session() as s:
            summ = (
                await s.execute(select(BOQSummary).where(BOQSummary.extraction_id == out.boq_extraction_id))
            ).scalar_one()
            self.assertEqual(summ.reconciliation_status, BOQReconciliationStatus.MISMATCHED)
            self.assertIs(summ.subtotal_valid, False)


if __name__ == "__main__":
    unittest.main()
