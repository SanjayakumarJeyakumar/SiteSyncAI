import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from sqlalchemy import inspect as sa_inspect

# Ensure importing backend modules works without requiring a live database.
os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

import backend.services.project_service as project_service
from backend.models.construction_zone import ConstructionZone
from backend.models.inspection import Inspection
from backend.models.project import Project
from backend.models.project_file import ProjectFile
from backend.models.project_invitation import ProjectInvitation
from backend.models.project_member import ProjectMember
from backend.models.user import User


def _fk_ondelete(model, column_name: str) -> str | None:
    col = model.__table__.c[column_name]
    fks = list(col.foreign_keys)
    assert len(fks) == 1, f"Expected 1 FK on {model.__tablename__}.{column_name}"
    return fks[0].ondelete


class TestProjectCascadeConfiguration(unittest.TestCase):
    def test_project_orm_relationships_align_with_db_cascade(self):
        mapper = sa_inspect(Project)

        memberships_rel = mapper.relationships["memberships"]
        self.assertTrue(memberships_rel.cascade.delete)
        self.assertTrue(memberships_rel.cascade.delete_orphan)
        self.assertTrue(memberships_rel.passive_deletes)

        files_rel = mapper.relationships["files"]
        self.assertTrue(files_rel.cascade.delete)
        self.assertTrue(files_rel.cascade.delete_orphan)
        self.assertTrue(files_rel.passive_deletes)

        # Deleting a project must never cascade-delete the User owner.
        owner_rel = mapper.relationships["owner"]
        self.assertFalse(owner_rel.cascade.delete)
        self.assertFalse(owner_rel.cascade.delete_orphan)

    def test_user_relationships_do_not_cascade_delete_projects_or_users(self):
        user_mapper = sa_inspect(User)
        for rel_name in ("owned_projects", "project_memberships", "uploaded_files"):
            rel = user_mapper.relationships[rel_name]
            self.assertFalse(rel.cascade.delete, rel_name)
            self.assertFalse(rel.cascade.delete_orphan, rel_name)

    def test_database_foreign_key_ondelete_semantics_preserved(self):
        self.assertEqual(_fk_ondelete(Project, "owner_id"), "RESTRICT")
        self.assertEqual(_fk_ondelete(ProjectMember, "project_id"), "CASCADE")
        self.assertEqual(_fk_ondelete(ProjectMember, "user_id"), "CASCADE")
        self.assertEqual(_fk_ondelete(ProjectFile, "project_id"), "CASCADE")
        self.assertEqual(_fk_ondelete(ProjectFile, "uploaded_by"), "SET NULL")
        self.assertEqual(_fk_ondelete(Inspection, "project_id"), "CASCADE")
        self.assertEqual(_fk_ondelete(Inspection, "image_id"), "CASCADE")
        self.assertEqual(_fk_ondelete(Inspection, "zone_id"), "SET NULL")
        self.assertEqual(_fk_ondelete(ConstructionZone, "project_id"), "CASCADE")
        self.assertEqual(_fk_ondelete(ProjectInvitation, "project_id"), "CASCADE")
        self.assertEqual(_fk_ondelete(ProjectInvitation, "invited_by"), "SET NULL")


class TestDeleteProjectService(unittest.IsolatedAsyncioTestCase):
    def _make_db(self, project_row, storage_paths: list[str]):
        project_res = MagicMock()
        project_res.scalar_one_or_none.return_value = project_row

        paths_res = MagicMock()
        paths_scalars = MagicMock()
        paths_scalars.all.return_value = storage_paths
        paths_res.scalars.return_value = paths_scalars

        db = MagicMock()
        db.execute = AsyncMock(side_effect=[project_res, paths_res])
        db.delete = AsyncMock()
        db.commit = AsyncMock()
        db.rollback = AsyncMock()
        return db

    async def test_delete_empty_project(self):
        project_id = uuid4()
        owner_id = uuid4()
        project = SimpleNamespace(id=project_id, owner_id=owner_id)
        db = self._make_db(project, [])

        deleted = await project_service.delete_project(db, project_id, owner_id)

        self.assertTrue(deleted)
        db.delete.assert_awaited_once_with(project)
        db.commit.assert_awaited_once()

    async def test_delete_non_owned_or_missing_project_returns_false(self):
        project_id = uuid4()
        user_id = uuid4()
        db = self._make_db(None, [])

        deleted = await project_service.delete_project(db, project_id, user_id)

        self.assertFalse(deleted)
        db.delete.assert_not_awaited()
        db.commit.assert_not_awaited()

    async def test_delete_project_removes_only_its_storage_after_commit(self):
        project_id = uuid4()
        owner_id = uuid4()
        project = SimpleNamespace(id=project_id, owner_id=owner_id)
        img_a_stem = str(uuid4())
        img_other_stem = str(uuid4())

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)

            # Target project files
            src_a = uploads_dir / f"{img_a_stem}.jpg"
            src_a.write_bytes(b"proj-a")
            proc_a = processed_dir / img_a_stem
            proc_a.mkdir()
            (proc_a / "annotated_image.jpg").write_bytes(b"ann-a")

            # Other project files (must remain untouched)
            src_other = uploads_dir / f"{img_other_stem}.jpg"
            src_other.write_bytes(b"proj-other")
            proc_other = processed_dir / img_other_stem
            proc_other.mkdir()
            (proc_other / "results.json").write_text("{}", encoding="utf-8")

            events: list[str] = []
            db = self._make_db(project, [str(src_a)])

            async def commit_and_assert_files_still_present():
                events.append("commit")
                self.assertTrue(src_a.is_file())
                self.assertTrue(proc_a.is_dir())

            db.commit = AsyncMock(side_effect=commit_and_assert_files_still_present)

            with (
                patch.object(project_service, "UPLOAD_DIR", uploads_dir),
                patch.object(project_service, "PROCESSED_DIR", processed_dir),
            ):
                deleted = await project_service.delete_project(db, project_id, owner_id)

            self.assertTrue(deleted)
            self.assertEqual(events, ["commit"])
            self.assertFalse(src_a.exists())
            self.assertFalse(proc_a.exists())
            # Other project's artifacts untouched
            self.assertTrue(src_other.is_file())
            self.assertTrue((proc_other / "results.json").is_file())

    async def test_commit_failure_preserves_all_storage_files(self):
        project_id = uuid4()
        owner_id = uuid4()
        project = SimpleNamespace(id=project_id, owner_id=owner_id)
        img_stem = str(uuid4())

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)

            src = uploads_dir / f"{img_stem}.png"
            src.write_bytes(b"keep-me")
            proc = processed_dir / img_stem
            proc.mkdir()
            (proc / "results.json").write_text("{}", encoding="utf-8")

            db = self._make_db(project, [str(src)])
            db.commit = AsyncMock(side_effect=RuntimeError("db commit failed"))

            with (
                patch.object(project_service, "UPLOAD_DIR", uploads_dir),
                patch.object(project_service, "PROCESSED_DIR", processed_dir),
            ):
                with self.assertRaises(RuntimeError):
                    await project_service.delete_project(db, project_id, owner_id)

            self.assertTrue(src.is_file())
            self.assertTrue((proc / "results.json").is_file())

    async def test_storage_cleanup_failure_logs_without_failing_committed_delete(self):
        project_id = uuid4()
        owner_id = uuid4()
        project = SimpleNamespace(id=project_id, owner_id=owner_id)
        img_stem = str(uuid4())

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)

            src = uploads_dir / f"{img_stem}.jpg"
            src.write_bytes(b"src")
            proc = processed_dir / img_stem
            proc.mkdir()
            (proc / "annotated_image.jpg").write_bytes(b"ann")

            db = self._make_db(project, [str(src)])

            with (
                patch.object(project_service, "UPLOAD_DIR", uploads_dir),
                patch.object(project_service, "PROCESSED_DIR", processed_dir),
                patch.object(project_service.shutil, "rmtree", side_effect=PermissionError("locked")),
                self.assertLogs(project_service.logger.name, level="ERROR") as log_ctx,
            ):
                deleted = await project_service.delete_project(db, project_id, owner_id)

            self.assertTrue(deleted)
            db.commit.assert_awaited_once()
            self.assertFalse(src.exists())
            self.assertTrue(proc.exists())
            self.assertIn("Could not remove deleted project processed directory", "\n".join(log_ctx.output))

    async def test_out_of_root_storage_path_is_never_deleted(self):
        project_id = uuid4()
        owner_id = uuid4()
        project = SimpleNamespace(id=project_id, owner_id=owner_id)

        with tempfile.TemporaryDirectory() as tmp:
            uploads_dir = Path(tmp) / "storage" / "uploads"
            processed_dir = Path(tmp) / "storage" / "processed"
            outside_dir = Path(tmp) / "outside"
            uploads_dir.mkdir(parents=True)
            processed_dir.mkdir(parents=True)
            outside_dir.mkdir(parents=True)

            outside_file = outside_dir / "precious.txt"
            outside_file.write_text("do not delete", encoding="utf-8")

            db = self._make_db(project, [str(outside_file)])

            with (
                patch.object(project_service, "UPLOAD_DIR", uploads_dir),
                patch.object(project_service, "PROCESSED_DIR", processed_dir),
                self.assertLogs(project_service.logger.name, level="WARNING"),
            ):
                deleted = await project_service.delete_project(db, project_id, owner_id)

            self.assertTrue(deleted)
            self.assertTrue(outside_file.is_file())


if __name__ == "__main__":
    unittest.main()
