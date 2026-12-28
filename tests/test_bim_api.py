import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

from backend.api.routes import bim as bim_routes
from backend.main import app
from backend.schemas.bim import (
    BIMModelVersionResponse,
    BIMProcessingJobResponse,
    BIMUploadResponse,
)


class TestBIMAPIRoutesAndSchemas(unittest.TestCase):
    def test_all_bim_routes_registered(self):
        paths = set(app.openapi()["paths"].keys())
        expected = {
            "/api/v1/projects/{project_id}/bim/models",
            "/api/v1/bim/models/{model_id}",
            "/api/v1/bim/models/{model_id}/versions",
            "/api/v1/bim/versions/{version_id}",
            "/api/v1/bim/jobs/{job_id}",
            "/api/v1/bim/versions/{version_id}/geometry",
            "/api/v1/bim/versions/{version_id}/storeys",
            "/api/v1/bim/versions/{version_id}/elements",
            "/api/v1/bim/versions/{version_id}/elements/{global_id}",
        }
        self.assertTrue(expected.issubset(paths))

    def test_schemas_do_not_expose_storage_paths(self):
        for schema in (BIMModelVersionResponse, BIMUploadResponse, BIMProcessingJobResponse):
            fields = set(schema.model_fields.keys())
            self.assertNotIn("storage_path", fields)
            self.assertNotIn("file_path", fields)

    def test_unauthenticated_requests_rejected(self):
        client = TestClient(app, raise_server_exceptions=False)
        pid = uuid4()
        vid = uuid4()
        self.assertEqual(client.get(f"/api/v1/projects/{pid}/bim/models").status_code, 401)
        self.assertEqual(client.get(f"/api/v1/bim/versions/{vid}/geometry").status_code, 401)
        self.assertEqual(client.get(f"/api/v1/bim/versions/{vid}/elements").status_code, 401)
        self.assertEqual(
            client.post(
                f"/api/v1/projects/{pid}/bim/models",
                files={"file": ("m.ifc", b"ISO-10303-21;\nEND-ISO-10303-21;\n", "application/octet-stream")},
            ).status_code,
            401,
        )


class TestBIMUploadValidation(unittest.IsolatedAsyncioTestCase):
    async def test_stream_and_validate_ifc_upload_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            upload_dir = Path(tmp) / "uploads"
            with patch.object(bim_routes, "UPLOAD_DIR", upload_dir):
                # Reject .ifczip
                bad_ext = UploadFile(filename="model.ifczip", file=io.BytesIO(b"ISO-10303-21;"))
                with self.assertRaises(HTTPException) as ctx:
                    await bim_routes._stream_and_validate_ifc_upload(bad_ext)
                self.assertEqual(ctx.exception.status_code, 400)

                # Reject empty
                empty = UploadFile(filename="empty.ifc", file=io.BytesIO(b""))
                with self.assertRaises(HTTPException) as ctx:
                    await bim_routes._stream_and_validate_ifc_upload(empty)
                self.assertEqual(ctx.exception.status_code, 400)

                # Reject bad STEP header
                bad_hdr = UploadFile(filename="bad.ifc", file=io.BytesIO(b"NOT_STEP_HEADER"))
                with self.assertRaises(HTTPException) as ctx:
                    await bim_routes._stream_and_validate_ifc_upload(bad_hdr)
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertEqual(list(upload_dir.glob("*.ifc")), [])

                # Reject oversized
                with patch.object(bim_routes, "MAX_IFC_UPLOAD_BYTES", 8):
                    big = UploadFile(filename="big.ifc", file=io.BytesIO(b"ISO-10303-21;\n" + b"x" * 32))
                    with self.assertRaises(HTTPException) as ctx:
                        await bim_routes._stream_and_validate_ifc_upload(big)
                    self.assertEqual(ctx.exception.status_code, 413)
                    self.assertEqual(list(upload_dir.glob("*.ifc")), [])

                # Accept valid IFC
                payload = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"
                good = UploadFile(filename="valid.ifc", file=io.BytesIO(payload))
                dest, stored_name, size, sha = await bim_routes._stream_and_validate_ifc_upload(good)
                self.assertTrue(dest.is_file())
                self.assertTrue(stored_name.endswith(".ifc"))
                self.assertEqual(size, len(payload))
                self.assertEqual(sha, hashlib.sha256(payload).hexdigest().lower())


import os
import struct


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires dedicated TEST_DATABASE_URL pointing to sitesyncai_concurrency_test.",
)
class TestBIMAPIRBACAndIsolationIntegration(unittest.IsolatedAsyncioTestCase):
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

    async def test_rbac_matrix_and_cross_project_isolation(self):
        from sqlalchemy import delete

        from backend.api.dependencies import get_current_user
        from backend.database.connection import get_db
        from backend.models.bim import (
            BIMElement,
            BIMModel,
            BIMModelVersion,
            BIMProcessingJob,
            BIMProcessingJobStatus,
            BIMStorey,
        )
        from backend.models.project import Project
        from backend.models.project_file import ProjectFile, ProjectFileType
        from backend.models.project_member import ProjectMember, ProjectRole
        from backend.models.user import User

        engine = None
        sf = None
        cleanup = False
        run_tag = uuid4().hex[:10]
        user_ids = {k: uuid4() for k in ("owner_a", "admin_a", "eng_a", "viewer_a", "owner_b")}
        proj_a_id, proj_b_id = uuid4(), uuid4()
        file_a_id, file_b_id = uuid4(), uuid4()
        model_a_id, model_b_id = uuid4(), uuid4()
        ver_a_id, ver_b_id = uuid4(), uuid4()
        job_a_id, job_b_id = uuid4(), uuid4()
        storey_a_id, storey_b_id = uuid4(), uuid4()
        el_a_gid, el_b_gid = f"GID_A_{run_tag}", f"GID_B_{run_tag}"
        active_user = {"user": None}

        async def _override_get_db():
            async with sf() as session:
                yield session

        def _override_get_user():
            return active_user["user"]

        try:
            engine, sf = await self._create_verified_engine()
            cleanup = True

            users = {
                k: User(
                    id=uid,
                    google_id=f"bim-rbac-{k}-{run_tag}",
                    email=f"bim-{k}-{run_tag}@example.test",
                    full_name=f"BIM {k}",
                    is_active=True,
                    email_verified=True,
                )
                for k, uid in user_ids.items()
            }

            async with sf() as s:
                s.add_all(users.values())
                await s.flush()
                s.add_all(
                    [
                        Project(id=proj_a_id, project_name=f"BIM A {run_tag}", owner_id=user_ids["owner_a"]),
                        Project(id=proj_b_id, project_name=f"BIM B {run_tag}", owner_id=user_ids["owner_b"]),
                    ]
                )
                await s.flush()
                s.add_all(
                    [
                        ProjectMember(project_id=proj_a_id, user_id=user_ids["admin_a"], role=ProjectRole.ADMIN),
                        ProjectMember(project_id=proj_a_id, user_id=user_ids["eng_a"], role=ProjectRole.ENGINEER),
                        ProjectMember(project_id=proj_a_id, user_id=user_ids["viewer_a"], role=ProjectRole.VIEWER),
                        ProjectFile(
                            id=file_a_id,
                            project_id=proj_a_id,
                            uploaded_by=user_ids["owner_a"],
                            original_filename="a.ifc",
                            stored_filename=f"{file_a_id}.ifc",
                            file_type=ProjectFileType.BIM,
                            file_format="ifc",
                            mime_type="application/x-step",
                            storage_path=f"/nonexistent/{file_a_id}.ifc",
                            file_size=64,
                        ),
                        ProjectFile(
                            id=file_b_id,
                            project_id=proj_b_id,
                            uploaded_by=user_ids["owner_b"],
                            original_filename="b.ifc",
                            stored_filename=f"{file_b_id}.ifc",
                            file_type=ProjectFileType.BIM,
                            file_format="ifc",
                            mime_type="application/x-step",
                            storage_path=f"/nonexistent/{file_b_id}.ifc",
                            file_size=64,
                        ),
                    ]
                )
                await s.flush()
                s.add_all(
                    [
                        BIMModel(id=model_a_id, project_id=proj_a_id, name="Model A", created_by=user_ids["owner_a"]),
                        BIMModel(id=model_b_id, project_id=proj_b_id, name="Model B", created_by=user_ids["owner_b"]),
                    ]
                )
                await s.flush()
                s.add_all(
                    [
                        BIMModelVersion(
                            id=ver_a_id,
                            bim_model_id=model_a_id,
                            project_file_id=file_a_id,
                            version_number=1,
                            ifc_schema="IFC4",
                            sha256="a" * 64,
                            is_active=True,
                            geometry_status="ready",
                        ),
                        BIMModelVersion(
                            id=ver_b_id,
                            bim_model_id=model_b_id,
                            project_file_id=file_b_id,
                            version_number=1,
                            ifc_schema="IFC4",
                            sha256="b" * 64,
                            is_active=True,
                            geometry_status="ready",
                        ),
                    ]
                )
                await s.flush()
                s.add_all(
                    [
                        BIMProcessingJob(
                            id=job_a_id,
                            project_id=proj_a_id,
                            bim_model_version_id=ver_a_id,
                            status=BIMProcessingJobStatus.SUCCEEDED,
                        ),
                        BIMProcessingJob(
                            id=job_b_id,
                            project_id=proj_b_id,
                            bim_model_version_id=ver_b_id,
                            status=BIMProcessingJobStatus.SUCCEEDED,
                        ),
                        BIMStorey(id=storey_a_id, bim_model_version_id=ver_a_id, global_id=f"SA_{run_tag}", name="L1"),
                        BIMStorey(id=storey_b_id, bim_model_version_id=ver_b_id, global_id=f"SB_{run_tag}", name="L1"),
                    ]
                )
                await s.flush()
                s.add_all(
                    [
                        BIMElement(
                            id=uuid4(),
                            bim_model_version_id=ver_a_id,
                            storey_id=storey_a_id,
                            global_id=el_a_gid,
                            ifc_class="IfcWall",
                            name="Wall A",
                            properties_json={"LoadBearing": True},
                        ),
                        BIMElement(
                            id=uuid4(),
                            bim_model_version_id=ver_b_id,
                            storey_id=storey_b_id,
                            global_id=el_b_gid,
                            ifc_class="IfcWall",
                            name="Wall B",
                        ),
                    ]
                )
                await s.commit()

            with tempfile.TemporaryDirectory() as tmp:
                upload_dir = Path(tmp) / "uploads"
                processed_dir = Path(tmp) / "processed"
                (processed_dir / str(ver_a_id)).mkdir(parents=True)
                (processed_dir / str(ver_b_id)).mkdir(parents=True)
                glb_bytes = struct.pack("<4sII", b"glTF", 2, 20) + struct.pack("<II", 0, 0x4E4F534A)
                (processed_dir / str(ver_a_id) / "model.glb").write_bytes(glb_bytes)
                (processed_dir / str(ver_b_id) / "model.glb").write_bytes(glb_bytes)

                app.dependency_overrides[get_db] = _override_get_db
                app.dependency_overrides[get_current_user] = _override_get_user
                try:
                    with (
                        patch.object(bim_routes, "UPLOAD_DIR", upload_dir),
                        patch.object(bim_routes, "BIM_PROCESSED_DIR", processed_dir),
                    ):
                        client = TestClient(app, raise_server_exceptions=False)
                        ifc_payload = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"

                        # 1. All 4 roles on Project A can READ + download GLB.
                        for role_key in ("owner_a", "admin_a", "eng_a", "viewer_a"):
                            active_user["user"] = users[role_key]
                            self.assertEqual(client.get(f"/api/v1/projects/{proj_a_id}/bim/models").status_code, 200)
                            self.assertEqual(client.get(f"/api/v1/bim/models/{model_a_id}").status_code, 200)
                            self.assertEqual(client.get(f"/api/v1/bim/models/{model_a_id}/versions").status_code, 200)
                            self.assertEqual(client.get(f"/api/v1/bim/versions/{ver_a_id}").status_code, 200)
                            self.assertEqual(client.get(f"/api/v1/bim/jobs/{job_a_id}").status_code, 200)
                            self.assertEqual(client.get(f"/api/v1/bim/versions/{ver_a_id}/storeys").status_code, 200)
                            self.assertEqual(client.get(f"/api/v1/bim/versions/{ver_a_id}/elements").status_code, 200)
                            self.assertEqual(client.get(f"/api/v1/bim/versions/{ver_a_id}/elements/{el_a_gid}").status_code, 200)
                            geom = client.get(f"/api/v1/bim/versions/{ver_a_id}/geometry")
                            self.assertEqual(geom.status_code, 200)
                            self.assertEqual(geom.headers.get("content-type"), "model/gltf-binary")
                            self.assertIn("private", geom.headers.get("cache-control", ""))

                        # 2. Cross-version storey filter rejected (400).
                        active_user["user"] = users["owner_a"]
                        self.assertEqual(
                            client.get(f"/api/v1/bim/versions/{ver_a_id}/elements?storey_id={storey_b_id}").status_code,
                            400,
                        )

                        # 3. Upload RBAC: viewer denied (403); engineer/admin/owner allowed (202).
                        active_user["user"] = users["viewer_a"]
                        self.assertEqual(
                            client.post(
                                f"/api/v1/projects/{proj_a_id}/bim/models",
                                files={"file": ("v.ifc", ifc_payload, "application/octet-stream")},
                            ).status_code,
                            403,
                        )
                        active_user["user"] = users["eng_a"]
                        self.assertEqual(
                            client.post(
                                f"/api/v1/bim/models/{model_a_id}/versions",
                                files={"file": ("v2.ifc", ifc_payload, "application/octet-stream")},
                            ).status_code,
                            202,
                        )

                        # 4. Delete RBAC: viewer & engineer denied (403).
                        for deny_key in ("viewer_a", "eng_a"):
                            active_user["user"] = users[deny_key]
                            self.assertEqual(client.delete(f"/api/v1/bim/models/{model_a_id}").status_code, 403)

                        # 5. Cross-project isolation: owner_a cannot access/delete ANY Project B resource.
                        active_user["user"] = users["owner_a"]
                        for url in (
                            f"/api/v1/bim/models/{model_b_id}",
                            f"/api/v1/bim/models/{model_b_id}/versions",
                            f"/api/v1/bim/versions/{ver_b_id}",
                            f"/api/v1/bim/jobs/{job_b_id}",
                            f"/api/v1/bim/versions/{ver_b_id}/geometry",
                            f"/api/v1/bim/versions/{ver_b_id}/storeys",
                            f"/api/v1/bim/versions/{ver_b_id}/elements",
                            f"/api/v1/bim/versions/{ver_b_id}/elements/{el_b_gid}",
                        ):
                            self.assertIn(client.get(url).status_code, (403, 404), f"Expected deny on {url}")
                        self.assertIn(client.delete(f"/api/v1/bim/models/{model_b_id}").status_code, (403, 404))

                        # 6. Admin can delete Project A model (204).
                        active_user["user"] = users["admin_a"]
                        self.assertEqual(client.delete(f"/api/v1/bim/models/{model_a_id}").status_code, 204)
                finally:
                    app.dependency_overrides.clear()
        finally:
            try:
                if cleanup and sf is not None:
                    async with sf() as cs:
                        await cs.execute(delete(BIMModel).where(BIMModel.id.in_([model_a_id, model_b_id])))
                        await cs.execute(delete(ProjectFile).where(ProjectFile.project_id.in_([proj_a_id, proj_b_id])))
                        await cs.execute(delete(Project).where(Project.id.in_([proj_a_id, proj_b_id])))
                        await cs.execute(delete(User).where(User.id.in_(list(user_ids.values()))))
                        await cs.commit()
            finally:
                if engine is not None:
                    await engine.dispose()


if __name__ == "__main__":
    unittest.main()
