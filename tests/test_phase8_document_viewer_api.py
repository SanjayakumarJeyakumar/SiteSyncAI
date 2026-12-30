"""Phase 8A & 8B API tests for original PDF streaming and generic page content endpoints.

Runs exclusively against ``sitesyncai_concurrency_test`` and cleans up all records and
temporary files created during each test.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import sys
import unittest
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("DB_NAME", "sitesyncai_concurrency_test")

from backend.api.dependencies import get_current_user
from backend.api.routes.documents import router as documents_router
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
from backend.models.project import Project
from backend.models.project_file import ProjectFile, ProjectFileType
from backend.models.project_member import ProjectMember, ProjectRole
from backend.models.user import User
from backend.services.project_service import UPLOAD_DIR

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _build_test_db_url():
    from backend.database.connection import DATABASE_URL

    return DATABASE_URL.set(database="sitesyncai_concurrency_test")


class TestPhase8DocumentViewerAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(_build_test_db_url(), pool_pre_ping=True)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

        async with self.engine.connect() as conn:
            db_name = (await conn.execute(text("SELECT current_database()"))).scalar_one()
            self.assertEqual(db_name, "sitesyncai_concurrency_test")

        self._created_files: list[Path] = []
        self._user_ids: list = []
        self._project_ids: list = []
        self._doc_ids: list = []
        self._ver_ids: list = []
        self._file_ids: list = []

        async with self.session_factory() as s:
            self.owner = User(google_id=f"p8-owner-{uuid4()}", email=f"p8-owner-{uuid4()}@example.com", full_name="P8 Owner")
            self.outsider = User(google_id=f"p8-outsider-{uuid4()}", email=f"p8-outsider-{uuid4()}@example.com", full_name="P8 Outsider")
            s.add_all([self.owner, self.outsider])
            await s.flush()
            self._user_ids.extend([self.owner.id, self.outsider.id])

            self.project = Project(project_name="Phase 8 Test Project", owner_id=self.owner.id)
            self.other_project = Project(project_name="Phase 8 Other Project", owner_id=self.outsider.id)
            s.add_all([self.project, self.other_project])
            await s.flush()
            self._project_ids.extend([self.project.id, self.other_project.id])

            s.add(ProjectMember(project_id=self.project.id, user_id=self.owner.id, role=ProjectRole.ADMIN))
            s.add(ProjectMember(project_id=self.other_project.id, user_id=self.outsider.id, role=ProjectRole.ADMIN))

            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            pdf_bytes_v1 = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n"
            pdf_bytes_v2 = b"%PDF-1.4\n2 0 obj<<>>endobj\n%%EOF\n"
            f1_path = (UPLOAD_DIR / f"p8_v1_{uuid4()}.pdf").resolve()
            f2_path = (UPLOAD_DIR / f"p8_v2_{uuid4()}.pdf").resolve()
            f1_path.write_bytes(pdf_bytes_v1)
            f2_path.write_bytes(pdf_bytes_v2)
            self._created_files.extend([f1_path, f2_path])

            pf1 = ProjectFile(
                project_id=self.project.id,
                uploaded_by=self.owner.id,
                original_filename='offer "letter"; v1.pdf',
                stored_filename=f1_path.name,
                file_type=ProjectFileType.DOCUMENT,
                file_format="pdf",
                mime_type="application/pdf",
                storage_path=str(f1_path),
                file_size=len(pdf_bytes_v1),
            )
            pf2 = ProjectFile(
                project_id=self.project.id,
                uploaded_by=self.owner.id,
                original_filename="offer_v2.pdf",
                stored_filename=f2_path.name,
                file_type=ProjectFileType.DOCUMENT,
                file_format="pdf",
                mime_type="application/pdf",
                storage_path=str(f2_path),
                file_size=len(pdf_bytes_v2),
            )
            pf_missing = ProjectFile(
                project_id=self.project.id,
                uploaded_by=self.owner.id,
                original_filename="missing.pdf",
                stored_filename=f"missing_{uuid4()}.pdf",
                file_type=ProjectFileType.DOCUMENT,
                file_format="pdf",
                mime_type="application/pdf",
                storage_path=str((UPLOAD_DIR / f"does_not_exist_{uuid4()}.pdf").resolve()),
                file_size=123,
            )
            s.add_all([pf1, pf2, pf_missing])
            await s.flush()
            self._file_ids.extend([pf1.id, pf2.id, pf_missing.id])

            self.doc = Document(
                project_id=self.project.id,
                title="Phase 8 Sample Doc",
                category=DocumentCategory.OTHER,
                created_by=self.owner.id,
            )
            self.empty_doc = Document(
                project_id=self.project.id,
                title="Phase 8 Empty Doc",
                category=DocumentCategory.OTHER,
                created_by=self.owner.id,
            )
            self.missing_doc = Document(
                project_id=self.project.id,
                title="Phase 8 Missing File Doc",
                category=DocumentCategory.OTHER,
                created_by=self.owner.id,
            )
            s.add_all([self.doc, self.empty_doc, self.missing_doc])
            await s.flush()
            self._doc_ids.extend([self.doc.id, self.empty_doc.id, self.missing_doc.id])

            self.ver1 = DocumentVersion(
                project_id=self.project.id,
                document_id=self.doc.id,
                project_file_id=pf1.id,
                version_number=1,
                sha256=hashlib.sha256(pdf_bytes_v1).hexdigest(),
                is_active=False,
                unit_count=2,
                processing_status=DocumentVersionStatus.PARTIAL,
                published_generation=1,
                metadata_json={"outcome_code": "BOQ_NOT_DETECTED"},
            )
            self.ver2 = DocumentVersion(
                project_id=self.project.id,
                document_id=self.doc.id,
                project_file_id=pf2.id,
                version_number=2,
                sha256=hashlib.sha256(pdf_bytes_v2).hexdigest(),
                is_active=True,
                unit_count=2,
                processing_status=DocumentVersionStatus.PARTIAL,
                published_generation=1,
                metadata_json={"outcome_code": "BOQ_NOT_DETECTED"},
            )
            self.empty_ver = DocumentVersion(
                project_id=self.project.id,
                document_id=self.empty_doc.id,
                project_file_id=pf1.id,
                version_number=1,
                sha256=hashlib.sha256(pdf_bytes_v1).hexdigest(),
                is_active=True,
                unit_count=0,
                processing_status=DocumentVersionStatus.FAILED,
                published_generation=1,
                metadata_json={"outcome_code": "NO_EXTRACTABLE_TEXT"},
            )
            self.missing_ver = DocumentVersion(
                project_id=self.project.id,
                document_id=self.missing_doc.id,
                project_file_id=pf_missing.id,
                version_number=1,
                sha256="0" * 64,
                is_active=True,
                unit_count=0,
                processing_status=DocumentVersionStatus.PENDING,
                published_generation=0,
            )
            s.add_all([self.ver1, self.ver2, self.empty_ver, self.missing_ver])
            await s.flush()
            self._ver_ids.extend([self.ver1.id, self.ver2.id, self.empty_ver.id, self.missing_ver.id])

            self.pdf_bytes_v1 = pdf_bytes_v1
            self.pdf_bytes_v2 = pdf_bytes_v2

            s.add_all([
                DocumentPage(
                    document_version_id=self.ver2.id,
                    unit_type=DocumentUnitType.PDF_PAGE,
                    unit_index=1,
                    unit_label="Page 1",
                    raw_text="Hello offer letter text <b>not html</b>",
                    extraction_method=DocumentExtractionMethod.OCR,
                    extraction_confidence=0.94,
                    tables_json=[
                        {"headers": ["Col A", "Col B"], "rows": [["1", "2"]]},
                        {"headers": ["Item", "Note"], "rows": [["X", "Y"]]},
                    ],
                    metadata_json={
                        "page_width_pt": 595.0,
                        "page_height_pt": 842.0,
                        "orientation": "portrait",
                        "vector_path_count": 4,
                        "image_coverage": 0.92,
                        "text_blocks": [{"text": "Hello", "confidence": 0.95, "bbox": [10, 10, 100, 30]}],
                    },
                ),
                DocumentPage(
                    document_version_id=self.ver2.id,
                    unit_type=DocumentUnitType.PDF_PAGE,
                    unit_index=2,
                    unit_label="Page 2",
                    raw_text="Second page body text",
                    extraction_method=DocumentExtractionMethod.OCR,
                    extraction_confidence=0.88,
                    tables_json=None,
                    metadata_json={
                        "page_width_pt": 595.0,
                        "page_height_pt": 842.0,
                        "orientation": "portrait",
                        "vector_path_count": 0,
                        "image_coverage": 0.85,
                        "text_blocks": [{"text": "Second", "confidence": 0.88, "bbox": [12, 12, 80, 32]}],
                    },
                ),
            ])
            await s.commit()

        self.app = FastAPI()
        self.app.include_router(documents_router)
        self._active_user: User | None = self.owner

        async def override_get_db():
            async with self.session_factory() as s:
                yield s

        async def override_get_user():
            if self._active_user is None:
                from fastapi import HTTPException
                raise HTTPException(status_code=401, detail="Not authenticated.")
            return self._active_user

        self.app.dependency_overrides[get_db] = override_get_db
        self.app.dependency_overrides[get_current_user] = override_get_user

    async def asyncTearDown(self) -> None:
        for p in self._created_files:
            p.unlink(missing_ok=True)
        async with self.session_factory() as s:
            if self._ver_ids:
                await s.execute(
                    text("DELETE FROM document_pages WHERE document_version_id = ANY(:vids)"),
                    {"vids": self._ver_ids},
                )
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
                    text("DELETE FROM project_members WHERE project_id = ANY(:pids)"),
                    {"pids": self._project_ids},
                )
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

    async def test_phase8a_file_endpoints_security_and_versions(self) -> None:
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as ac:
            # 1. Authorized active version (v2)
            r = await ac.get(f"/api/v1/documents/{self.doc.id}/file")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["content-type"], "application/pdf")
            self.assertEqual(r.headers["x-content-type-options"], "nosniff")
            self.assertIn("inline", r.headers["content-disposition"])
            self.assertEqual(r.content, self.pdf_bytes_v2)

            # 4. Explicit historical version (v1) + download=true + sanitized filename
            r_v1 = await ac.get(f"/api/v1/documents/{self.doc.id}/file?version_id={self.ver1.id}&download=true")
            self.assertEqual(r_v1.status_code, 200)
            self.assertIn("attachment", r_v1.headers["content-disposition"])
            self.assertNotIn("storage_path", r_v1.text)
            self.assertEqual(r_v1.content, self.pdf_bytes_v1)

            # 3. Missing file on disk -> 404 without leaking path
            r_miss = await ac.get(f"/api/v1/documents/{self.missing_doc.id}/file")
            self.assertEqual(r_miss.status_code, 404)
            self.assertNotIn("does_not_exist", r_miss.text)

            # 12. Cross-project access denied (outsider)
            self._active_user = self.outsider
            r_cross = await ac.get(f"/api/v1/documents/{self.doc.id}/file")
            self.assertIn(r_cross.status_code, (403, 404))

            # 2. Unauthenticated -> 401
            self._active_user = None
            r_unauth = await ac.get(f"/api/v1/documents/{self.doc.id}/file")
            self.assertEqual(r_unauth.status_code, 401)

    async def test_phase8b_pages_pagination_blocks_tables_and_security(self) -> None:
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as ac:
            # 5 & 9 (include_blocks=false) & 11 (multiple tables)
            r = await ac.get(f"/api/v1/documents/{self.doc.id}/pages")
            self.assertEqual(r.status_code, 200)
            data = r.json()
            self.assertEqual(data["total"], 2)
            self.assertEqual(len(data["items"]), 2)
            self.assertFalse(data["include_blocks"])
            self.assertNotIn("storage_path", r.text)
            p1 = data["items"][0]
            self.assertEqual(p1["page_number"], 1)
            self.assertIsNone(p1["text_blocks"])
            self.assertEqual(len(p1["tables_json"]), 2)
            self.assertEqual(p1["orientation"], "portrait")
            self.assertEqual(p1["extraction_confidence"], 0.94)

            # 9. include_blocks=true
            r_blk = await ac.get(f"/api/v1/documents/{self.doc.id}/pages?include_blocks=true")
            self.assertEqual(r_blk.status_code, 200)
            self.assertEqual(len(r_blk.json()["items"][0]["text_blocks"]), 1)

            # 7. Pagination
            r_pg = await ac.get(f"/api/v1/documents/{self.doc.id}/pages?limit=1&offset=1")
            self.assertEqual(r_pg.status_code, 200)
            pg_data = r_pg.json()
            self.assertEqual(pg_data["total"], 2)
            self.assertEqual(len(pg_data["items"]), 1)
            self.assertEqual(pg_data["items"][0]["page_number"], 2)

            # 8. page_number filtering
            r_num = await ac.get(f"/api/v1/documents/{self.doc.id}/pages?page_number=2")
            self.assertEqual(r_num.status_code, 200)
            self.assertEqual(r_num.json()["total"], 1)
            self.assertEqual(r_num.json()["items"][0]["raw_text"], "Second page body text")

            # 10. Empty extraction
            r_emp = await ac.get(f"/api/v1/documents/{self.empty_doc.id}/pages")
            self.assertEqual(r_emp.status_code, 200)
            self.assertEqual(r_emp.json()["total"], 0)
            self.assertEqual(r_emp.json()["items"], [])

            # 12. Cross-project denied
            self._active_user = self.outsider
            r_cross = await ac.get(f"/api/v1/documents/{self.doc.id}/pages")
            self.assertIn(r_cross.status_code, (403, 404))

            # 6. Unauthenticated -> 401
            self._active_user = None
            r_unauth = await ac.get(f"/api/v1/documents/{self.doc.id}/pages")
            self.assertEqual(r_unauth.status_code, 401)


if __name__ == "__main__":
    unittest.main()
