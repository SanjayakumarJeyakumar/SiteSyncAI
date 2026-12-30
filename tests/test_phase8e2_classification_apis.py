"""Phase 8E.2 PostgreSQL integration tests for page classification & section REST APIs.

Runs exclusively against ``sitesyncai_concurrency_test``.
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("DB_NAME", "sitesyncai_concurrency_test")

from backend.api.dependencies import get_current_user
from backend.api.routes.document_classifications import router as cls_router
from backend.api.routes.documents import router as docs_router
from backend.database.connection import get_db
from backend.models.document import (
    Document,
    DocumentCategory,
    DocumentExtractionMethod,
    DocumentPage,
    DocumentUnitType,
    DocumentVersion,
    DocumentVersionStatus,
)
from backend.models.document_classification import PageClassificationReviewEvent
from backend.models.project import Project
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.project_member import ProjectMember, ProjectRole
from backend.models.user import User
from backend.services.document_classification_service import persist_page_classifications

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _build_test_db_url():
    from backend.database.connection import DATABASE_URL

    return DATABASE_URL.set(database="sitesyncai_concurrency_test")


def _cls_item(page_number: int, category: str, score: float = 7.5, review_status: str = "auto") -> dict:
    return {
        "page_number": page_number,
        "predicted_category": category,
        "raw_score": score,
        "score_is_calibrated": False,
        "runner_up_category": "UNKNOWN" if category != "UNKNOWN" else None,
        "runner_up_score": 0.0,
        "evidence": [{"category": category, "rule": "test_rule", "signal_type": "heading", "source": "heading", "weight": score, "excerpt": "test"}],
        "classifier_version": "rules-v2.1.0",
        "classification_method": "deterministic_rules_layout",
        "decision_reason": "rules_threshold_met",
        "review_status": review_status,
    }


class TestPhase8E2ClassificationAPIs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(_build_test_db_url(), pool_pre_ping=True)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

        async with self.engine.connect() as conn:
            db_name = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            self.assertEqual(db_name, "sitesyncai_concurrency_test")

        async with self.session_factory() as s:
            self.owner = User(google_id=f"p8e2-o-{uuid4()}", email=f"p8e2-o-{uuid4()}@example.com", full_name="Owner")
            self.viewer = User(google_id=f"p8e2-v-{uuid4()}", email=f"p8e2-v-{uuid4()}@example.com", full_name="Viewer")
            self.outsider = User(google_id=f"p8e2-x-{uuid4()}", email=f"p8e2-x-{uuid4()}@example.com", full_name="Outsider")
            s.add_all([self.owner, self.viewer, self.outsider])
            await s.flush()

            self.proj = Project(project_name="Phase 8E.2 Test", owner_id=self.owner.id)
            s.add(self.proj)
            await s.flush()
            s.add(ProjectMember(project_id=self.proj.id, user_id=self.owner.id, role=ProjectRole.ADMIN))
            s.add(ProjectMember(project_id=self.proj.id, user_id=self.viewer.id, role=ProjectRole.VIEWER))

            def _mk_file(name: str):
                return ProjectFile(
                    project_id=self.proj.id,
                    uploaded_by=self.owner.id,
                    original_filename=name,
                    stored_filename=f"{uuid4()}.pdf",
                    file_type=ProjectFileType.DOCUMENT,
                    file_format="pdf",
                    mime_type="application/pdf",
                    storage_path=f"/nonexistent/{uuid4()}.pdf",
                    file_size=100,
                )

            pf1, pf2, pf3, pf4 = _mk_file("v1.pdf"), _mk_file("v2.pdf"), _mk_file("other.pdf"), _mk_file("empty.pdf")
            s.add_all([pf1, pf2, pf3, pf4])
            await s.flush()

            self.doc = Document(project_id=self.proj.id, title="Main Doc", category=DocumentCategory.OTHER, created_by=self.owner.id)
            self.other_doc = Document(project_id=self.proj.id, title="Other Doc", category=DocumentCategory.OTHER, created_by=self.owner.id)
            self.empty_doc = Document(project_id=self.proj.id, title="Empty Doc", category=DocumentCategory.OTHER, created_by=self.owner.id)
            s.add_all([self.doc, self.other_doc, self.empty_doc])
            await s.flush()

            self.v1 = DocumentVersion(
                project_id=self.proj.id, document_id=self.doc.id, project_file_id=pf1.id,
                version_number=1, sha256="1" * 64, is_active=False, unit_count=1,
                processing_status=DocumentVersionStatus.READY, published_generation=1,
            )
            self.v2 = DocumentVersion(
                project_id=self.proj.id, document_id=self.doc.id, project_file_id=pf2.id,
                version_number=2, sha256="2" * 64, is_active=True, unit_count=3,
                processing_status=DocumentVersionStatus.READY, published_generation=1,
            )
            self.other_ver = DocumentVersion(
                project_id=self.proj.id, document_id=self.other_doc.id, project_file_id=pf3.id,
                version_number=1, sha256="3" * 64, is_active=True, unit_count=1,
                processing_status=DocumentVersionStatus.READY, published_generation=1,
            )
            self.empty_ver = DocumentVersion(
                project_id=self.proj.id, document_id=self.empty_doc.id, project_file_id=pf4.id,
                version_number=1, sha256="4" * 64, is_active=True, unit_count=0,
                processing_status=DocumentVersionStatus.PENDING, published_generation=0,
            )
            s.add_all([self.v1, self.v2, self.other_ver, self.empty_ver])
            await s.flush()

            for ver_id, count in ((self.v1.id, 1), (self.v2.id, 3), (self.other_ver.id, 1)):
                for pn in range(1, count + 1):
                    s.add(DocumentPage(
                        document_version_id=ver_id,
                        unit_type=DocumentUnitType.PDF_PAGE,
                        unit_index=pn,
                        unit_label=f"Page {pn}",
                        raw_text=f"Sample page {pn}",
                        extraction_method=DocumentExtractionMethod.DIGITAL_TEXT,
                    ))
            await s.commit()

            # v1 has 1 INVOICE page; v2 has non-contiguous BOQ, UNKNOWN, BOQ.
            self.v1_cls, _ = await persist_page_classifications(
                s, project_id=self.proj.id, document_version_id=self.v1.id,
                classification_results=[_cls_item(1, "INVOICE", 8.0)],
                classifier_generation=1,
            )
            self.v2_cls, _ = await persist_page_classifications(
                s, project_id=self.proj.id, document_version_id=self.v2.id,
                classification_results=[
                    _cls_item(1, "BOQ", 9.0),
                    _cls_item(2, "UNKNOWN", 1.0, "needs_review"),
                    _cls_item(3, "BOQ", 10.5),
                ],
                classifier_generation=1,
            )
            self.other_cls, _ = await persist_page_classifications(
                s, project_id=self.proj.id, document_version_id=self.other_ver.id,
                classification_results=[_cls_item(1, "QUOTATION", 7.0)],
                classifier_generation=1,
            )

        self.app = FastAPI()
        self.app.include_router(docs_router)
        self.app.include_router(cls_router)
        self._active_user: User | None = self.owner

        async def override_get_db():
            async with self.session_factory() as s:
                yield s

        async def override_get_user():
            if self._active_user is None:
                raise HTTPException(status_code=401, detail="Not authenticated.")
            return self._active_user

        self.app.dependency_overrides[get_db] = override_get_db
        self.app.dependency_overrides[get_current_user] = override_get_user

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def test_all_classification_and_section_endpoints(self) -> None:
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as ac:
            # 1 & 4. Current version (v2) default behavior
            r = await ac.get(f"/api/v1/documents/{self.doc.id}/classifications")
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertEqual(body["version_id"], str(self.v2.id))
            self.assertEqual(body["total"], 3)
            self.assertEqual([i["predicted_category"] for i in body["items"]], ["BOQ", "UNKNOWN", "BOQ"])
            self.assertTrue(all(i["score_is_calibrated"] is False for i in body["items"]))
            self.assertIn("uncalibrated", body["score_note"].lower())

            # 2 & 13. Non-contiguous sections of same category
            rs = await ac.get(f"/api/v1/documents/{self.doc.id}/sections")
            self.assertEqual(rs.status_code, 200)
            sdata = rs.json()
            self.assertEqual(
                [(x["category"], x["start_page"], x["end_page"]) for x in sdata["items"]],
                [("BOQ", 1, 1), ("UNKNOWN", 2, 2), ("BOQ", 3, 3)],
            )

            # 3 & 15. Older version (v1) isolation
            rv1 = await ac.get(f"/api/v1/documents/{self.doc.id}/classifications?version_id={self.v1.id}")
            self.assertEqual(rv1.status_code, 200)
            self.assertEqual(rv1.json()["total"], 1)
            self.assertEqual(rv1.json()["items"][0]["predicted_category"], "INVOICE")

            # 14. Empty classification result
            remp = await ac.get(f"/api/v1/documents/{self.empty_doc.id}/classifications")
            self.assertEqual(remp.status_code, 200)
            self.assertEqual(remp.json()["total"], 0)
            self.assertEqual(remp.json()["items"], [])
            remp_s = await ac.get(f"/api/v1/documents/{self.empty_doc.id}/sections")
            self.assertEqual(remp_s.status_code, 200)
            self.assertEqual(remp_s.json()["total"], 0)

            # 5. Confirm classification (page 1 BOQ)
            c1_id = self.v2_cls[0].id
            rc = await ac.post(
                f"/api/v1/documents/{self.doc.id}/classifications/{c1_id}/confirm",
                json={"reason": "Verified visually"},
            )
            self.assertEqual(rc.status_code, 200)
            self.assertEqual(rc.json()["review_status"], "confirmed")
            self.assertEqual(rc.json()["predicted_category"], "BOQ")

            # 6. Override classification (page 2 UNKNOWN -> STRUCTURAL)
            c2_id = self.v2_cls[1].id
            ro = await ac.post(
                f"/api/v1/documents/{self.doc.id}/classifications/{c2_id}/override",
                json={"new_category": "STRUCTURAL", "reason": "Footing detail sheet"},
            )
            self.assertEqual(ro.status_code, 200)
            odata = ro.json()
            self.assertEqual(odata["classification"]["predicted_category"], "UNKNOWN")  # original preserved
            self.assertEqual(odata["classification"]["human_override_category"], "STRUCTURAL")
            self.assertEqual(odata["classification"]["effective_category"], "STRUCTURAL")
            self.assertEqual(odata["classification"]["review_status"], "overridden")

            # 7. Invalid category rejected (422)
            rbad = await ac.post(
                f"/api/v1/documents/{self.doc.id}/classifications/{c2_id}/override",
                json={"new_category": "NOT_A_REAL_CATEGORY"},
            )
            self.assertEqual(rbad.status_code, 422)

            # 10. Cross-document classification ID rejected (404)
            rxdoc = await ac.post(
                f"/api/v1/documents/{self.doc.id}/classifications/{self.other_cls[0].id}/confirm",
                json={},
            )
            self.assertEqual(rxdoc.status_code, 404)

            # Viewer cannot confirm/override (403)
            self._active_user = self.viewer
            rview_ok = await ac.get(f"/api/v1/documents/{self.doc.id}/classifications")
            self.assertEqual(rview_ok.status_code, 200)
            rview_no = await ac.post(
                f"/api/v1/documents/{self.doc.id}/classifications/{c1_id}/confirm",
                json={},
            )
            self.assertEqual(rview_no.status_code, 403)

            # 9. Cross-project outsider denied (403/404)
            self._active_user = self.outsider
            routs = await ac.get(f"/api/v1/documents/{self.doc.id}/classifications")
            self.assertIn(routs.status_code, (403, 404))

            # 8. Unauthenticated denied (401)
            self._active_user = None
            runauth = await ac.get(f"/api/v1/documents/{self.doc.id}/classifications")
            self.assertEqual(runauth.status_code, 401)

        # 11 & 12. Verify append-only review events + immutability triggers
        async with self.session_factory() as s:
            evs = (
                await s.execute(
                    select(PageClassificationReviewEvent).where(
                        PageClassificationReviewEvent.page_classification_id.in_([self.v2_cls[0].id, self.v2_cls[1].id])
                    )
                )
            ).scalars().all()
            self.assertEqual(len(evs), 2)
            ev0_id = evs[0].id
            with self.assertRaises(DBAPIError):
                await s.execute(
                    text("UPDATE page_classifications SET predicted_category = 'MEP' WHERE id = :id"),
                    {"id": self.v2_cls[1].id},
                )
                await s.flush()
            await s.rollback()
            with self.assertRaises(DBAPIError):
                await s.execute(
                    text("DELETE FROM page_classification_review_events WHERE id = :id"),
                    {"id": ev0_id},
                )
                await s.flush()
            await s.rollback()


if __name__ == "__main__":
    unittest.main()
