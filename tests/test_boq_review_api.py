"""Phase 5B FastAPI tests for authenticated BOQ human review & approval endpoints.

Targets EXCLUSIVELY ``sitesyncai_concurrency_test`` — never runs FastAPI lifespan
against ``sitesyncai``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import sys
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import URL, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.api.dependencies import get_current_user
from backend.database.connection import DB_HOST, DB_PASSWORD, DB_PORT, DB_USER, get_db
from backend.main import app
from backend.models.boq import (
    BOQExtraction,
    BOQLineItem,
    BOQReconciliationStatus,
    BOQReviewEvent,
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

TEST_DB_NAME = "sitesyncai_concurrency_test"

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


class TestBOQReviewAPIRoutes(unittest.TestCase):
    def test_all_phase5b_routes_registered_and_require_auth(self):
        paths = set(app.openapi()["paths"].keys())
        expected = {
            "/api/v1/documents/{document_id}/boq/{extraction_id}/review/start",
            "/api/v1/documents/{document_id}/boq/{extraction_id}/items/{line_item_id}/corrections",
            "/api/v1/documents/{document_id}/boq/{extraction_id}/items/{line_item_id}/approve",
            "/api/v1/documents/{document_id}/boq/{extraction_id}/summary/corrections",
            "/api/v1/documents/{document_id}/boq/{extraction_id}/summary/approve",
            "/api/v1/documents/{document_id}/boq/{extraction_id}/approve",
            "/api/v1/documents/{document_id}/boq/{extraction_id}/reject",
            "/api/v1/documents/{document_id}/boq/{extraction_id}/review-events",
        }
        self.assertTrue(expected.issubset(paths))

        # Unauthenticated calls rejected (401)
        client = TestClient(app, raise_server_exceptions=False)
        d, e, i = uuid4(), uuid4(), uuid4()
        self.assertEqual(client.post(f"/api/v1/documents/{d}/boq/{e}/review/start", json={}).status_code, 401)
        self.assertEqual(
            client.post(
                f"/api/v1/documents/{d}/boq/{e}/items/{i}/corrections",
                json={"field_name": "quantity", "corrected_value": "10", "comment": "x"},
            ).status_code,
            401,
        )
        self.assertEqual(client.post(f"/api/v1/documents/{d}/boq/{e}/items/{i}/approve", json={}).status_code, 401)
        self.assertEqual(
            client.post(
                f"/api/v1/documents/{d}/boq/{e}/summary/corrections",
                json={"field_name": "subtotal", "corrected_value": "100", "comment": "x"},
            ).status_code,
            401,
        )
        self.assertEqual(client.post(f"/api/v1/documents/{d}/boq/{e}/summary/approve", json={}).status_code, 401)
        self.assertEqual(client.post(f"/api/v1/documents/{d}/boq/{e}/approve", json={}).status_code, 401)
        self.assertEqual(client.post(f"/api/v1/documents/{d}/boq/{e}/reject", json={"comment": "no"}).status_code, 401)
        self.assertEqual(client.get(f"/api/v1/documents/{d}/boq/{e}/review-events").status_code, 401)


class TestBOQReviewAPIPostgreSQL(unittest.IsolatedAsyncioTestCase):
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

        tag = uuid4().hex[:8]
        self.owner_a = User(id=uuid4(), google_id=f"p5b-oa-{tag}", email=f"p5b-oa-{tag}@example.test", full_name="Owner A", is_active=True, email_verified=True)
        self.eng_a = User(id=uuid4(), google_id=f"p5b-ea-{tag}", email=f"p5b-ea-{tag}@example.test", full_name="Eng A", is_active=True, email_verified=True)
        self.viewer_a = User(id=uuid4(), google_id=f"p5b-va-{tag}", email=f"p5b-va-{tag}@example.test", full_name="Viewer A", is_active=True, email_verified=True)
        self.owner_b = User(id=uuid4(), google_id=f"p5b-ob-{tag}", email=f"p5b-ob-{tag}@example.test", full_name="Owner B", is_active=True, email_verified=True)
        self.proj_a = Project(id=uuid4(), project_name=f"P5B-A-{tag}", owner_id=self.owner_a.id)
        self.proj_b = Project(id=uuid4(), project_name=f"P5B-B-{tag}", owner_id=self.owner_b.id)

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

        self.active_user = self.eng_a
        self._orig_overrides = dict(app.dependency_overrides)

        async def _override_db():
            async with self.Session() as session:
                yield session

        async def _override_user():
            return self.active_user

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_current_user] = _override_user
        self.client = TestClient(app, raise_server_exceptions=False)

    async def asyncTearDown(self) -> None:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(self._orig_overrides)
        await self.engine.dispose()

    async def _seed_extraction(self, proj, owner, *, label: str, item_count: int = 2, with_summary: bool = True):
        now = datetime.now(timezone.utc)
        tag = uuid4().hex[:6]
        pf = ProjectFile(
            id=uuid4(),
            project_id=proj.id,
            uploaded_by=owner.id,
            original_filename=f"{label}.pdf",
            stored_filename=f"{uuid4()}.pdf",
            file_type=ProjectFileType.DOCUMENT,
            file_format="pdf",
            mime_type="application/pdf",
            storage_path=f"/nonexistent/{uuid4()}.pdf",
            file_size=512,
        )
        doc = Document(id=uuid4(), project_id=proj.id, title=f"Doc {label}", category=DocumentCategory.BOQ, created_by=owner.id)
        ver = DocumentVersion(
            id=uuid4(),
            project_id=proj.id,
            document_id=doc.id,
            project_file_id=pf.id,
            version_number=1,
            sha256=hashlib.sha256(f"{label}-{tag}".encode()).hexdigest(),
            is_active=True,
            processing_status=DocumentVersionStatus.READY,
            published_generation=1,
        )
        job = DocumentProcessingJob(
            id=uuid4(),
            project_id=proj.id,
            document_version_id=ver.id,
            generation=1,
            status=DocumentProcessingJobStatus.SUCCEEDED,
            attempts=1,
            completed_at=now,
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
                original_description=f"Concrete {i+1}",
                original_grade="M25",
                original_unit="cum",
                original_quantity="10.123456",
                original_rate="5000.2500",
                original_amount="50619.81",
                normalized_quantity=Decimal("10.123456"),
                normalized_rate=Decimal("5000.2500"),
                normalized_amount=Decimal("50619.81"),
                review_status=BOQReviewStatus.EXTRACTED,
            )
            for i in range(item_count)
        ]
        summary = (
            BOQSummary(
                id=uuid4(),
                extraction_id=ext.id,
                project_id=proj.id,
                normalized_items_sum=Decimal("101239.62"),
                normalized_subtotal=Decimal("101239.62"),
                normalized_gst_rate_pct=Decimal("18.000"),
                normalized_gst_amount=Decimal("18223.13"),
                normalized_grand_total=Decimal("119462.75"),
                reconciliation_status=BOQReconciliationStatus.MATCHED,
                review_status=BOQReviewStatus.EXTRACTED,
            )
            if with_summary
            else None
        )

        async with self.Session() as s:
            s.add_all([pf, doc])
            await s.flush()
            s.add(ver)
            await s.flush()
            s.add(job)
            await s.flush()
            ver.latest_job_id = job.id
            s.add(ext)
            await s.flush()
            s.add_all(items)
            if summary is not None:
                s.add(summary)
            await s.commit()

        return doc, ext, items, summary

    async def test_full_review_correction_approval_history_and_security(self):
        doc, ext, items, _ = await self._seed_extraction(self.proj_a, self.owner_a, label="main", item_count=2)
        doc_b, ext_b, items_b, _ = await self._seed_extraction(self.proj_b, self.owner_b, label="other", item_count=1)
        base = f"/api/v1/documents/{doc.id}/boq/{ext.id}"
        it0, it1 = items[0].id, items[1].id

        # 1. Unauthorized reviewer (viewer -> 403) and cross-project owner B -> 404
        self.active_user = self.viewer_a
        self.assertEqual(self.client.post(f"{base}/review/start", json={}).status_code, 403)
        self.assertEqual(
            self.client.post(f"{base}/items/{it0}/corrections", json={"field_name": "quantity", "corrected_value": "12", "comment": "ok"}).status_code,
            403,
        )
        self.assertEqual(self.client.post(f"{base}/approve", json={}).status_code, 403)
        self.active_user = self.owner_b
        self.assertEqual(self.client.post(f"{base}/review/start", json={}).status_code, 404)
        self.assertEqual(self.client.get(f"{base}/review-events").status_code, 404)
        # Mismatched extraction_id under valid doc.id -> 404
        self.active_user = self.owner_a
        self.assertEqual(
            self.client.post(f"/api/v1/documents/{doc.id}/boq/{ext_b.id}/review/start", json={}).status_code,
            404,
        )

        # 2. Untrusted request body fields rejected (extra="forbid" -> 422)
        self.active_user = self.eng_a
        self.assertEqual(
            self.client.post(f"{base}/review/start", json={"project_id": str(self.proj_b.id)}).status_code,
            422,
        )

        # 3. Start extraction review (transitions extraction + children to under_review)
        r_start = self.client.post(f"{base}/review/start", json={"comment": "Starting QA"})
        self.assertEqual(r_start.status_code, 200, r_start.text)
        self.assertEqual(r_start.json()["review_status"], "under_review")

        # 4. Invalid corrections rejected (422): forbidden field, NaN, Infinity, float, negative, blank comment, too long
        bad_corrections = [
            {"field_name": "original_quantity", "corrected_value": "12", "comment": "bad field"},
            {"field_name": "quantity", "corrected_value": "NaN", "comment": "nan"},
            {"field_name": "quantity", "corrected_value": "Infinity", "comment": "inf"},
            {"field_name": "quantity", "corrected_value": 12.5, "comment": "float rejected"},
            {"field_name": "quantity", "corrected_value": "-1.0", "comment": "neg"},
            {"field_name": "quantity", "corrected_value": "12.1234567", "comment": "scale > 6"},
            {"field_name": "quantity", "corrected_value": "12", "comment": "   "},
            {"field_name": "unit", "corrected_value": "u" * 65, "comment": "too long"},
        ]
        for body in bad_corrections:
            r_bad = self.client.post(f"{base}/items/{it0}/corrections", json=body)
            self.assertEqual(r_bad.status_code, 422, f"Expected 422 for {body}, got {r_bad.status_code}: {r_bad.text}")

        # 5. Valid Decimal line-item correction preserves immutable original evidence
        r_corr = self.client.post(
            f"{base}/items/{it0}/corrections",
            json={"field_name": "quantity", "corrected_value": "12.654321", "comment": "Site remeasurement"},
        )
        self.assertEqual(r_corr.status_code, 200, r_corr.text)
        c_data = r_corr.json()
        self.assertEqual(c_data["original"]["normalized_quantity"], "10.123456")
        self.assertEqual(c_data["corrected"]["quantity"], "12.654321")
        self.assertIsNone(c_data["approved"]["quantity"])

        # 6. Summary correction invalid (>100 GST) -> 422; valid -> 200
        self.assertEqual(
            self.client.post(
                f"{base}/summary/corrections",
                json={"field_name": "gst_rate_pct", "corrected_value": "120.0", "comment": "bad gst"},
            ).status_code,
            422,
        )
        r_sc = self.client.post(
            f"{base}/summary/corrections",
            json={"field_name": "grand_total", "corrected_value": "125000.00", "comment": "Adjusted total"},
        )
        self.assertEqual(r_sc.status_code, 200, r_sc.text)
        self.assertEqual(r_sc.json()["normalized_grand_total"], "119462.75")
        self.assertEqual(r_sc.json()["corrected_grand_total"], "125000.00")

        # 7. Extraction approval with unreviewed items -> 409 (rolled back, zero EXTRACTION_APPROVED event)
        r_unrev = self.client.post(f"{base}/approve", json={"comment": "Too early"})
        self.assertEqual(r_unrev.status_code, 409, r_unrev.text)

        # 8. Approve both line items -> still 409 while summary is unapproved
        r_a0 = self.client.post(f"{base}/items/{it0}/approve", json={"comment": "Verified item 1"})
        self.assertEqual(r_a0.status_code, 200, r_a0.text)
        self.assertEqual(r_a0.json()["approved"]["quantity"], "12.654321")  # defaults to corrected value!
        self.assertTrue(r_a0.json()["is_eligible_for_downstream"])
        self.assertEqual(self.client.post(f"{base}/items/{it1}/approve", json={}).status_code, 200)
        self.assertEqual(self.client.post(f"{base}/approve", json={}).status_code, 409)

        # 9. Approve summary -> approve extraction -> double approval rejected (409)
        r_sa = self.client.post(f"{base}/summary/approve", json={})
        self.assertEqual(r_sa.status_code, 200, r_sa.text)
        self.assertEqual(r_sa.json()["approved_grand_total"], "125000.00")
        self.assertTrue(r_sa.json()["is_eligible_for_downstream"])

        r_ext_ok = self.client.post(f"{base}/approve", json={"comment": "All approved"})
        self.assertEqual(r_ext_ok.status_code, 200, r_ext_ok.text)
        self.assertEqual(r_ext_ok.json()["review_status"], "approved")
        self.assertTrue(r_ext_ok.json()["is_eligible_for_downstream"])
        # Double approval -> 409
        self.assertEqual(self.client.post(f"{base}/approve", json={}).status_code, 409)

        # 10. Viewer CAN read append-only chronological review history
        self.active_user = self.viewer_a
        r_hist = self.client.get(f"{base}/review-events")
        self.assertEqual(r_hist.status_code, 200, r_hist.text)
        hist = r_hist.json()
        self.assertEqual(hist["total"], 6)
        self.assertEqual(
            [e["event_type"] for e in hist["items"]],
            [
                "start_review",
                "field_corrected",
                "field_corrected",
                "item_approved",
                "item_approved",
                "extraction_approved",
            ],
        )
        self.assertEqual(hist["items"][1]["original_value"], "10.123456")
        self.assertEqual(hist["items"][1]["corrected_value"], "12.654321")
        self.assertEqual(hist["items"][2]["field_name"], "summary.grand_total")

    async def test_rejection_and_rejected_item_block_approval(self):
        doc, ext, items, _ = await self._seed_extraction(self.proj_a, self.owner_a, label="rej", item_count=1, with_summary=False)
        base = f"/api/v1/documents/{doc.id}/boq/{ext.id}"
        self.active_user = self.owner_a
        self.assertEqual(self.client.post(f"{base}/review/start", json={}).status_code, 200)
        # Blank rejection comment -> 422
        self.assertEqual(self.client.post(f"{base}/reject", json={"comment": "  "}).status_code, 422)
        # Valid rejection -> 200; subsequent approval -> 409
        r_rej = self.client.post(f"{base}/reject", json={"comment": "Wrong document revision"})
        self.assertEqual(r_rej.status_code, 200, r_rej.text)
        self.assertEqual(r_rej.json()["review_status"], "rejected")
        self.assertFalse(r_rej.json()["is_eligible_for_downstream"])
        self.assertEqual(self.client.post(f"{base}/approve", json={}).status_code, 409)

        # Extraction with a rejected line item cannot be approved
        doc2, ext2, items2, _ = await self._seed_extraction(self.proj_a, self.owner_a, label="rejit", item_count=1, with_summary=False)
        base2 = f"/api/v1/documents/{doc2.id}/boq/{ext2.id}"
        self.assertEqual(self.client.post(f"{base2}/review/start", json={}).status_code, 200)
        async with self.Session() as s:
            await s.execute(
                text(
                    "UPDATE boq_line_items SET review_status = 'rejected', "
                    "reviewed_by = :uid, reviewed_at = now() WHERE id = :iid"
                ),
                {"uid": self.owner_a.id, "iid": items2[0].id},
            )
            await s.commit()
        self.assertEqual(self.client.post(f"{base2}/approve", json={}).status_code, 409)

    async def test_concurrent_approval_via_http(self):
        doc, ext, items, _ = await self._seed_extraction(self.proj_a, self.owner_a, label="conc", item_count=1, with_summary=False)
        base = f"/api/v1/documents/{doc.id}/boq/{ext.id}"
        self.active_user = self.owner_a
        self.assertEqual(self.client.post(f"{base}/review/start", json={}).status_code, 200)
        self.assertEqual(self.client.post(f"{base}/items/{items[0].id}/approve", json={}).status_code, 200)

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            r1, r2 = await asyncio.gather(
                ac.post(f"{base}/approve", json={"comment": "c1"}),
                ac.post(f"{base}/approve", json={"comment": "c2"}),
            )
        codes = sorted([r1.status_code, r2.status_code])
        self.assertEqual(codes, [200, 409], f"Expected [200, 409], got {codes}: {r1.text} / {r2.text}")

        async with self.Session() as s:
            evs = (
                await s.execute(
                    select(BOQReviewEvent).where(
                        BOQReviewEvent.extraction_id == ext.id,
                        BOQReviewEvent.event_type == "extraction_approved",
                    )
                )
            ).scalars().all()
            self.assertEqual(len(evs), 1)


if __name__ == "__main__":
    unittest.main()
