import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from PIL import Image
from starlette.datastructures import Headers

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

import backend.api.routes.projects as projects_routes
import backend.main as main_module
from backend.models.project_member import ProjectRole
from backend.schemas.construction_zone import ConstructionZoneCreate, ConstructionZoneUpdate
from backend.schemas.inspection import InspectionCreate
from backend.services.project_service import (
    PROJECT_ADMIN_ROLES,
    PROJECT_OWNER_ROLES,
    PROJECT_WRITE_ROLES,
    delete_project,
    require_project_role,
)


def _make_png_upload(filename: str = "site.png") -> UploadFile:
    buf = BytesIO()
    Image.new("RGB", (16, 16), color="blue").save(buf, format="PNG")
    return UploadFile(
        filename=filename,
        file=BytesIO(buf.getvalue()),
        headers=Headers({"content-type": "image/png"}),
    )


class TestRequireProjectRoleHelper(unittest.IsolatedAsyncioTestCase):
    async def test_non_member_receives_404(self):
        with patch(
            "backend.services.project_service.get_project_role",
            AsyncMock(return_value=None),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await require_project_role(AsyncMock(), uuid4(), uuid4(), PROJECT_WRITE_ROLES)
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_viewer_and_unknown_role_receive_403_for_write(self):
        for bad_role in (ProjectRole.VIEWER, "unknown_role"):
            with self.subTest(role=bad_role):
                with patch(
                    "backend.services.project_service.get_project_role",
                    AsyncMock(return_value=bad_role),
                ):
                    with self.assertRaises(HTTPException) as ctx:
                        await require_project_role(AsyncMock(), uuid4(), uuid4(), PROJECT_WRITE_ROLES)
                self.assertEqual(ctx.exception.status_code, 403)

    async def test_owner_admin_and_engineer_allowed_for_write(self):
        for role in ("owner", ProjectRole.ADMIN, ProjectRole.ENGINEER):
            with self.subTest(role=role):
                with patch(
                    "backend.services.project_service.get_project_role",
                    AsyncMock(return_value=role),
                ):
                    result = await require_project_role(
                        AsyncMock(), uuid4(), uuid4(), PROJECT_WRITE_ROLES
                    )
                self.assertEqual(result, role)

    async def test_engineer_rejected_for_admin_and_owner_only(self):
        for allowed in (PROJECT_ADMIN_ROLES, PROJECT_OWNER_ROLES):
            with patch(
                "backend.services.project_service.get_project_role",
                AsyncMock(return_value=ProjectRole.ENGINEER),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    await require_project_role(AsyncMock(), uuid4(), uuid4(), allowed)
            self.assertEqual(ctx.exception.status_code, 403)


class TestEndpointRBACAndIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_viewer_cannot_upload_image(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        with (
            patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
            patch(
                "backend.services.project_service.get_project_role",
                AsyncMock(return_value=ProjectRole.VIEWER),
            ),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=_make_png_upload(),
                    db=AsyncMock(),
                    current_user=user,
                )
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("Viewers cannot upload", ctx.exception.detail)

    async def test_engineer_can_upload_image_past_rbac_gate(self):
        project = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())
        # Pass an unsupported content-type to verify RBAC lets ENGINEER reach
        # upload format validation (415) rather than failing with 403.
        bad_file = UploadFile(
            filename="bad.txt",
            file=BytesIO(b"hello"),
            headers=Headers({"content-type": "text/plain"}),
        )
        with (
            patch.object(main_module, "get_project_by_id", AsyncMock(return_value=project)),
            patch(
                "backend.services.project_service.get_project_role",
                AsyncMock(return_value=ProjectRole.ENGINEER),
            ),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await main_module.upload_construction_image(
                    project_id=str(project.id),
                    file=bad_file,
                    db=AsyncMock(),
                    current_user=user,
                )
        self.assertEqual(ctx.exception.status_code, 415)

    async def test_viewer_cannot_create_inspection(self):
        project_id = uuid4()
        user = SimpleNamespace(id=uuid4())
        payload = InspectionCreate(image_id=uuid4())
        with patch(
            "backend.services.project_service.get_project_role",
            AsyncMock(return_value=ProjectRole.VIEWER),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await projects_routes.create_project_inspection_endpoint(
                    project_id=project_id,
                    inspection_data=payload,
                    db=AsyncMock(),
                    current_user=user,
                )
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_viewer_and_engineer_cannot_manage_zones(self):
        project_id = uuid4()
        zone_id = uuid4()
        user = SimpleNamespace(id=uuid4())

        for role in (ProjectRole.VIEWER, ProjectRole.ENGINEER):
            with self.subTest(role=role):
                with patch(
                    "backend.services.project_service.get_project_role",
                    AsyncMock(return_value=role),
                ):
                    with self.assertRaises(HTTPException) as c1:
                        await projects_routes.create_project_zone_endpoint(
                            project_id=project_id,
                            zone_data=ConstructionZoneCreate(name="Zone A"),
                            db=AsyncMock(),
                            current_user=user,
                        )
                    self.assertEqual(c1.exception.status_code, 403)

                    with self.assertRaises(HTTPException) as c2:
                        await projects_routes.update_project_zone_endpoint(
                            project_id=project_id,
                            zone_id=zone_id,
                            zone_data=ConstructionZoneUpdate(name="Zone B"),
                            db=AsyncMock(),
                            current_user=user,
                        )
                    self.assertEqual(c2.exception.status_code, 403)

                    with self.assertRaises(HTTPException) as c3:
                        await projects_routes.delete_project_zone_endpoint(
                            project_id=project_id,
                            zone_id=zone_id,
                            db=AsyncMock(),
                            current_user=user,
                        )
                    self.assertEqual(c3.exception.status_code, 403)

    async def test_viewer_can_list_images_zones_and_inspections(self):
        project_id = uuid4()
        project = SimpleNamespace(id=project_id)
        user = SimpleNamespace(id=uuid4())

        empty_result = MagicMock()
        empty_scalars = MagicMock()
        empty_scalars.all.return_value = []
        empty_result.scalars.return_value = empty_scalars
        empty_result.all.return_value = []
        db = MagicMock()
        db.execute = AsyncMock(return_value=empty_result)

        with patch.object(projects_routes, "get_project_by_id", AsyncMock(return_value=project)):
            self.assertEqual(
                await projects_routes.get_project_images_endpoint(project_id, db, user),
                [],
            )
            self.assertEqual(
                await projects_routes.list_project_zones_endpoint(project_id, db, user),
                [],
            )
            self.assertEqual(
                await projects_routes.list_project_inspections_endpoint(project_id, db, user),
                [],
            )

    async def test_non_owner_cannot_delete_project(self):
        # delete_project queries Project.id == project_id AND Project.owner_id == user_id
        # Returning None enforces that admins, engineers, and viewers cannot delete.
        res = MagicMock()
        res.scalar_one_or_none.return_value = None
        db = MagicMock()
        db.execute = AsyncMock(return_value=res)
        db.delete = AsyncMock()
        db.commit = AsyncMock()

        deleted = await delete_project(db, uuid4(), uuid4())
        self.assertFalse(deleted)
        db.delete.assert_not_awaited()

    async def test_cross_project_image_and_zone_rejected_on_inspection_create(self):
        project_a = uuid4()
        user = SimpleNamespace(id=uuid4())

        # Case 1: Image belongs to Project B -> query scoped by project_a returns None -> 404
        missing_img_res = MagicMock()
        missing_img_res.scalar_one_or_none.return_value = None
        db1 = MagicMock()
        db1.execute = AsyncMock(return_value=missing_img_res)

        with patch(
            "backend.services.project_service.get_project_role",
            AsyncMock(return_value="owner"),
        ):
            with self.assertRaises(HTTPException) as ctx1:
                await projects_routes.create_project_inspection_endpoint(
                    project_id=project_a,
                    inspection_data=InspectionCreate(image_id=uuid4()),
                    db=db1,
                    current_user=user,
                )
        self.assertEqual(ctx1.exception.status_code, 404)
        self.assertEqual(ctx1.exception.detail, "Image not found.")

        # Case 2: Image in Project A, zone belongs to Project B -> 404
        img_res = MagicMock()
        img_res.scalar_one_or_none.return_value = SimpleNamespace(id=uuid4(), project_id=project_a)
        missing_zone_res = MagicMock()
        missing_zone_res.scalar_one_or_none.return_value = None
        db2 = MagicMock()
        db2.execute = AsyncMock(side_effect=[img_res, missing_zone_res])

        with patch(
            "backend.services.project_service.get_project_role",
            AsyncMock(return_value="owner"),
        ):
            with self.assertRaises(HTTPException) as ctx2:
                await projects_routes.create_project_inspection_endpoint(
                    project_id=project_a,
                    inspection_data=InspectionCreate(image_id=uuid4(), zone_id=uuid4()),
                    db=db2,
                    current_user=user,
                )
        self.assertEqual(ctx2.exception.status_code, 404)
        self.assertEqual(ctx2.exception.detail, "Construction zone not found.")

    async def test_cross_project_image_analysis_and_overlay_denied(self):
        project_b = uuid4()
        image_b = uuid4()
        user_a = SimpleNamespace(id=uuid4())

        with patch.object(projects_routes, "get_project_by_id", AsyncMock(return_value=None)):
            for fn in (
                projects_routes.get_project_image_file_endpoint,
                projects_routes.get_project_image_analysis_endpoint,
                projects_routes.get_project_image_overlay_endpoint,
            ):
                with self.subTest(endpoint=fn.__name__):
                    with self.assertRaises(HTTPException) as ctx:
                        await fn(project_b, image_b, AsyncMock(), user_a)
                    self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
