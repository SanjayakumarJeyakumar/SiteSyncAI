import asyncio
from datetime import timedelta
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from uuid import uuid4

from backend.models.bim import (
    BIMElement,
    BIMModel,
    BIMModelVersion,
    BIMProcessingJob,
    BIMProcessingJobStatus,
    BIMStorey,
)
from backend.services import bim_job_service as job_service
from backend.services.ifc_processing_service import IFCProcessingError
from backend.worker import bim_worker as worker_module

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "datasets" / "bim_samples"
ARCH_SAMPLE = SAMPLES_DIR / "Building-Architecture.ifc"
STRUCT_SAMPLE = SAMPLES_DIR / "Building-Structural.ifc"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().lower()


class TestBIMWorkerUnit(unittest.TestCase):
    def test_validate_ifc_file_path_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "uploads"
            root.mkdir()
            valid = root / "sample.ifc"
            valid.write_bytes(b"ISO-10303-21;\nEND-ISO-10303-21;\n")
            sha = _sha256_file(valid)

            resolved = worker_module.validate_ifc_file_path(
                str(valid), root, expected_sha256=sha, max_size_bytes=1024
            )
            self.assertEqual(resolved, valid.resolve())

            # SHA-256 mismatch
            with self.assertRaises(worker_module.PermanentBIMJobError) as ctx:
                worker_module.validate_ifc_file_path(
                    str(valid), root, expected_sha256="0" * 64, max_size_bytes=1024
                )
            self.assertEqual(ctx.exception.error_code, "SHA256_MISMATCH")

            # Oversized file
            with self.assertRaises(worker_module.PermanentBIMJobError) as ctx:
                worker_module.validate_ifc_file_path(
                    str(valid), root, expected_sha256=sha, max_size_bytes=4
                )
            self.assertEqual(ctx.exception.error_code, "IFC_FILE_TOO_LARGE")

            # Missing file
            with self.assertRaises(worker_module.PermanentBIMJobError) as ctx:
                worker_module.validate_ifc_file_path(
                    str(root / "missing.ifc"), root, expected_sha256=sha
                )
            self.assertEqual(ctx.exception.error_code, "MISSING_IFC_FILE")

            # Path traversal outside upload root
            outside = Path(tmp) / "outside.ifc"
            outside.write_bytes(b"x")
            with self.assertRaises(worker_module.PermanentBIMJobError) as ctx:
                worker_module.validate_ifc_file_path(
                    str(outside), root, expected_sha256=sha
                )
            self.assertEqual(ctx.exception.error_code, "INVALID_STORAGE_PATH")

    def test_classify_bim_exception(self):
        self.assertEqual(
            worker_module.classify_bim_exception(worker_module.PermanentBIMJobError("SHA256_MISMATCH")),
            ("SHA256_MISMATCH", False),
        )
        self.assertEqual(
            worker_module.classify_bim_exception(IFCProcessingError("bad ifc")),
            ("INVALID_IFC_FILE", False),
        )
        self.assertEqual(
            worker_module.classify_bim_exception(FileNotFoundError("gone")),
            ("MISSING_IFC_FILE", False),
        )
        self.assertEqual(
            worker_module.classify_bim_exception(RuntimeError("transient db blip")),
            ("BIM_PROCESSING_ERROR", True),
        )


    def test_reconcile_bim_staging_dirs_respects_age_and_pattern(self):
        import time

        with tempfile.TemporaryDirectory() as tmp:
            processed = Path(tmp) / "processed"
            staging = processed / ".staging"
            staging.mkdir(parents=True)

            old_dir = staging / f"{uuid4()}__{uuid4()}__attempt1"
            old_dir.mkdir()
            (old_dir / "model.glb").write_bytes(b"stale")
            old_ts = time.time() - 7200
            os.utime(old_dir, (old_ts, old_ts))

            fresh_dir = staging / f"{uuid4()}__{uuid4()}__attempt1"
            fresh_dir.mkdir()
            (fresh_dir / "model.glb").write_bytes(b"active")

            unrelated = staging / "keep_me"
            unrelated.mkdir()

            final_dir = processed / str(uuid4())
            final_dir.mkdir()
            (final_dir / "model.glb").write_bytes(b"committed")

            summary = worker_module.reconcile_bim_staging_dirs(processed, min_age_seconds=3600)
            self.assertEqual(summary["staging_removed"], 1)
            self.assertEqual(summary["staging_skipped"], 2)
            self.assertFalse(old_dir.exists())
            self.assertTrue(fresh_dir.is_dir())
            self.assertTrue(unrelated.is_dir())
            self.assertTrue((final_dir / "model.glb").is_file())


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires dedicated TEST_DATABASE_URL pointing to sitesyncai_concurrency_test.",
)
class TestBIMWorkerPostgreSQLIntegration(unittest.IsolatedAsyncioTestCase):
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

    async def _seed_model_and_job(
        self,
        sf,
        *,
        ifc_path: str,
        sha256: str,
        file_size: int = 100,
    ):
        from backend.models.project import Project
        from backend.models.project_file import ProjectFile, ProjectFileType
        from backend.models.user import User

        ids = {
            "run_tag": uuid4().hex[:10],
            "user_id": uuid4(),
            "project_id": uuid4(),
            "file_id": uuid4(),
            "model_id": uuid4(),
            "version_id": uuid4(),
            "job_id": uuid4(),
        }
        async with sf() as s:
            s.add_all(
                [
                    User(
                        id=ids["user_id"],
                        google_id=f"bimw-{ids['run_tag']}",
                        email=f"bimw-{ids['run_tag']}@example.test",
                        full_name="BIM Worker Test User",
                        is_active=True,
                        email_verified=True,
                    ),
                    Project(
                        id=ids["project_id"],
                        project_name=f"bimw-{ids['run_tag']}",
                        owner_id=ids["user_id"],
                    ),
                    ProjectFile(
                        id=ids["file_id"],
                        project_id=ids["project_id"],
                        uploaded_by=ids["user_id"],
                        original_filename=Path(ifc_path).name,
                        stored_filename=f"{ids['file_id']}.ifc",
                        file_type=ProjectFileType.BIM,
                        file_format="ifc",
                        mime_type="application/octet-stream",
                        storage_path=ifc_path,
                        file_size=file_size,
                    ),
                ]
            )
            await s.flush()
            s.add(
                BIMModel(
                    id=ids["model_id"],
                    project_id=ids["project_id"],
                    name="Worker Test Model",
                    created_by=ids["user_id"],
                )
            )
            await s.flush()
            s.add(
                BIMModelVersion(
                    id=ids["version_id"],
                    bim_model_id=ids["model_id"],
                    project_file_id=ids["file_id"],
                    version_number=1,
                    sha256=sha256,
                    is_active=True,
                )
            )
            await s.flush()
            s.add(
                BIMProcessingJob(
                    id=ids["job_id"],
                    project_id=ids["project_id"],
                    bim_model_version_id=ids["version_id"],
                    status=BIMProcessingJobStatus.QUEUED,
                    attempts=0,
                    max_attempts=3,
                )
            )
            await s.commit()
        return ids

    @staticmethod
    async def _cleanup_ids(sf, ids):
        from sqlalchemy import delete

        from backend.models.project import Project
        from backend.models.project_file import ProjectFile
        from backend.models.user import User

        async with sf() as cs:
            await cs.execute(delete(BIMModel).where(BIMModel.id == ids["model_id"]))
            await cs.execute(delete(ProjectFile).where(ProjectFile.id == ids["file_id"]))
            await cs.execute(delete(Project).where(Project.id == ids["project_id"]))
            await cs.execute(delete(User).where(User.id == ids["user_id"]))
            await cs.commit()

    async def test_concurrent_claims_and_stale_recovery_fencing(self):
        from sqlalchemy import func, select, update

        engine = None
        sf = None
        cleanup = False
        ids = None
        try:
            engine, sf = await self._create_verified_engine()
            cleanup = True
            ids = await self._seed_model_and_job(sf, ifc_path="/nonexistent/x.ifc", sha256="a" * 64)

            # Two concurrent workers race to claim the single queued job.
            barrier = asyncio.Barrier(2)

            async def _claim(wid):
                async with sf() as s:
                    await barrier.wait()
                    return await job_service.claim_next_bim_job(s, worker_id=wid, lease_seconds=300)

            res_a, res_b = await asyncio.gather(_claim("bim-a"), _claim("bim-b"))
            claimed = [r for r in (res_a, res_b) if r is not None]
            self.assertEqual(len(claimed), 1)
            winner = claimed[0]

            # Expire winner's lease and recover.
            async with sf() as s:
                await s.execute(
                    update(BIMProcessingJob)
                    .where(BIMProcessingJob.id == ids["job_id"])
                    .values(lease_expires_at=func.now() - timedelta(seconds=60))
                )
                await s.commit()
            async with sf() as s:
                rec = await job_service.recover_stale_bim_jobs(s)
            self.assertEqual(rec["requeued"], 1)

            # New worker reclaims; stale winner is fenced out.
            async with sf() as s:
                new_job = await job_service.claim_next_bim_job(s, worker_id="bim-c", lease_seconds=300)
            self.assertIsNotNone(new_job)
            self.assertEqual(new_job.attempts, 2)

            async with sf() as s:
                renewed = await job_service.renew_bim_job_lease(
                    s,
                    job_id=ids["job_id"],
                    worker_id=winner.worker_id,
                    claimed_attempts=1,
                    lease_seconds=300,
                )
            self.assertIsNone(renewed)

            async with sf() as s:
                row = (await s.execute(select(BIMProcessingJob).where(BIMProcessingJob.id == ids["job_id"]))).scalar_one()
                self.assertEqual(row.worker_id, "bim-c")
                self.assertEqual(row.attempts, 2)
        finally:
            try:
                if cleanup and sf is not None and ids is not None:
                    await self._cleanup_ids(sf, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    @unittest.skipUnless(ARCH_SAMPLE.is_file() and STRUCT_SAMPLE.is_file(), "IFC samples missing")
    async def test_real_ifc_samples_processed_and_persisted(self):
        from sqlalchemy import func, select

        engine = None
        sf = None
        cleanup = False
        seeded: list[dict] = []

        try:
            engine, sf = await self._create_verified_engine()
            cleanup = True

            with tempfile.TemporaryDirectory() as tmp:
                upload_root = Path(tmp) / "uploads"
                processed_root = Path(tmp) / "processed"
                upload_root.mkdir()
                processed_root.mkdir()

                for sample in (ARCH_SAMPLE, STRUCT_SAMPLE):
                    dest = upload_root / sample.name
                    shutil.copy2(sample, dest)
                    sha = _sha256_file(dest)
                    ids = await self._seed_model_and_job(
                        sf,
                        ifc_path=str(dest),
                        sha256=sha,
                        file_size=dest.stat().st_size,
                    )
                    seeded.append(ids)

                    worker = worker_module.BIMWorker(
                        session_factory=sf,
                        config=worker_module.BIMWorkerConfig(
                            worker_id=f"bim-test-{ids['run_tag']}",
                            lease_seconds=120,
                            heartbeat_interval_seconds=20,
                            element_batch_size=10,
                        ),
                        upload_root=upload_root,
                        processed_root=processed_root,
                    )
                    outcome = await worker.run_once()
                    self.assertEqual(outcome, "SUCCEEDED")

                    final_glb = processed_root / str(ids["version_id"]) / "model.glb"
                    self.assertTrue(final_glb.is_file())
                    from backend.services.ifc_processing_service import validate_glb_file

                    glb_val = validate_glb_file(final_glb, require_geometry=True)
                    self.assertTrue(glb_val.valid, f"GLB invalid: {glb_val.errors}")
                    self.assertGreater(glb_val.node_count, 0)

                    async with sf() as s:
                        ver = await s.get(BIMModelVersion, ids["version_id"])
                        job = await s.get(BIMProcessingJob, ids["job_id"])
                        storey_cnt = (
                            await s.execute(
                                select(func.count(BIMStorey.id)).where(
                                    BIMStorey.bim_model_version_id == ids["version_id"]
                                )
                            )
                        ).scalar_one()
                        el_gids = set(
                            (
                                await s.execute(
                                    select(BIMElement.global_id).where(
                                        BIMElement.bim_model_version_id == ids["version_id"]
                                    )
                                )
                            ).scalars().all()
                        )
                        self.assertEqual(job.status, BIMProcessingJobStatus.SUCCEEDED)
                        self.assertTrue(ver.ifc_schema.startswith("IFC"))
                        self.assertEqual(ver.storey_count, storey_cnt)
                        self.assertEqual(ver.element_count, len(el_gids))
                        self.assertGreater(len(el_gids), 0)
                        self.assertIn(ver.geometry_status, {"ready", "partial"})
                        self.assertEqual(ver.metadata_json["glb_sha256"], _sha256_file(final_glb))
                        self.assertEqual(ver.metadata_json["geometry_node_count"], glb_val.node_count)
                        # Verify GlobalId mapping: every GLB node name maps to a persisted BIMElement.
                        unmapped = [n for n in glb_val.node_names if n not in el_gids]
                        self.assertEqual(unmapped, [], f"Unmapped GLB nodes: {unmapped}")
                        self.assertIsNotNone(ver.processed_at)
        finally:
            try:
                if cleanup and sf is not None:
                    for ids in seeded:
                        await self._cleanup_ids(sf, ids)
            finally:
                if engine is not None:
                    await engine.dispose()


if __name__ == "__main__":
    unittest.main()
