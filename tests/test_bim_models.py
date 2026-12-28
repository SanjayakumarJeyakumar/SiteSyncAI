from datetime import datetime, timedelta, timezone
import unittest
from uuid import uuid4

from backend.models.bim import (
    BIMElement,
    BIMModel,
    BIMModelVersion,
    BIMProcessingJob,
    BIMProcessingJobStatus,
    BIMStorey,
    validate_bim_job_transition,
)


class TestBIMModelMetadata(unittest.TestCase):
    def test_tables_and_constraints_registered(self):
        self.assertEqual(BIMModel.__tablename__, "bim_models")
        self.assertEqual(BIMModelVersion.__tablename__, "bim_model_versions")
        self.assertEqual(BIMProcessingJob.__tablename__, "bim_processing_jobs")
        self.assertEqual(BIMStorey.__tablename__, "bim_storeys")
        self.assertEqual(BIMElement.__tablename__, "bim_elements")

        version_indexes = {idx.name for idx in BIMModelVersion.__table__.indexes}
        self.assertIn("uq_bim_model_versions_active_per_model", version_indexes)

        version_constraints = {c.name for c in BIMModelVersion.__table__.constraints}
        self.assertIn("uq_bim_model_versions_model_version_number", version_constraints)
        self.assertIn("ck_bim_model_versions_version_number_positive", version_constraints)
        self.assertIn("ck_bim_model_versions_element_count_non_negative", version_constraints)
        self.assertIn("ck_bim_model_versions_storey_count_non_negative", version_constraints)

        element_constraints = {c.name for c in BIMElement.__table__.constraints}
        self.assertIn("uq_bim_elements_version_global_id", element_constraints)
        self.assertIn("ck_bim_elements_global_id_non_empty", element_constraints)

        storey_constraints = {c.name for c in BIMStorey.__table__.constraints}
        self.assertIn("uq_bim_storeys_version_global_id", storey_constraints)
        self.assertIn("ck_bim_storeys_global_id_non_empty", storey_constraints)

        job_constraints = {c.name for c in BIMProcessingJob.__table__.constraints}
        self.assertIn("ck_bim_processing_jobs_attempts_non_negative", job_constraints)
        self.assertIn("ck_bim_processing_jobs_max_attempts_positive", job_constraints)
        self.assertIn("ck_bim_processing_jobs_attempts_within_max", job_constraints)

    def test_missing_properties_and_quantities_default_none(self):
        el = BIMElement(
            bim_model_version_id=uuid4(),
            global_id="2O2Fr$t4X7Zf8NOew3FLOH",
            ifc_class="IfcWall",
        )
        self.assertIsNone(el.properties_json)
        self.assertIsNone(el.quantities_json)
        self.assertIsNone(el.bbox_json)
        self.assertIsNone(el.storey_id)


class TestBIMProcessingJobStateMachine(unittest.TestCase):
    def _make_job(self, **kwargs):
        defaults = {
            "id": uuid4(),
            "project_id": uuid4(),
            "bim_model_version_id": uuid4(),
            "status": BIMProcessingJobStatus.QUEUED,
            "attempts": 0,
            "max_attempts": 3,
        }
        defaults.update(kwargs)
        return BIMProcessingJob(**defaults)

    def test_valid_transitions_and_timestamps(self):
        now = datetime.now(timezone.utc)
        job = self._make_job()

        job.transition_to(
            BIMProcessingJobStatus.PROCESSING,
            worker_id="bim-worker-1",
            lease_expires_at=now + timedelta(minutes=5),
            at=now,
        )
        self.assertEqual(job.status, BIMProcessingJobStatus.PROCESSING)
        self.assertEqual(job.attempts, 1)
        self.assertEqual(job.worker_id, "bim-worker-1")
        self.assertEqual(job.started_at, now)
        self.assertIsNotNone(job.updated_at.tzinfo)

        job.transition_to(BIMProcessingJobStatus.QUEUED, error_code="TEMP_ERR", at=now)
        self.assertEqual(job.status, BIMProcessingJobStatus.QUEUED)
        self.assertIsNone(job.worker_id)
        self.assertIsNone(job.lease_expires_at)
        self.assertEqual(job.error_code, "TEMP_ERR")

        job.transition_to(
            BIMProcessingJobStatus.PROCESSING,
            worker_id="bim-worker-2",
            lease_expires_at=now + timedelta(minutes=5),
            at=now,
        )
        job.transition_to(BIMProcessingJobStatus.SUCCEEDED, at=now)
        self.assertEqual(job.status, BIMProcessingJobStatus.SUCCEEDED)
        self.assertEqual(job.completed_at, now)
        self.assertIsNone(job.error_code)

    def test_terminal_states_and_invalid_transitions_rejected(self):
        job = self._make_job(status=BIMProcessingJobStatus.SUCCEEDED, attempts=1)
        with self.assertRaises(ValueError):
            job.transition_to(BIMProcessingJobStatus.PROCESSING, worker_id="w1", lease_expires_at=datetime.now(timezone.utc))

        with self.assertRaises(ValueError):
            validate_bim_job_transition(
                BIMProcessingJobStatus.PROCESSING,
                BIMProcessingJobStatus.QUEUED,
                attempts=3,
                max_attempts=3,
            )

        qjob = self._make_job()
        with self.assertRaises(ValueError):
            qjob.transition_to(
                BIMProcessingJobStatus.PROCESSING,
                worker_id="",
                lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
            )
        with self.assertRaises(ValueError):
            qjob.transition_to(
                BIMProcessingJobStatus.PROCESSING,
                worker_id="bim-worker-1",
                lease_expires_at=datetime(2026, 1, 1),  # naive
            )


import os


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires dedicated TEST_DATABASE_URL pointing to sitesyncai_concurrency_test.",
)
class TestBIMPostgreSQLIntegration(unittest.IsolatedAsyncioTestCase):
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

    async def test_constraints_cascades_and_active_version_lifecycle(self):
        from sqlalchemy import delete, select, text
        from sqlalchemy.exc import IntegrityError

        from backend.models.project import Project
        from backend.models.project_file import ProjectFile, ProjectFileType
        from backend.models.user import User

        engine = None
        sf = None
        cleanup_allowed = False
        run_tag = uuid4().hex[:10]
        user_id = uuid4()
        project_id = uuid4()
        file_1_id = uuid4()
        file_2_id = uuid4()
        model_id = uuid4()
        v1_id = uuid4()
        v2_id = uuid4()
        storey_id = uuid4()
        sha = "a" * 64

        try:
            engine, sf = await self._create_verified_engine()
            cleanup_allowed = True

            # Verify all 5 tables exist in public schema.
            async with sf() as s:
                tables = set(
                    (
                        await s.execute(
                            text(
                                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                            )
                        )
                    ).scalars().all()
                )
                for expected in (
                    "bim_models",
                    "bim_model_versions",
                    "bim_processing_jobs",
                    "bim_storeys",
                    "bim_elements",
                ):
                    self.assertIn(expected, tables)

                s.add_all(
                    [
                        User(
                            id=user_id,
                            google_id=f"bim-test-{run_tag}",
                            email=f"bim-{run_tag}@example.test",
                            full_name="BIM Test User",
                            is_active=True,
                            email_verified=True,
                        ),
                        Project(
                            id=project_id,
                            project_name=f"bim-test-{run_tag}",
                            owner_id=user_id,
                        ),
                        ProjectFile(
                            id=file_1_id,
                            project_id=project_id,
                            uploaded_by=user_id,
                            original_filename="m1.ifc",
                            stored_filename=f"{file_1_id}.ifc",
                            file_type=ProjectFileType.BIM,
                            file_format="ifc",
                            mime_type="application/octet-stream",
                            storage_path=f"/nonexistent/{file_1_id}.ifc",
                            file_size=100,
                        ),
                        ProjectFile(
                            id=file_2_id,
                            project_id=project_id,
                            uploaded_by=user_id,
                            original_filename="m2.ifc",
                            stored_filename=f"{file_2_id}.ifc",
                            file_type=ProjectFileType.BIM,
                            file_format="ifc",
                            mime_type="application/octet-stream",
                            storage_path=f"/nonexistent/{file_2_id}.ifc",
                            file_size=100,
                        ),
                    ]
                )
                await s.flush()
                s.add(
                    BIMModel(
                        id=model_id,
                        project_id=project_id,
                        name="Test Building",
                        created_by=user_id,
                    )
                )
                await s.flush()
                s.add_all(
                    [
                        BIMModelVersion(
                            id=v1_id,
                            bim_model_id=model_id,
                            project_file_id=file_1_id,
                            version_number=1,
                            ifc_schema="IFC4",
                            sha256=sha,
                            is_active=True,
                        ),
                        BIMModelVersion(
                            id=v2_id,
                            bim_model_id=model_id,
                            project_file_id=file_2_id,
                            version_number=2,
                            ifc_schema="IFC4",
                            sha256=sha,
                            is_active=False,
                        ),
                    ]
                )
                await s.commit()

            # Duplicate active version rejected.
            async with sf() as s:
                s.add(
                    BIMModelVersion(
                        id=uuid4(),
                        bim_model_id=model_id,
                        project_file_id=file_2_id,
                        version_number=3,
                        sha256=sha,
                        is_active=True,
                    )
                )
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # Duplicate version number rejected.
            async with sf() as s:
                s.add(
                    BIMModelVersion(
                        id=uuid4(),
                        bim_model_id=model_id,
                        project_file_id=file_2_id,
                        version_number=1,
                        sha256=sha,
                        is_active=False,
                    )
                )
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # Switch active version transactionally.
            async with sf() as s:
                v1 = await s.get(BIMModelVersion, v1_id)
                v2 = await s.get(BIMModelVersion, v2_id)
                v1.is_active = False
                await s.flush()
                v2.is_active = True
                await s.commit()

            # Empty and whitespace-only GlobalId rejected on storey and element.
            for bad_gid in ("", "   "):
                async with sf() as s:
                    s.add(
                        BIMStorey(
                            id=uuid4(),
                            bim_model_version_id=v1_id,
                            global_id=bad_gid,
                        )
                    )
                    with self.assertRaises(IntegrityError):
                        await s.commit()
                    await s.rollback()

                async with sf() as s:
                    s.add(
                        BIMElement(
                            id=uuid4(),
                            bim_model_version_id=v1_id,
                            global_id=bad_gid,
                            ifc_class="IfcWall",
                        )
                    )
                    with self.assertRaises(IntegrityError):
                        await s.commit()
                    await s.rollback()

            # Valid storey + element, same GlobalId allowed across versions, duplicate rejected within same version.
            el_id = uuid4()
            async with sf() as s:
                s.add(
                    BIMStorey(
                        id=storey_id,
                        bim_model_version_id=v1_id,
                        global_id="STOREY_GID_1",
                        name="Level 1",
                        elevation=0.0,
                    )
                )
                await s.flush()
                s.add_all(
                    [
                        BIMElement(
                            id=el_id,
                            bim_model_version_id=v1_id,
                            storey_id=storey_id,
                            global_id="WALL_GID_1",
                            ifc_class="IfcWall",
                            properties_json={"LoadBearing": True},
                            quantities_json={"GrossArea": 12.5},
                        ),
                        BIMElement(
                            id=uuid4(),
                            bim_model_version_id=v2_id,
                            global_id="WALL_GID_1",
                            ifc_class="IfcWall",
                        ),
                    ]
                )
                await s.commit()

            async with sf() as s:
                s.add(
                    BIMElement(
                        id=uuid4(),
                        bim_model_version_id=v1_id,
                        global_id="WALL_GID_1",
                        ifc_class="IfcWall",
                    )
                )
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # BIMStorey deletion sets element.storey_id to NULL.
            async with sf() as s:
                await s.execute(delete(BIMStorey).where(BIMStorey.id == storey_id))
                await s.commit()
                el = await s.get(BIMElement, el_id)
                self.assertIsNotNone(el)
                self.assertIsNone(el.storey_id)

            # BIMProcessingJob constraint: attempts > max_attempts rejected.
            async with sf() as s:
                s.add(
                    BIMProcessingJob(
                        id=uuid4(),
                        project_id=project_id,
                        bim_model_version_id=v1_id,
                        attempts=4,
                        max_attempts=3,
                    )
                )
                with self.assertRaises(IntegrityError):
                    await s.commit()
                await s.rollback()

            # ProjectFile deletion cascades to BIMModelVersion.
            async with sf() as s:
                await s.execute(delete(ProjectFile).where(ProjectFile.id == file_1_id))
                await s.commit()
                v1_after = (
                    await s.execute(
                        select(BIMModelVersion).where(BIMModelVersion.id == v1_id)
                    )
                ).scalar_one_or_none()
                self.assertIsNone(v1_after)
        finally:
            try:
                if cleanup_allowed and sf is not None:
                    async with sf() as cs:
                        await cs.execute(delete(BIMModel).where(BIMModel.id == model_id))
                        await cs.execute(delete(ProjectFile).where(ProjectFile.id.in_([file_1_id, file_2_id])))
                        await cs.execute(delete(Project).where(Project.id == project_id))
                        await cs.execute(delete(User).where(User.id == user_id))
                        await cs.commit()
            finally:
                if engine is not None:
                    await engine.dispose()


if __name__ == "__main__":
    unittest.main()
