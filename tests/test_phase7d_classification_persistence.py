"""PostgreSQL integration tests for Phase 7D page classifications and document sections.

Targets EXCLUSIVELY ``sitesyncai_concurrency_test`` (revision ``f4b2c8d91e30``).
Never connects to ``sitesyncai``.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import unittest
from uuid import uuid4

from sqlalchemy import URL, delete, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.database.connection import DB_HOST, DB_PASSWORD, DB_PORT, DB_USER
from backend.models.document import (
    Document,
    DocumentCategory,
    DocumentExtractionMethod,
    DocumentPage,
    DocumentUnitType,
    DocumentVersion,
    DocumentVersionStatus,
)
from backend.models.document_classification import (
    DocumentSection,
    PageClassification,
    PageClassificationReviewEvent,
    PageClassificationReviewStatus,
)
from backend.models.project import Project
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.project_member import ProjectMember, ProjectRole
from backend.models.user import User
from backend.services.document_classification_service import (
    ClassificationAuthorizationError,
    ClassificationValidationError,
    confirm_page_classification,
    override_page_classification,
    persist_page_classifications,
)
from backend.services.document_processing.page_classifier import PageDocumentCategory

TEST_DB_NAME = "sitesyncai_concurrency_test"
EXPECTED_REV = "f4b2c8d91e30"

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _sample_cls_results(categories: list[tuple[int, str, float, str]]) -> list[dict]:
    return [
        {
            "page_number": pnum,
            "predicted_category": cat,
            "raw_score": score,
            "score_is_calibrated": False,
            "runner_up_category": None,
            "runner_up_score": 0.0,
            "evidence": [{"rule": "synthetic", "weight": score}],
            "classifier_version": "rules-v1.0.0",
            "classification_method": "deterministic_rules_layout",
            "decision_reason": "rules_threshold_met" if cat not in ("UNKNOWN", "NEEDS_REVIEW") else "ambiguous",
            "review_status": rev,
        }
        for pnum, cat, score, rev in categories
    ]


class TestPhase7DClassificationPersistence(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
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
            db = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            rev = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
            if db != TEST_DB_NAME or rev != EXPECTED_REV:
                raise RuntimeError(f"Expected {TEST_DB_NAME}@{EXPECTED_REV}, got {db}@{rev}")

        tag = uuid4().hex[:8]
        self.owner_id = uuid4()
        self.viewer_id = uuid4()
        self.proj_id = uuid4()
        self.proj2_id = uuid4()
        self.doc_id = uuid4()
        self.file_id = uuid4()
        self.version_id = uuid4()
        self.page_ids: dict[int, uuid4] = {}

        async with self.Session() as s:
            s.add_all([
                User(id=self.owner_id, google_id=f"p7d-own-{tag}", email=f"p7d-own-{tag}@example.test", full_name="Owner", is_active=True, email_verified=True),
                User(id=self.viewer_id, google_id=f"p7d-vw-{tag}", email=f"p7d-vw-{tag}@example.test", full_name="Viewer", is_active=True, email_verified=True),
            ])
            await s.flush()
            s.add_all([
                Project(id=self.proj_id, project_name="P7D Main", owner_id=self.owner_id),
                Project(id=self.proj2_id, project_name="P7D Other", owner_id=self.owner_id),
            ])
            await s.flush()
            s.add(ProjectMember(project_id=self.proj_id, user_id=self.viewer_id, role=ProjectRole.VIEWER))
            s.add(
                ProjectFile(
                    id=self.file_id,
                    project_id=self.proj_id,
                    uploaded_by=self.owner_id,
                    original_filename="bundle.pdf",
                    stored_filename=f"{tag}.pdf",
                    file_type=ProjectFileType.DOCUMENT,
                    file_format="pdf",
                    mime_type="application/pdf",
                    storage_path=f"/virtual/{tag}.pdf",
                    file_size=1234,
                )
            )
            await s.flush()
            s.add(Document(id=self.doc_id, project_id=self.proj_id, title="Tender Bundle", category=DocumentCategory.OTHER, created_by=self.owner_id))
            await s.flush()
            s.add(
                DocumentVersion(
                    id=self.version_id,
                    project_id=self.proj_id,
                    document_id=self.doc_id,
                    project_file_id=self.file_id,
                    version_number=1,
                    sha256=hashlib.sha256(tag.encode()).hexdigest(),
                    is_active=True,
                    unit_count=8,
                    processing_status=DocumentVersionStatus.READY,
                )
            )
            await s.flush()
            for pnum in range(1, 9):
                pid = uuid4()
                self.page_ids[pnum] = pid
                s.add(
                    DocumentPage(
                        id=pid,
                        document_version_id=self.version_id,
                        unit_type=DocumentUnitType.PDF_PAGE,
                        unit_index=pnum,
                        unit_label=f"Page {pnum}",
                        raw_text=f"Sample text page {pnum}",
                        extraction_method=DocumentExtractionMethod.DIGITAL_TEXT,
                    )
                )
            await s.commit()

    async def asyncTearDown(self) -> None:
        # Triggers forbid DELETE on audit/classification tables — dispose engine cleanly.
        await self.engine.dispose()

    async def test_01_persist_sections_non_contiguous_and_unknown_needs_review(self):
        # Pages 1-2 BOQ, 3-4 ARCHITECTURAL, 5 UNKNOWN, 6 NEEDS_REVIEW, 7-8 BOQ (non-contiguous!)
        payload = _sample_cls_results([
            (1, "BOQ", 18.0, "auto"),
            (2, "BOQ", 15.0, "auto"),
            (3, "ARCHITECTURAL", 14.0, "auto"),
            (4, "ARCHITECTURAL", 13.0, "auto"),
            (5, "UNKNOWN", 0.0, "needs_review"),
            (6, "NEEDS_REVIEW", 12.0, "needs_review"),
            (7, "BOQ", 16.0, "auto"),
            (8, "BOQ", 19.0, "auto"),
        ])
        async with self.Session() as s:
            rows, secs = await persist_page_classifications(
                s,
                project_id=self.proj_id,
                document_version_id=self.version_id,
                classification_results=payload,
            )
        self.assertEqual(len(rows), 8)
        self.assertEqual(
            [(sec.section_index, sec.category.value, sec.start_page, sec.end_page, sec.page_count, sec.source) for sec in secs],
            [
                (1, "BOQ", 1, 2, 2, "auto"),
                (2, "ARCHITECTURAL", 3, 4, 2, "auto"),
                (3, "UNKNOWN", 5, 5, 1, "auto"),
                (4, "NEEDS_REVIEW", 6, 6, 1, "auto"),
                (5, "BOQ", 7, 8, 2, "auto"),
            ],
        )

    async def test_02_project_isolation_and_cross_project_reject(self):
        payload = _sample_cls_results([(1, "BOQ", 12.0, "auto")])
        async with self.Session() as s:
            with self.assertRaises(ClassificationValidationError):
                await persist_page_classifications(
                    s,
                    project_id=self.proj2_id,  # Wrong project!
                    document_version_id=self.version_id,
                    classification_results=payload,
                )

    async def test_03_human_override_preserves_original_and_enforces_rbac_and_immutability(self):
        payload = _sample_cls_results([
            (1, "BOQ", 18.0, "auto"),
            (2, "NEEDS_REVIEW", 11.0, "needs_review"),
        ])
        async with self.Session() as s:
            rows, _ = await persist_page_classifications(
                s,
                project_id=self.proj_id,
                document_version_id=self.version_id,
                classification_results=payload,
            )
            p2 = next(r for r in rows if r.page_number == 2)

        # Viewer MUST be rejected.
        async with self.Session() as s:
            with self.assertRaises(ClassificationAuthorizationError):
                await override_page_classification(
                    s,
                    page_classification_id=p2.id,
                    project_id=self.proj_id,
                    authenticated_user_id=self.viewer_id,
                    new_category=PageDocumentCategory.STRUCTURAL,
                    reason="viewer attempt",
                )

        # Owner override succeeds, preserves original prediction, logs append-only event, rebuilds section.
        async with self.Session() as s:
            updated, secs = await override_page_classification(
                s,
                page_classification_id=p2.id,
                project_id=self.proj_id,
                authenticated_user_id=self.owner_id,
                new_category=PageDocumentCategory.STRUCTURAL,
                reason="Verified title block S-102",
            )
        self.assertEqual(updated.predicted_category, PageDocumentCategory.NEEDS_REVIEW)
        self.assertEqual(updated.human_override_category, PageDocumentCategory.STRUCTURAL)
        self.assertEqual(updated.review_status, PageClassificationReviewStatus.OVERRIDDEN)
        self.assertEqual(updated.raw_score, 11.0)
        self.assertEqual(updated.effective_category, PageDocumentCategory.STRUCTURAL)
        self.assertEqual(secs[1].category, PageDocumentCategory.STRUCTURAL)
        self.assertEqual(secs[1].source, "human")

        # Direct DB tamper on original prediction MUST fail trigger.
        async with self.Session() as s:
            with self.assertRaises(DBAPIError):
                await s.execute(
                    text("UPDATE page_classifications SET predicted_category = 'INVOICE' WHERE id = :id"),
                    {"id": p2.id},
                )
                await s.commit()
            await s.rollback()

        # Append-only review event DELETE MUST fail trigger.
        async with self.Session() as s:
            ev = (
                await s.execute(
                    select(PageClassificationReviewEvent).where(
                        PageClassificationReviewEvent.page_classification_id == p2.id
                    )
                )
            ).scalar_one()
            self.assertEqual(ev.event_type, "overridden")
            with self.assertRaises(DBAPIError):
                await s.execute(
                    text("DELETE FROM page_classification_review_events WHERE id = :id"),
                    {"id": ev.id},
                )
                await s.commit()
            await s.rollback()

    async def test_04_duplicate_generation_and_new_generation_deactivates_old(self):
        payload = _sample_cls_results([(1, "BOQ", 15.0, "auto")])
        async with self.Session() as s:
            g1, _ = await persist_page_classifications(
                s, project_id=self.proj_id, document_version_id=self.version_id,
                classifier_generation=1, classification_results=payload,
            )
        # Duplicate generation 1 rejected by unique constraint.
        async with self.Session() as s:
            with self.assertRaises(IntegrityError):
                await persist_page_classifications(
                    s, project_id=self.proj_id, document_version_id=self.version_id,
                    classifier_generation=1, classification_results=payload,
                )
        # Generation 2 deactivates generation 1 cleanly.
        async with self.Session() as s:
            g2, _ = await persist_page_classifications(
                s, project_id=self.proj_id, document_version_id=self.version_id,
                classifier_generation=2, classification_results=_sample_cls_results([(1, "INVOICE", 17.0, "auto")]),
            )
        async with self.Session() as s:
            old_row = await s.get(PageClassification, g1[0].id)
            new_row = await s.get(PageClassification, g2[0].id)
            self.assertFalse(old_row.is_active)
            self.assertTrue(new_row.is_active)

    async def test_05_concurrent_overrides_serialize_and_audit_both(self):
        payload = _sample_cls_results([(1, "NEEDS_REVIEW", 9.0, "needs_review")])
        async with self.Session() as s:
            rows, _ = await persist_page_classifications(
                s, project_id=self.proj_id, document_version_id=self.version_id,
                classification_results=payload,
            )
            cid = rows[0].id

        async def _ov(cat: PageDocumentCategory, reason: str):
            async with self.Session() as s:
                await override_page_classification(
                    s, page_classification_id=cid, project_id=self.proj_id,
                    authenticated_user_id=self.owner_id, new_category=cat, reason=reason,
                )

        await asyncio.gather(
            _ov(PageDocumentCategory.ARCHITECTURAL, "r1"),
            _ov(PageDocumentCategory.STRUCTURAL, "r2"),
        )
        async with self.Session() as s:
            events = (
                await s.execute(
                    select(PageClassificationReviewEvent).where(
                        PageClassificationReviewEvent.page_classification_id == cid
                    )
                )
            ).scalars().all()
            self.assertEqual(len(events), 2)

    async def test_06_rollback_leaves_no_partial_rows(self):
        # Second item references non-existent page 99 -> entire batch must roll back.
        payload = _sample_cls_results([(1, "BOQ", 12.0, "auto"), (99, "INVOICE", 12.0, "auto")])
        async with self.Session() as s:
            with self.assertRaises(ClassificationValidationError):
                await persist_page_classifications(
                    s, project_id=self.proj_id, document_version_id=self.version_id,
                    classification_results=payload,
                )
        async with self.Session() as s:
            cnt = (
                await s.execute(
                    select(PageClassification).where(PageClassification.document_version_id == self.version_id)
                )
            ).scalars().all()
            self.assertEqual(len(cnt), 0)

    async def test_07_confirm_page_classification(self):
        payload = _sample_cls_results([(1, "SPECIFICATION", 16.0, "auto")])
        async with self.Session() as s:
            rows, _ = await persist_page_classifications(
                s, project_id=self.proj_id, document_version_id=self.version_id,
                classification_results=payload,
            )
            confirmed = await confirm_page_classification(
                s, page_classification_id=rows[0].id, project_id=self.proj_id,
                authenticated_user_id=self.owner_id, reason="looks correct",
            )
            self.assertEqual(confirmed.review_status, PageClassificationReviewStatus.CONFIRMED)
            self.assertIsNone(confirmed.human_override_category)
            self.assertEqual(confirmed.reviewer_id, self.owner_id)


if __name__ == "__main__":
    unittest.main()
