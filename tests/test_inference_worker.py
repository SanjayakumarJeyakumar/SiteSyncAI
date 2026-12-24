import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from sqlalchemy.dialects import postgresql

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

from backend.models.inference_job import InferenceJob, InferenceJobStatus
import backend.services.inference_job_service as job_service
import backend.worker.inference_worker as worker_module
from backend.worker.inference_worker import (
    GPUInferenceWorker,
    HeartbeatState,
    RetryableJobError,
    WorkerConfig,
    main as worker_main,
    publish_staged_artifacts,
    reconcile_filesystem_artifacts,
    verify_and_rewrite_staged_artifacts,
)


def _make_job(**overrides) -> InferenceJob:
    defaults = dict(
        id=uuid4(),
        project_id=uuid4(),
        image_id=uuid4(),
        status=InferenceJobStatus.QUEUED,
        prompt_profile="general",
        processing_version="pipeline_v1",
        attempts=0,
        max_attempts=3,
    )
    defaults.update(overrides)
    return InferenceJob(**defaults)


def _session_cm(session):
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=session)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _write_staged_success_files(staging_dir: Path, *, with_overlay: bool = True, mask_rel: str = "object_001_mask.png") -> None:
    staging_dir.mkdir(parents=True, exist_ok=True)
    (staging_dir / "annotated_image.jpg").write_bytes(b"fake-annotated")
    mask_path = staging_dir / mask_rel
    mask_path.parent.mkdir(parents=True, exist_ok=True)
    mask_path.write_bytes(b"fake-mask")
    if with_overlay:
        (staging_dir / "segmented_overlay.jpg").write_bytes(b"fake-overlay")
    payload = {
        "image_name": "site.jpg",
        "has_segmented_overlay": with_overlay,
        "annotated_image": str(staging_dir / "annotated_image.jpg"),
        "objects": [
            {
                "object_id": "object_001",
                "label": "excavator",
                "mask_path": str(staging_dir / mask_rel),
            }
        ],
    }
    (staging_dir / "results.json").write_text(json.dumps(payload), encoding="utf-8")


class TestInferenceJobService(unittest.IsolatedAsyncioTestCase):
    async def test_claim_next_job_uses_skip_locked_and_commits_immediately(self):
        db_now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
        job = _make_job()

        job_res = MagicMock()
        job_res.scalar_one_or_none.return_value = job
        now_res = MagicMock()
        now_res.scalar_one.return_value = db_now

        captured_stmts = []

        async def fake_execute(stmt):
            captured_stmts.append(stmt)
            return job_res if len(captured_stmts) == 1 else now_res

        session = MagicMock()
        session.execute = AsyncMock(side_effect=fake_execute)
        session.commit = AsyncMock()
        session.rollback = AsyncMock()

        claimed = await job_service.claim_next_job(
            session,
            worker_id="gpu-worker-1",
            lease_seconds=300,
        )

        self.assertIs(claimed, job)
        self.assertEqual(claimed.status, InferenceJobStatus.PROCESSING)
        self.assertEqual(claimed.attempts, 1)
        self.assertEqual(claimed.worker_id, "gpu-worker-1")
        self.assertEqual(claimed.lease_expires_at, db_now + timedelta(seconds=300))
        self.assertEqual(claimed.heartbeat_at, db_now)
        session.commit.assert_awaited_once()

        compiled_sql = str(captured_stmts[0].compile(dialect=postgresql.dialect()))
        self.assertIn("FOR UPDATE SKIP LOCKED", compiled_sql)
        self.assertIn("inference_jobs.attempts < inference_jobs.max_attempts", compiled_sql)
        self.assertIn("ORDER BY inference_jobs.created_at ASC", compiled_sql)

    async def test_claim_next_job_empty_queue_rolls_back(self):
        empty_res = MagicMock()
        empty_res.scalar_one_or_none.return_value = None

        session = MagicMock()
        session.execute = AsyncMock(return_value=empty_res)
        session.commit = AsyncMock()
        session.rollback = AsyncMock()

        claimed = await job_service.claim_next_job(
            session, worker_id="gpu-worker-1", lease_seconds=300
        )
        self.assertIsNone(claimed)
        session.commit.assert_not_awaited()
        session.rollback.assert_awaited_once()

    async def test_renew_job_lease_checks_non_null_unexpired_lease_and_ownership(self):
        new_lease = datetime(2026, 12, 23, 12, 6, tzinfo=timezone.utc)

        ok_res = MagicMock()
        ok_res.scalar_one_or_none.return_value = new_lease
        captured = []

        async def fake_execute(stmt):
            captured.append(stmt)
            return ok_res

        session_ok = MagicMock()
        session_ok.execute = AsyncMock(side_effect=fake_execute)
        session_ok.commit = AsyncMock()
        session_ok.rollback = AsyncMock()

        renewed = await job_service.renew_job_lease(
            session_ok,
            job_id=uuid4(),
            worker_id="gpu-1",
            claimed_attempts=1,
            lease_seconds=300,
        )
        self.assertEqual(renewed, new_lease)
        session_ok.commit.assert_awaited_once()

        compiled_sql = str(captured[0].compile(dialect=postgresql.dialect()))
        self.assertIn("inference_jobs.lease_expires_at IS NOT NULL", compiled_sql)
        self.assertIn("inference_jobs.lease_expires_at > now()", compiled_sql)
        self.assertIn("inference_jobs.worker_id =", compiled_sql)
        self.assertIn("inference_jobs.attempts =", compiled_sql)

        # Lost ownership / expired lease
        lost_res = MagicMock()
        lost_res.scalar_one_or_none.return_value = None
        session_lost = MagicMock()
        session_lost.execute = AsyncMock(return_value=lost_res)
        session_lost.commit = AsyncMock()
        session_lost.rollback = AsyncMock()

        rejected = await job_service.renew_job_lease(
            session_lost,
            job_id=uuid4(),
            worker_id="gpu-1",
            claimed_attempts=1,
            lease_seconds=300,
        )
        self.assertIsNone(rejected)
        session_lost.commit.assert_not_awaited()
        session_lost.rollback.assert_awaited_once()

    async def test_mark_job_failed_or_retry_ownership_retry_permanent_and_exhausted(self):
        db_now = datetime(2026, 12, 23, 12, 5, tzinfo=timezone.utc)
        now_res = MagicMock()
        now_res.scalar_one.return_value = db_now

        # 1) Ownership check fails -> returns None
        missing_res = MagicMock()
        missing_res.scalar_one_or_none.return_value = None
        session_lost = MagicMock()
        session_lost.execute = AsyncMock(return_value=missing_res)
        session_lost.commit = AsyncMock()
        session_lost.rollback = AsyncMock()

        res_lost = await job_service.mark_job_failed_or_retry(
            session_lost,
            job_id=uuid4(),
            worker_id="stale-worker",
            claimed_attempts=1,
            error_code="PIPELINE_EXECUTION_ERROR",
            retryable=True,
        )
        self.assertIsNone(res_lost)
        session_lost.commit.assert_not_awaited()
        session_lost.rollback.assert_awaited_once()

        # 2) Retryable with remaining attempts -> QUEUED
        job_retry = _make_job(status=InferenceJobStatus.PROCESSING, attempts=1, max_attempts=3, worker_id="w1")
        r_retry = MagicMock()
        r_retry.scalar_one_or_none.return_value = job_retry
        s_retry = MagicMock()
        s_retry.execute = AsyncMock(side_effect=[r_retry, now_res])
        s_retry.commit = AsyncMock()
        s_retry.rollback = AsyncMock()

        status_retry = await job_service.mark_job_failed_or_retry(
            s_retry, job_id=job_retry.id, worker_id="w1", claimed_attempts=1, error_code="TRANSIENT", retryable=True
        )
        self.assertEqual(status_retry, InferenceJobStatus.QUEUED)
        self.assertEqual(job_retry.status, InferenceJobStatus.QUEUED)
        s_retry.commit.assert_awaited_once()

        # 3) Permanent failure (retryable=False) even with remaining attempts -> FAILED
        job_perm = _make_job(status=InferenceJobStatus.PROCESSING, attempts=1, max_attempts=3, worker_id="w1")
        r_perm = MagicMock()
        r_perm.scalar_one_or_none.return_value = job_perm
        s_perm = MagicMock()
        s_perm.execute = AsyncMock(side_effect=[r_perm, now_res])
        s_perm.commit = AsyncMock()
        s_perm.rollback = AsyncMock()

        status_perm = await job_service.mark_job_failed_or_retry(
            s_perm, job_id=job_perm.id, worker_id="w1", claimed_attempts=1, error_code="MISSING_IMAGE_FILE", retryable=False
        )
        self.assertEqual(status_perm, InferenceJobStatus.FAILED)
        self.assertEqual(job_perm.status, InferenceJobStatus.FAILED)
        s_perm.commit.assert_awaited_once()

        # 4) Retryable=True when attempts == max_attempts -> FAILED
        job_exhausted = _make_job(status=InferenceJobStatus.PROCESSING, attempts=3, max_attempts=3, worker_id="w1")
        r_exh = MagicMock()
        r_exh.scalar_one_or_none.return_value = job_exhausted
        s_exh = MagicMock()
        s_exh.execute = AsyncMock(side_effect=[r_exh, now_res])
        s_exh.commit = AsyncMock()
        s_exh.rollback = AsyncMock()

        status_exh = await job_service.mark_job_failed_or_retry(
            s_exh, job_id=job_exhausted.id, worker_id="w1", claimed_attempts=3, error_code="CUDA_OUT_OF_MEMORY", retryable=True
        )
        self.assertEqual(status_exh, InferenceJobStatus.FAILED)
        self.assertEqual(job_exhausted.error_code, "CUDA_OUT_OF_MEMORY")
        s_exh.commit.assert_awaited_once()

    async def test_recover_stale_jobs_requeues_or_fails_and_uses_func_now_skip_locked(self):
        db_now = datetime(2026, 12, 23, 12, 10, tzinfo=timezone.utc)
        expired_at = db_now - timedelta(seconds=30)

        retryable_job = _make_job(
            status=InferenceJobStatus.PROCESSING,
            attempts=1,
            max_attempts=3,
            worker_id="dead-worker",
            lease_expires_at=expired_at,
            heartbeat_at=expired_at,
        )
        exhausted_job = _make_job(
            status=InferenceJobStatus.PROCESSING,
            attempts=3,
            max_attempts=3,
            worker_id="dead-worker",
            lease_expires_at=expired_at,
            heartbeat_at=expired_at,
        )

        jobs_res = MagicMock()
        scalars = MagicMock()
        scalars.all.return_value = [retryable_job, exhausted_job]
        jobs_res.scalars.return_value = scalars
        now_res = MagicMock()
        now_res.scalar_one.return_value = db_now

        captured = []

        async def fake_execute(stmt):
            captured.append(stmt)
            return jobs_res if len(captured) == 1 else now_res

        session = MagicMock()
        session.execute = AsyncMock(side_effect=fake_execute)
        session.commit = AsyncMock()
        session.rollback = AsyncMock()

        summary = await job_service.recover_stale_jobs(session)

        self.assertEqual(summary, {"requeued": 1, "failed": 1})
        self.assertEqual(retryable_job.status, InferenceJobStatus.QUEUED)
        self.assertIsNone(retryable_job.worker_id)
        self.assertIsNone(retryable_job.lease_expires_at)
        self.assertEqual(exhausted_job.status, InferenceJobStatus.FAILED)
        self.assertEqual(exhausted_job.error_code, "LEASE_EXPIRED_MAX_ATTEMPTS")
        session.commit.assert_awaited_once()

        compiled_sql = str(captured[0].compile(dialect=postgresql.dialect()))
        self.assertIn("FOR UPDATE SKIP LOCKED", compiled_sql)
        self.assertIn("inference_jobs.lease_expires_at < now()", compiled_sql)

    async def test_finalize_job_succeeded_verifies_sql_lease_and_rolls_back_real_artifacts(self):
        db_now = datetime(2026, 12, 23, 12, 2, tzinfo=timezone.utc)
        now_res = MagicMock()
        now_res.scalar_one.return_value = db_now

        # 1) Expired / non-owned -> False, SQL contains lease_expires_at > now()
        missing_res = MagicMock()
        missing_res.scalar_one_or_none.return_value = None
        captured = []

        async def fake_stale_exec(stmt):
            captured.append(stmt)
            return missing_res

        session_stale = MagicMock()
        session_stale.execute = AsyncMock(side_effect=fake_stale_exec)
        session_stale.commit = AsyncMock()
        session_stale.rollback = AsyncMock()

        publish_mock = MagicMock()
        ok = await job_service.finalize_job_succeeded(
            session_stale,
            job_id=uuid4(),
            worker_id="stale-worker",
            claimed_attempts=1,
            publish_artifacts_fn=publish_mock,
        )
        self.assertFalse(ok)
        publish_mock.assert_not_called()
        compiled_sql = str(captured[0].compile(dialect=postgresql.dialect()))
        self.assertIn("inference_jobs.lease_expires_at > now()", compiled_sql)

        # 2) Real filesystem backup & restoration when DB commit fails
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            staging_dir = tmp_path / ".staging" / "img__job__attempt1"
            final_dir = tmp_path / "img"
            backup_root = tmp_path / ".backup"
            _write_staged_success_files(staging_dir)
            final_dir.mkdir(parents=True)
            (final_dir / "results.json").write_text('{"committed_version": 1}', encoding="utf-8")

            job = _make_job(
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                max_attempts=3,
                worker_id="w1",
                lease_expires_at=db_now + timedelta(minutes=5),
            )
            found_res = MagicMock()
            found_res.scalar_one_or_none.return_value = job
            session_err = MagicMock()
            session_err.execute = AsyncMock(side_effect=[found_res, now_res])
            session_err.commit = AsyncMock(side_effect=RuntimeError("db commit failed"))
            session_err.rollback = AsyncMock()

            with self.assertRaises(RuntimeError):
                await job_service.finalize_job_succeeded(
                    session_err,
                    job_id=job.id,
                    worker_id="w1",
                    claimed_attempts=1,
                    publish_artifacts_fn=lambda: publish_staged_artifacts(
                        staging_dir,
                        final_dir,
                        backup_root,
                        job_id=str(job.id),
                        attempt=1,
                    )[0],
                )

            # Previously committed final_dir is fully restored on disk!
            self.assertEqual(
                (final_dir / "results.json").read_text(encoding="utf-8"),
                '{"committed_version": 1}',
            )
            self.assertEqual(list(backup_root.iterdir()), [])


class TestArtifactValidationAndConfig(unittest.TestCase):
    def test_invalid_worker_config_rejected(self):
        bad_configs = [
            {"worker_id": "   "},
            {"lease_seconds": 0},
            {"heartbeat_interval_seconds": 0},
            {"heartbeat_interval_seconds": 300, "lease_seconds": 300},
            {"safety_margin_seconds": -1},
            {"safety_margin_seconds": 300, "lease_seconds": 300},
            {"heartbeat_retry_attempts": 0},
            {"heartbeat_retry_delay_seconds": -0.5},
        ]
        for overrides in bad_configs:
            with self.subTest(overrides=overrides):
                params = {"worker_id": "w1"}
                params.update(overrides)
                with self.assertRaises(ValueError):
                    WorkerConfig(**params)

    def test_artifact_validation_rejects_missing_empty_and_escaping_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            final_dir = root / "final"

            # 1) Missing results.json
            d1 = root / "s1"
            d1.mkdir()
            (d1 / "annotated_image.jpg").write_bytes(b"ann")
            with self.assertRaises(RetryableJobError):
                verify_and_rewrite_staged_artifacts(d1, final_dir, job_id="j1", attempt=1, processing_version="v1")

            # 2) Empty results.json
            d2 = root / "s2"
            d2.mkdir()
            (d2 / "results.json").write_text("", encoding="utf-8")
            (d2 / "annotated_image.jpg").write_bytes(b"ann")
            with self.assertRaises(RetryableJobError):
                verify_and_rewrite_staged_artifacts(d2, final_dir, job_id="j1", attempt=1, processing_version="v1")

            # 3) Missing annotated_image.jpg
            d3 = root / "s3"
            d3.mkdir()
            (d3 / "results.json").write_text('{"objects": []}', encoding="utf-8")
            with self.assertRaises(RetryableJobError):
                verify_and_rewrite_staged_artifacts(d3, final_dir, job_id="j1", attempt=1, processing_version="v1")

            # 4) Empty annotated_image.jpg
            d4 = root / "s4"
            d4.mkdir()
            (d4 / "results.json").write_text('{"objects": []}', encoding="utf-8")
            (d4 / "annotated_image.jpg").write_bytes(b"")
            with self.assertRaises(RetryableJobError):
                verify_and_rewrite_staged_artifacts(d4, final_dir, job_id="j1", attempt=1, processing_version="v1")

            # 5) Missing flagged segmented_overlay.jpg
            d5 = root / "s5"
            _write_staged_success_files(d5, with_overlay=True)
            (d5 / "segmented_overlay.jpg").unlink()
            with self.assertRaises(RetryableJobError):
                verify_and_rewrite_staged_artifacts(d5, final_dir, job_id="j1", attempt=1, processing_version="v1")

            # 6) Missing referenced mask
            d6 = root / "s6"
            _write_staged_success_files(d6, with_overlay=False)
            (d6 / "object_001_mask.png").unlink()
            with self.assertRaises(RetryableJobError):
                verify_and_rewrite_staged_artifacts(d6, final_dir, job_id="j1", attempt=1, processing_version="v1")

            # 7) Mask path traversal outside staging_dir
            outside = root / "secret.png"
            outside.write_bytes(b"escape")
            d7 = root / "s7"
            d7.mkdir()
            (d7 / "annotated_image.jpg").write_bytes(b"ann")
            (d7 / "results.json").write_text(
                json.dumps({"objects": [{"object_id": "object_001", "mask_path": "../secret.png"}]}),
                encoding="utf-8",
            )
            with self.assertRaises(RetryableJobError) as ctx:
                verify_and_rewrite_staged_artifacts(d7, final_dir, job_id="j1", attempt=1, processing_version="v1")
            self.assertEqual(ctx.exception.error_code, "INVALID_STAGED_MASK")


class TestWorkerLifecycleRecoveryAndCancellation(unittest.IsolatedAsyncioTestCase):
    def _make_worker(self, tmp_path: Path, pipeline, **cfg_overrides) -> tuple[GPUInferenceWorker, Path, Path]:
        uploads_dir = tmp_path / "storage" / "uploads"
        processed_dir = tmp_path / "storage" / "processed"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        processed_dir.mkdir(parents=True, exist_ok=True)
        cfg_kwargs = {
            "worker_id": "test-worker-1",
            "poll_interval_seconds": 1,
            "lease_seconds": 60,
            "heartbeat_interval_seconds": 10.0,
            "recovery_interval_seconds": 60,
            "heartbeat_retry_attempts": 2,
            "heartbeat_retry_delay_seconds": 0.0,
            "safety_margin_seconds": 5.0,
        }
        cfg_kwargs.update(cfg_overrides)
        cfg = WorkerConfig(**cfg_kwargs)
        session = MagicMock()
        session.execute = AsyncMock()
        worker = GPUInferenceWorker(
            config=cfg,
            session_factory=lambda: _session_cm(session),
            pipeline=pipeline,
            uploads_dir=uploads_dir,
            processed_dir=processed_dir,
        )
        return worker, uploads_dir, processed_dir

    async def test_input_validation_errors_including_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pipeline = MagicMock(models_loaded=True)
            worker, uploads_dir, _ = self._make_worker(tmp_path, pipeline)
            outside_file = tmp_path / "outside.jpg"
            outside_file.write_bytes(b"secret")

            job = _make_job(status=InferenceJobStatus.PROCESSING, attempts=1, worker_id="test-worker-1")

            cases = [
                ("missing record", None, "MISSING_IMAGE_RECORD"),
                (
                    "project mismatch",
                    SimpleNamespace(id=job.image_id, project_id=uuid4(), storage_path=str(uploads_dir / "x.jpg")),
                    "PROJECT_IMAGE_MISMATCH",
                ),
                (
                    "path traversal",
                    SimpleNamespace(id=job.image_id, project_id=job.project_id, storage_path=str(outside_file)),
                    "INVALID_STORAGE_PATH",
                ),
                (
                    "missing file",
                    SimpleNamespace(id=job.image_id, project_id=job.project_id, storage_path=str(uploads_dir / "missing.jpg")),
                    "MISSING_IMAGE_FILE",
                ),
            ]
            for label, pf_obj, expected_code in cases:
                with self.subTest(case=label):
                    with (
                        patch.object(worker_module, "load_job_image", AsyncMock(return_value=pf_obj)),
                        patch.object(worker_module, "mark_job_failed_or_retry", AsyncMock(return_value=InferenceJobStatus.FAILED)) as mark_mock,
                    ):
                        code = await worker.process_job(job)
                    self.assertEqual(code, expected_code)
                    self.assertFalse(mark_mock.await_args.kwargs["retryable"])
            pipeline.process_image.assert_not_called()

    async def test_heartbeat_ownership_loss_missing_deadline_and_monotonic_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker, _, _ = self._make_worker(
                Path(tmp),
                MagicMock(models_loaded=True),
                heartbeat_interval_seconds=0.01,
                lease_seconds=30,
                heartbeat_retry_attempts=2,
                heartbeat_retry_delay_seconds=0.0,
                safety_margin_seconds=10.0,
            )

            # 1) Ownership loss sets ownership_lost = True
            hb1 = HeartbeatState(last_confirmed_lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=1))
            with patch.object(worker_module, "renew_job_lease", AsyncMock(return_value=None)):
                await worker._heartbeat_loop(
                    job_id=uuid4(),
                    claimed_attempts=1,
                    hb_state=hb1,
                    stop_event=asyncio.Event(),
                )
            self.assertTrue(hb1.ownership_lost)
            self.assertFalse(hb1.can_finalize)

            # 2) Missing lease deadline refuses finalization immediately and marks unconfirmed
            hb_missing = HeartbeatState(last_confirmed_lease_expires_at=None)
            self.assertFalse(hb_missing.can_finalize)
            with patch.object(worker_module, "renew_job_lease", AsyncMock(side_effect=RuntimeError("db down"))):
                await worker._heartbeat_loop(
                    job_id=uuid4(),
                    claimed_attempts=1,
                    hb_state=hb_missing,
                    stop_event=asyncio.Event(),
                )
            self.assertTrue(hb_missing.unconfirmed_deadline_passed)

            # 3) Clock-independent monotonic cutoff: expired monotonic window aborts even if wall clock differs
            hb_mono = HeartbeatState(
                last_confirmed_lease_expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
                last_confirmed_monotonic=time.monotonic() - 25.0,  # >= (30 - 10 = 20s)
                lease_window_seconds=30.0,
                safety_margin_seconds=10.0,
            )
            with patch.object(worker_module, "renew_job_lease", AsyncMock(side_effect=RuntimeError("db down"))):
                await worker._heartbeat_loop(
                    job_id=uuid4(),
                    claimed_attempts=1,
                    hb_state=hb_mono,
                    stop_event=asyncio.Event(),
                )
            self.assertTrue(hb_mono.unconfirmed_deadline_passed)
            self.assertFalse(hb_mono.can_finalize)

    async def test_cancellation_waits_for_inference_thread_before_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            img_stem = str(uuid4())
            thread_started = threading.Event()
            allow_thread_finish = threading.Event()
            events: list[str] = []
            observed_staging_alive_while_running = {"ok": False}

            def slow_writing_process(image_path: str, output_dir: str, prompt_profile: str):
                thread_started.set()
                allow_thread_finish.wait(timeout=5)
                out = Path(output_dir)
                # Staging directory must still exist until AFTER this thread finishes!
                observed_staging_alive_while_running["ok"] = out.is_dir()
                (out / "late_write.txt").write_text("still writing", encoding="utf-8")
                events.append("thread_finished")
                return {}

            pipeline = SimpleNamespace(models_loaded=True, process_image=slow_writing_process)
            worker, uploads_dir, processed_dir = self._make_worker(tmp_path, pipeline)
            src_file = uploads_dir / f"{img_stem}.jpg"
            src_file.write_bytes(b"orig")

            job = _make_job(
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                worker_id="test-worker-1",
                lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
            pf = SimpleNamespace(id=job.image_id, project_id=job.project_id, storage_path=str(src_file))

            with (
                patch.object(worker_module, "load_job_image", AsyncMock(return_value=pf)),
                patch.object(worker_module, "close_database", AsyncMock()) as close_db_mock,
            ):
                task = asyncio.create_task(worker.process_job(job))
                self.assertTrue(await asyncio.to_thread(thread_started.wait, 5))

                # Cancel the task (twice) while thread is still running
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)

                # Staging dir MUST still exist and task MUST still be waiting for thread exit!
                staging_entries = list((processed_dir / ".staging").iterdir())
                self.assertEqual(len(staging_entries), 1)
                self.assertFalse(task.done())
                close_db_mock.assert_not_awaited()

                allow_thread_finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

            self.assertEqual(events, ["thread_finished"])
            self.assertTrue(observed_staging_alive_while_running["ok"])
            # After thread finishes, staging is safely cleaned and nothing published
            self.assertEqual(list((processed_dir / ".staging").iterdir()), [])
            self.assertFalse((processed_dir / img_stem).exists())

    async def test_startup_recovery_and_idempotent_filesystem_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pipeline = MagicMock(models_loaded=True)
            worker, _, processed_dir = self._make_worker(tmp_path, pipeline)
            staging_root = processed_dir / ".staging"
            backup_root = processed_dir / ".backup"
            staging_root.mkdir(parents=True)
            backup_root.mkdir(parents=True)

            db_now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)

            # A) Active job's staging must be PRESERVED
            job_active = _make_job(
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                worker_id="other-worker",
                lease_expires_at=db_now + timedelta(minutes=5),
            )
            active_staging = staging_root / f"stemA__{job_active.id}__attempt1"
            active_staging.mkdir()
            (active_staging / "part.png").write_bytes(b"active")

            # B) Abandoned staging (job is now QUEUED) must be REMOVED
            job_queued = _make_job(status=InferenceJobStatus.QUEUED, attempts=1)
            orphan_staging = staging_root / f"stemB__{job_queued.id}__attempt1"
            orphan_staging.mkdir()
            (orphan_staging / "junk.png").write_bytes(b"orphan")

            # C) Crash after promoting new final_dir before DB commit -> RESTORE backup!
            job_uncommitted = _make_job(status=InferenceJobStatus.QUEUED, attempts=1)
            final_c = processed_dir / "stemC"
            final_c.mkdir()
            (final_c / ".job_manifest.json").write_text(
                json.dumps({"job_id": str(job_uncommitted.id), "attempt": 1}),
                encoding="utf-8",
            )
            (final_c / "results.json").write_text('{"uncommitted": true}', encoding="utf-8")
            backup_c_name = f"stemC__{job_uncommitted.id}__attempt1__deadbeef"
            backup_c = backup_root / backup_c_name
            backup_c.mkdir()
            (backup_c / "results.json").write_text('{"committed_prior": true}', encoding="utf-8")
            (backup_root / f"{backup_c_name}.meta.json").write_text(
                json.dumps({"stem": "stemC", "job_id": str(job_uncommitted.id), "attempt": 1}),
                encoding="utf-8",
            )

            # D) Crash after DB commit SUCCEEDED -> keep final_d, prune stale backup
            job_succeeded = _make_job(status=InferenceJobStatus.SUCCEEDED, attempts=1)
            final_d = processed_dir / "stemD"
            final_d.mkdir()
            (final_d / "results.json").write_text('{"committed_new": true}', encoding="utf-8")
            backup_d_name = f"stemD__{job_succeeded.id}__attempt1__cafebabe"
            backup_d = backup_root / backup_d_name
            backup_d.mkdir()
            (backup_root / f"{backup_d_name}.meta.json").write_text(
                json.dumps({"stem": "stemD", "job_id": str(job_succeeded.id), "attempt": 1}),
                encoding="utf-8",
            )

            # Crash E: Crash after backing up final_dir when final_dir is missing -> restore backup!
            job_missing_final = _make_job(status=InferenceJobStatus.QUEUED, attempts=1)
            backup_e_name = f"stemE__{job_missing_final.id}__attempt1__beeffeed"
            backup_e = backup_root / backup_e_name
            backup_e.mkdir()
            (backup_e / "results.json").write_text('{"restored_from_missing": true}', encoding="utf-8")
            (backup_root / f"{backup_e_name}.meta.json").write_text(
                json.dumps({"stem": "stemE", "job_id": str(job_missing_final.id), "attempt": 1}),
                encoding="utf-8",
            )

            jobs_by_id = {
                job_active.id: job_active,
                job_queued.id: job_queued,
                job_uncommitted.id: job_uncommitted,
                job_succeeded.id: job_succeeded,
                job_missing_final.id: job_missing_final,
            }

            async def fake_get_job(session, jid):
                return jobs_by_id.get(jid)

            with (
                patch.object(worker_module, "get_database_now", AsyncMock(return_value=db_now)),
                patch.object(worker_module, "get_inference_job", AsyncMock(side_effect=fake_get_job)),
                patch.object(worker_module, "recover_stale_jobs", AsyncMock(return_value={"requeued": 1, "failed": 0})) as rec_mock,
            ):
                await worker.startup()
                rec_mock.assert_awaited_once()
                # Run reconciliation a second time -> must be idempotent!
                second_summary = await reconcile_filesystem_artifacts(
                    worker.session_factory, worker.processed_dir
                )

            self.assertEqual(second_summary, {"backups_restored": 0, "backups_pruned": 0, "staging_removed": 0})
            self.assertTrue(active_staging.is_dir())
            self.assertFalse(orphan_staging.exists())
            self.assertEqual((final_c / "results.json").read_text(encoding="utf-8"), '{"committed_prior": true}')
            self.assertFalse(backup_c.exists())
            self.assertEqual((final_d / "results.json").read_text(encoding="utf-8"), '{"committed_new": true}')
            self.assertFalse(backup_d.exists())
            self.assertEqual(
                ((processed_dir / "stemE") / "results.json").read_text(encoding="utf-8"),
                '{"restored_from_missing": true}',
            )
            self.assertFalse(backup_e.exists())

    async def test_pipeline_success_promotes_artifacts_and_preserves_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            img_stem = str(uuid4())

            def fake_process_image(image_path: str, output_dir: str, prompt_profile: str):
                _write_staged_success_files(Path(output_dir), with_overlay=True)
                return {}

            pipeline = SimpleNamespace(models_loaded=True, process_image=fake_process_image)
            worker, uploads_dir, processed_dir = self._make_worker(tmp_path, pipeline)

            src_file = uploads_dir / f"{img_stem}.jpg"
            src_file.write_bytes(b"original-bytes")
            final_dir = processed_dir / img_stem
            final_dir.mkdir(parents=True)
            (final_dir / "old_file.txt").write_text("old", encoding="utf-8")

            job = _make_job(
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                worker_id="test-worker-1",
                lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
            pf = SimpleNamespace(id=job.image_id, project_id=job.project_id, storage_path=str(src_file))

            async def fake_finalize(session, *, job_id, worker_id, claimed_attempts, publish_artifacts_fn):
                publish_artifacts_fn()
                return True

            with (
                patch.object(worker_module, "load_job_image", AsyncMock(return_value=pf)),
                patch.object(worker_module, "finalize_job_succeeded", AsyncMock(side_effect=fake_finalize)),
            ):
                outcome = await worker.process_job(job)

            self.assertEqual(outcome, "SUCCEEDED")
            self.assertEqual(src_file.read_bytes(), b"original-bytes")
            self.assertTrue((final_dir / "annotated_image.jpg").is_file())
            self.assertTrue((final_dir / "segmented_overlay.jpg").is_file())
            self.assertFalse((final_dir / "old_file.txt").exists())

            published_json = json.loads((final_dir / "results.json").read_text(encoding="utf-8"))
            self.assertEqual(published_json["annotated_image"], str(final_dir / "annotated_image.jpg"))
            self.assertEqual(published_json["objects"][0]["mask_path"], str(final_dir / "object_001_mask.png"))
            self.assertNotIn(".staging", json.dumps(published_json))
            self.assertEqual(list((processed_dir / ".staging").iterdir()), [])
            self.assertEqual(list((processed_dir / ".backup").iterdir()), [])

    async def test_graceful_shutdown_waits_for_active_job_and_keeps_heartbeat_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            img_stem = str(uuid4())
            started = threading.Event()
            allow_finish = threading.Event()

            def slow_process(image_path: str, output_dir: str, prompt_profile: str):
                started.set()
                allow_finish.wait(timeout=5)
                _write_staged_success_files(Path(output_dir), with_overlay=False)
                return {}

            pipeline = SimpleNamespace(models_loaded=True, process_image=slow_process)
            worker, uploads_dir, _ = self._make_worker(
                tmp_path,
                pipeline,
                heartbeat_interval_seconds=0.01,
            )
            src_file = uploads_dir / f"{img_stem}.jpg"
            src_file.write_bytes(b"orig")

            job = _make_job(
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                worker_id="test-worker-1",
                lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
            pf = SimpleNamespace(id=job.image_id, project_id=job.project_id, storage_path=str(src_file))
            renew_mock = AsyncMock(return_value=datetime.now(timezone.utc) + timedelta(minutes=5))

            with (
                patch.object(worker_module, "load_job_image", AsyncMock(return_value=pf)),
                patch.object(worker_module, "renew_job_lease", renew_mock),
                patch.object(worker_module, "finalize_job_succeeded", AsyncMock(return_value=True)),
                patch.object(worker_module, "claim_next_job", AsyncMock(return_value=job)),
                patch.object(worker_module, "recover_stale_jobs", AsyncMock(return_value={"requeued": 0, "failed": 0})),
                patch.object(worker_module, "close_database", AsyncMock()) as close_db_mock,
            ):
                runner = asyncio.create_task(worker.run_forever())
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                worker.request_shutdown()
                for _ in range(50):
                    if renew_mock.await_count >= 1:
                        break
                    await asyncio.sleep(0.01)
                self.assertGreaterEqual(renew_mock.await_count, 1)
                allow_finish.set()
                await runner

            close_db_mock.assert_awaited_once()

    async def test_run_once_claimed_and_empty_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = MagicMock(models_loaded=True)
            worker, _, _ = self._make_worker(Path(tmp), pipeline)

            # Empty queue -> run_once returns False
            with (
                patch.object(worker_module, "recover_stale_jobs", AsyncMock(return_value={"requeued": 0, "failed": 0})),
                patch.object(worker_module, "claim_next_job", AsyncMock(return_value=None)),
            ):
                self.assertFalse(await worker.run_once())

            # Claimed job -> process_job invoked, run_once returns True
            job = _make_job(status=InferenceJobStatus.PROCESSING, attempts=1, worker_id="test-worker-1")
            with (
                patch.object(worker_module, "recover_stale_jobs", AsyncMock(return_value={"requeued": 0, "failed": 0})),
                patch.object(worker_module, "claim_next_job", AsyncMock(return_value=job)),
                patch.object(worker, "process_job", AsyncMock(return_value="SUCCEEDED")) as proc_mock,
            ):
                self.assertTrue(await worker.run_once())
                proc_mock.assert_awaited_once_with(job)


class TestWorkerCLI(unittest.TestCase):
    def test_cli_once_flag_runs_startup_run_once_and_closes_database(self):
        fake_worker = MagicMock()
        fake_worker.config = WorkerConfig(worker_id="cli-worker")
        fake_worker.startup = AsyncMock()
        fake_worker.run_once = AsyncMock(return_value=False)
        fake_worker.request_shutdown = MagicMock()

        with (
            patch.object(worker_module, "GPUInferenceWorker", return_value=fake_worker),
            patch.object(worker_module, "close_database", AsyncMock()) as close_db_mock,
        ):
            worker_main(["--once"])

        fake_worker.startup.assert_awaited_once()
        fake_worker.run_once.assert_awaited_once()
        close_db_mock.assert_awaited_once()


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires a dedicated TEST_DATABASE_URL PostgreSQL instance for live FOR UPDATE SKIP LOCKED verification.",
)
class TestPostgreSQLSkipLockedIntegration(unittest.IsolatedAsyncioTestCase):
    async def _create_verified_test_engine(self):
        from sqlalchemy import text
        from sqlalchemy.engine import make_url
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        raw_url = os.environ["TEST_DATABASE_URL"].strip()
        parsed_url = make_url(raw_url)
        if parsed_url.get_backend_name() != "postgresql":
            self.fail("TEST_DATABASE_URL must use a PostgreSQL backend.")
        if (parsed_url.database or "").strip().lower() == "sitesyncai":
            self.fail("Refusing to run concurrency test against development database 'sitesyncai'.")

        engine = create_async_engine(parsed_url, poolclass=NullPool)
        try:
            async with engine.connect() as check_conn:
                current_db = (await check_conn.execute(text("SELECT current_database()"))).scalar_one()
                if str(current_db).strip().lower() == "sitesyncai":
                    self.fail("Connected database resolved to 'sitesyncai'; aborting immediately.")
        except BaseException:
            await engine.dispose()
            raise

        session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
        return engine, session_factory

    @staticmethod
    def _build_test_ids():
        return {
            "run_tag": uuid4().hex[:12],
            "user_id": uuid4(),
            "project_id": uuid4(),
            "image_1_id": uuid4(),
            "image_2_id": uuid4(),
            "job_1_id": uuid4(),
            "job_2_id": uuid4(),
        }

    @staticmethod
    async def _insert_two_queued_jobs(session_factory, ids):
        from backend.models.project import Project
        from backend.models.project_file import ProjectFile, ProjectFileType
        from backend.models.user import User

        run_tag = ids["run_tag"]
        early_ts = datetime(2000, 1, 1, 0, 0, tzinfo=timezone.utc)

        async with session_factory() as setup_session:
            user = User(
                id=ids["user_id"],
                google_id=f"skip-locked-test-{run_tag}",
                email=f"skip-locked-{run_tag}@example.test",
                full_name="Skip Locked Test User",
                is_active=True,
                email_verified=True,
            )
            project = Project(
                id=ids["project_id"],
                project_name=f"skip-locked-test-{run_tag}",
                owner_id=ids["user_id"],
            )
            img_1 = ProjectFile(
                id=ids["image_1_id"],
                project_id=ids["project_id"],
                uploaded_by=ids["user_id"],
                original_filename="test_1.jpg",
                stored_filename=f"{ids['image_1_id']}.jpg",
                file_type=ProjectFileType.SITE_IMAGE,
                file_format="jpeg",
                mime_type="image/jpeg",
                storage_path=f"/nonexistent/{ids['image_1_id']}.jpg",
                file_size=123,
            )
            img_2 = ProjectFile(
                id=ids["image_2_id"],
                project_id=ids["project_id"],
                uploaded_by=ids["user_id"],
                original_filename="test_2.jpg",
                stored_filename=f"{ids['image_2_id']}.jpg",
                file_type=ProjectFileType.SITE_IMAGE,
                file_format="jpeg",
                mime_type="image/jpeg",
                storage_path=f"/nonexistent/{ids['image_2_id']}.jpg",
                file_size=123,
            )
            job_1 = InferenceJob(
                id=ids["job_1_id"],
                project_id=ids["project_id"],
                image_id=ids["image_1_id"],
                status=InferenceJobStatus.QUEUED,
                prompt_profile="general",
                processing_version="pipeline_v1",
                attempts=0,
                max_attempts=3,
                created_at=early_ts,
            )
            job_2 = InferenceJob(
                id=ids["job_2_id"],
                project_id=ids["project_id"],
                image_id=ids["image_2_id"],
                status=InferenceJobStatus.QUEUED,
                prompt_profile="general",
                processing_version="pipeline_v1",
                attempts=0,
                max_attempts=3,
                created_at=early_ts + timedelta(seconds=1),
            )
            setup_session.add_all([user, project, img_1, img_2])
            await setup_session.flush()
            setup_session.add_all([job_1, job_2])
            await setup_session.commit()

    @staticmethod
    async def _cleanup_test_records(session_factory, ids):
        from sqlalchemy import delete

        from backend.models.project import Project
        from backend.models.project_file import ProjectFile
        from backend.models.user import User

        async with session_factory() as cleanup_session:
            await cleanup_session.execute(
                delete(InferenceJob).where(
                    InferenceJob.id.in_([ids["job_1_id"], ids["job_2_id"]])
                )
            )
            await cleanup_session.execute(
                delete(ProjectFile).where(
                    ProjectFile.id.in_([ids["image_1_id"], ids["image_2_id"]])
                )
            )
            await cleanup_session.execute(
                delete(Project).where(Project.id == ids["project_id"])
            )
            await cleanup_session.execute(
                delete(User).where(User.id == ids["user_id"])
            )
            await cleanup_session.commit()

    async def test_concurrent_claims_do_not_double_claim(self):
        from sqlalchemy import select, text

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        worker_a_id = f"test-worker-a-{ids['run_tag']}"
        worker_b_id = f"test-worker-b-{ids['run_tag']}"

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_two_queued_jobs(session_factory, ids)

            barrier = asyncio.Barrier(2)

            async def _claim_with_independent_session(worker_id: str):
                async with session_factory() as claim_session:
                    backend_pid = (
                        await claim_session.execute(text("SELECT pg_backend_pid()"))
                    ).scalar_one()
                    # End the read transaction before synchronizing so claim_next_job
                    # executes its own clean FOR UPDATE SKIP LOCKED transaction.
                    await claim_session.rollback()
                    await barrier.wait()
                    claimed = await job_service.claim_next_job(
                        claim_session,
                        worker_id=worker_id,
                        lease_seconds=120,
                    )
                    return backend_pid, claimed

            (pid_a, claimed_a), (pid_b, claimed_b) = await asyncio.gather(
                _claim_with_independent_session(worker_a_id),
                _claim_with_independent_session(worker_b_id),
            )

            self.assertNotEqual(pid_a, pid_b, "Expected two distinct PostgreSQL backend connections.")
            self.assertIsNotNone(claimed_a)
            self.assertIsNotNone(claimed_b)
            self.assertNotEqual(claimed_a.id, claimed_b.id)
            self.assertEqual({claimed_a.id, claimed_b.id}, {ids["job_1_id"], ids["job_2_id"]})

            async with session_factory() as verify_session:
                rows = (
                    await verify_session.execute(
                        select(InferenceJob).where(
                            InferenceJob.id.in_([ids["job_1_id"], ids["job_2_id"]])
                        )
                    )
                ).scalars().all()
                by_id = {row.id: row for row in rows}
                self.assertEqual(set(by_id.keys()), {ids["job_1_id"], ids["job_2_id"]})

                expected_workers = {
                    claimed_a.id: worker_a_id,
                    claimed_b.id: worker_b_id,
                }
                for jid, expected_worker in expected_workers.items():
                    row = by_id[jid]
                    self.assertEqual(row.status, InferenceJobStatus.PROCESSING)
                    self.assertEqual(row.attempts, 1)
                    self.assertEqual(row.worker_id, expected_worker)
                    self.assertIsNotNone(row.lease_expires_at)
                    self.assertIsNotNone(row.heartbeat_at)
                    self.assertIsNotNone(row.started_at)
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_test_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()


    async def test_claim_next_job_skips_locked_oldest_row(self):
        from sqlalchemy import select, text

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        worker_b_id = f"test-skip-worker-{ids['run_tag']}"

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_two_queued_jobs(session_factory, ids)

            async with session_factory() as session_a:
                try:
                    pid_a = (
                        await session_a.execute(text("SELECT pg_backend_pid()"))
                    ).scalar_one()
                    locked_id = (
                        await session_a.execute(
                            select(InferenceJob.id)
                            .where(InferenceJob.id == ids["job_1_id"])
                            .with_for_update()
                        )
                    ).scalar_one()
                    self.assertEqual(locked_id, ids["job_1_id"])

                    async with session_factory() as session_b:
                        pid_b = (
                            await session_b.execute(text("SELECT pg_backend_pid()"))
                        ).scalar_one()
                        await session_b.rollback()
                        self.assertNotEqual(
                            pid_a,
                            pid_b,
                            "Expected two distinct PostgreSQL backend connections.",
                        )
                        claimed = await asyncio.wait_for(
                            job_service.claim_next_job(
                                session_b,
                                worker_id=worker_b_id,
                                lease_seconds=120,
                            ),
                            timeout=5.0,
                        )
                finally:
                    await session_a.rollback()

            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.id, ids["job_2_id"])

            async with session_factory() as verify_session:
                rows = (
                    await verify_session.execute(
                        select(InferenceJob).where(
                            InferenceJob.id.in_([ids["job_1_id"], ids["job_2_id"]])
                        )
                    )
                ).scalars().all()
                by_id = {row.id: row for row in rows}
                self.assertEqual(set(by_id.keys()), {ids["job_1_id"], ids["job_2_id"]})

                job_1 = by_id[ids["job_1_id"]]
                self.assertEqual(job_1.status, InferenceJobStatus.QUEUED)
                self.assertEqual(job_1.attempts, 0)
                self.assertIsNone(job_1.worker_id)

                job_2 = by_id[ids["job_2_id"]]
                self.assertEqual(job_2.status, InferenceJobStatus.PROCESSING)
                self.assertEqual(job_2.attempts, 1)
                self.assertEqual(job_2.worker_id, worker_b_id)
                self.assertIsNotNone(job_2.lease_expires_at)
                self.assertIsNotNone(job_2.heartbeat_at)
                self.assertIsNotNone(job_2.started_at)
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_test_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires a dedicated TEST_DATABASE_URL PostgreSQL instance for live recovery and fencing verification.",
)
class TestPostgreSQLRecoveryAndFencingIntegration(TestPostgreSQLSkipLockedIntegration):
    @staticmethod
    async def _insert_single_job(
        session_factory,
        ids,
        *,
        status=InferenceJobStatus.QUEUED,
        attempts=0,
        max_attempts=3,
        worker_id=None,
        lease_offset_seconds=None,
        heartbeat_offset_seconds=None,
        created_at=None,
    ):
        from sqlalchemy import func, select

        from backend.models.project import Project
        from backend.models.project_file import ProjectFile, ProjectFileType
        from backend.models.user import User

        run_tag = ids["run_tag"]
        ts = created_at or datetime(2000, 1, 2, 0, 0, tzinfo=timezone.utc)

        async with session_factory() as session:
            db_now = (await session.execute(select(func.now()))).scalar_one()
            lease_ts = (
                db_now + timedelta(seconds=lease_offset_seconds)
                if lease_offset_seconds is not None
                else None
            )
            hb_ts = (
                db_now + timedelta(seconds=heartbeat_offset_seconds)
                if heartbeat_offset_seconds is not None
                else None
            )
            user = User(
                id=ids["user_id"],
                google_id=f"recovery-test-{run_tag}",
                email=f"recovery-{run_tag}@example.test",
                full_name="Recovery Test User",
                is_active=True,
                email_verified=True,
            )
            project = Project(
                id=ids["project_id"],
                project_name=f"recovery-test-{run_tag}",
                owner_id=ids["user_id"],
            )
            img = ProjectFile(
                id=ids["image_1_id"],
                project_id=ids["project_id"],
                uploaded_by=ids["user_id"],
                original_filename="synthetic.jpg",
                stored_filename=f"{ids['image_1_id']}.jpg",
                file_type=ProjectFileType.SITE_IMAGE,
                file_format="jpeg",
                mime_type="image/jpeg",
                storage_path=f"/nonexistent/{ids['image_1_id']}.jpg",
                file_size=64,
            )
            session.add_all([user, project, img])
            await session.flush()

            job = InferenceJob(
                id=ids["job_1_id"],
                project_id=ids["project_id"],
                image_id=ids["image_1_id"],
                status=status,
                prompt_profile="general",
                processing_version="pipeline_v1",
                attempts=attempts,
                max_attempts=max_attempts,
                worker_id=worker_id,
                lease_expires_at=lease_ts,
                heartbeat_at=hb_ts,
                created_at=ts,
            )
            session.add(job)
            await session.commit()

    @staticmethod
    async def _cleanup_single_job_records(session_factory, ids):
        from sqlalchemy import delete

        from backend.models.project import Project
        from backend.models.project_file import ProjectFile
        from backend.models.user import User

        async with session_factory() as cleanup_session:
            await cleanup_session.execute(
                delete(InferenceJob).where(InferenceJob.id == ids["job_1_id"])
            )
            await cleanup_session.execute(
                delete(ProjectFile).where(ProjectFile.id == ids["image_1_id"])
            )
            await cleanup_session.execute(
                delete(Project).where(Project.id == ids["project_id"])
            )
            await cleanup_session.execute(
                delete(User).where(User.id == ids["user_id"])
            )
            await cleanup_session.commit()

    async def test_recover_stale_job_below_max_attempts_requeues(self):
        from sqlalchemy import select

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_single_job(
                session_factory,
                ids,
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                max_attempts=3,
                worker_id=f"worker-a-{ids['run_tag']}",
                lease_offset_seconds=-60,
                heartbeat_offset_seconds=-120,
            )

            async with session_factory() as rec_session:
                summary = await job_service.recover_stale_jobs(rec_session, limit=50)
            self.assertEqual(summary["requeued"], 1)
            self.assertEqual(summary["failed"], 0)

            async with session_factory() as verify_session:
                row = (
                    await verify_session.execute(
                        select(InferenceJob).where(InferenceJob.id == ids["job_1_id"])
                    )
                ).scalar_one()
                self.assertEqual(row.status, InferenceJobStatus.QUEUED)
                self.assertEqual(row.error_code, "LEASE_EXPIRED")
                self.assertIsNone(row.worker_id)
                self.assertIsNone(row.lease_expires_at)
                self.assertIsNone(row.heartbeat_at)
                self.assertEqual(row.attempts, 1)
                self.assertIsNone(row.completed_at)
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_single_job_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    async def test_recover_stale_job_at_max_attempts_fails_and_is_unclaimable(self):
        from sqlalchemy import select

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_single_job(
                session_factory,
                ids,
                status=InferenceJobStatus.PROCESSING,
                attempts=3,
                max_attempts=3,
                worker_id=f"worker-a-{ids['run_tag']}",
                lease_offset_seconds=-60,
                heartbeat_offset_seconds=-120,
            )

            async with session_factory() as rec_session:
                summary = await job_service.recover_stale_jobs(rec_session, limit=50)
            self.assertEqual(summary["requeued"], 0)
            self.assertEqual(summary["failed"], 1)

            async with session_factory() as verify_session:
                row = (
                    await verify_session.execute(
                        select(InferenceJob).where(InferenceJob.id == ids["job_1_id"])
                    )
                ).scalar_one()
                self.assertEqual(row.status, InferenceJobStatus.FAILED)
                self.assertEqual(row.error_code, "LEASE_EXPIRED_MAX_ATTEMPTS")
                self.assertIsNotNone(row.completed_at)
                self.assertIsNone(row.lease_expires_at)
                self.assertEqual(row.attempts, 3)

            async with session_factory() as claim_session:
                claimed = await job_service.claim_next_job(
                    claim_session,
                    worker_id=f"worker-b-{ids['run_tag']}",
                    lease_seconds=120,
                )
                self.assertIsNone(claimed)
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_single_job_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    async def test_mark_job_failed_or_retry_persists_expected_transitions(self):
        from sqlalchemy import select

        cases = [
            (1, 3, True, "PIPELINE_EXECUTION_ERROR", InferenceJobStatus.QUEUED),
            (3, 3, True, "PIPELINE_EXECUTION_ERROR", InferenceJobStatus.FAILED),
            (1, 3, False, "CORRUPT_OR_MISSING_IMAGE", InferenceJobStatus.FAILED),
        ]

        for attempts, max_attempts, retryable, error_code, expected_status in cases:
            cleanup_allowed = False
            engine = None
            session_factory = None
            ids = self._build_test_ids()
            worker_id = f"worker-{ids['run_tag']}"
            try:
                engine, session_factory = await self._create_verified_test_engine()
                cleanup_allowed = True

                await self._insert_single_job(
                    session_factory,
                    ids,
                    status=InferenceJobStatus.PROCESSING,
                    attempts=attempts,
                    max_attempts=max_attempts,
                    worker_id=worker_id,
                    lease_offset_seconds=120,
                    heartbeat_offset_seconds=0,
                )

                async with session_factory() as s:
                    result_status = await job_service.mark_job_failed_or_retry(
                        s,
                        job_id=ids["job_1_id"],
                        worker_id=worker_id,
                        claimed_attempts=attempts,
                        error_code=error_code,
                        retryable=retryable,
                    )
                self.assertEqual(result_status, expected_status)

                async with session_factory() as verify_session:
                    row = (
                        await verify_session.execute(
                            select(InferenceJob).where(InferenceJob.id == ids["job_1_id"])
                        )
                    ).scalar_one()
                    self.assertEqual(row.status, expected_status)
                    self.assertEqual(row.attempts, attempts)
                    self.assertEqual(row.error_code, error_code)
                    self.assertIsNone(row.lease_expires_at)
                    if expected_status is InferenceJobStatus.QUEUED:
                        self.assertIsNone(row.worker_id)
                        self.assertIsNone(row.heartbeat_at)
                        self.assertIsNone(row.completed_at)
                    else:
                        self.assertIsNotNone(row.completed_at)
            finally:
                try:
                    if cleanup_allowed and session_factory is not None:
                        await self._cleanup_single_job_records(session_factory, ids)
                finally:
                    if engine is not None:
                        await engine.dispose()

    async def test_worker_a_fenced_out_after_lease_expiry_and_worker_b_reclaim(self):
        from sqlalchemy import func, select, update

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        worker_a = f"worker-a-{ids['run_tag']}"
        worker_b = f"worker-b-{ids['run_tag']}"

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_single_job(
                session_factory,
                ids,
                status=InferenceJobStatus.QUEUED,
                attempts=0,
                max_attempts=3,
            )

            async with session_factory() as s_a:
                job_a = await job_service.claim_next_job(
                    s_a, worker_id=worker_a, lease_seconds=120
                )
            self.assertIsNotNone(job_a)
            self.assertEqual(job_a.id, ids["job_1_id"])
            self.assertEqual(job_a.attempts, 1)
            self.assertEqual(job_a.worker_id, worker_a)

            # Force Worker A's lease to expire using PostgreSQL server time.
            async with session_factory() as s_exp:
                await s_exp.execute(
                    update(InferenceJob)
                    .where(InferenceJob.id == ids["job_1_id"])
                    .values(lease_expires_at=func.now() - timedelta(seconds=60))
                )
                await s_exp.commit()

            async with session_factory() as s_rec:
                summary = await job_service.recover_stale_jobs(s_rec, limit=50)
            self.assertEqual(summary["requeued"], 1)

            async with session_factory() as s_b:
                job_b = await job_service.claim_next_job(
                    s_b, worker_id=worker_b, lease_seconds=120
                )
            self.assertIsNotNone(job_b)
            self.assertEqual(job_b.id, ids["job_1_id"])
            self.assertEqual(job_b.attempts, 2)
            self.assertEqual(job_b.worker_id, worker_b)

            # Stale Worker A attempts every mutating worker operation and must be rejected.
            async with session_factory() as s_stale_renew:
                renewed = await job_service.renew_job_lease(
                    s_stale_renew,
                    job_id=ids["job_1_id"],
                    worker_id=worker_a,
                    claimed_attempts=1,
                    lease_seconds=120,
                )
            self.assertIsNone(renewed)

            async with session_factory() as s_stale_fail:
                failed_res = await job_service.mark_job_failed_or_retry(
                    s_stale_fail,
                    job_id=ids["job_1_id"],
                    worker_id=worker_a,
                    claimed_attempts=1,
                    error_code="STALE_ERROR",
                    retryable=False,
                )
            self.assertIsNone(failed_res)

            a_publish_called = False

            def _a_publish():
                nonlocal a_publish_called
                a_publish_called = True
                return None

            async with session_factory() as s_stale_fin:
                a_finalized = await job_service.finalize_job_succeeded(
                    s_stale_fin,
                    job_id=ids["job_1_id"],
                    worker_id=worker_a,
                    claimed_attempts=1,
                    publish_artifacts_fn=_a_publish,
                )
            self.assertFalse(a_finalized)
            self.assertFalse(a_publish_called)

            # Worker B retains ownership and can finalize successfully with a safe stub.
            b_publish_called = False

            def _b_publish():
                nonlocal b_publish_called
                b_publish_called = True
                return None

            async with session_factory() as s_b_fin:
                b_finalized = await job_service.finalize_job_succeeded(
                    s_b_fin,
                    job_id=ids["job_1_id"],
                    worker_id=worker_b,
                    claimed_attempts=2,
                    publish_artifacts_fn=_b_publish,
                )
            self.assertTrue(b_finalized)
            self.assertTrue(b_publish_called)

            async with session_factory() as verify_session:
                row = (
                    await verify_session.execute(
                        select(InferenceJob).where(InferenceJob.id == ids["job_1_id"])
                    )
                ).scalar_one()
                self.assertEqual(row.status, InferenceJobStatus.SUCCEEDED)
                self.assertEqual(row.attempts, 2)
                self.assertEqual(row.worker_id, worker_b)
                self.assertIsNone(row.lease_expires_at)
                self.assertIsNotNone(row.completed_at)
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_single_job_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    async def test_concurrent_recovery_skips_locked_stale_row(self):
        from sqlalchemy import func, select, text, update

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_two_queued_jobs(session_factory, ids)
            async with session_factory() as s_prep:
                await s_prep.execute(
                    update(InferenceJob)
                    .where(InferenceJob.id.in_([ids["job_1_id"], ids["job_2_id"]]))
                    .values(
                        status=InferenceJobStatus.PROCESSING,
                        attempts=1,
                        worker_id=f"crashed-worker-{ids['run_tag']}",
                        lease_expires_at=func.now() - timedelta(seconds=120),
                        heartbeat_at=func.now() - timedelta(seconds=180),
                    )
                )
                await s_prep.commit()

            async with session_factory() as session_a:
                try:
                    pid_a = (
                        await session_a.execute(text("SELECT pg_backend_pid()"))
                    ).scalar_one()
                    locked_id = (
                        await session_a.execute(
                            select(InferenceJob.id)
                            .where(InferenceJob.id == ids["job_1_id"])
                            .with_for_update()
                        )
                    ).scalar_one()
                    self.assertEqual(locked_id, ids["job_1_id"])

                    async with session_factory() as session_b:
                        pid_b = (
                            await session_b.execute(text("SELECT pg_backend_pid()"))
                        ).scalar_one()
                        await session_b.rollback()
                        self.assertNotEqual(pid_a, pid_b)
                        summary = await asyncio.wait_for(
                            job_service.recover_stale_jobs(session_b, limit=50),
                            timeout=5.0,
                        )
                finally:
                    await session_a.rollback()

            self.assertEqual(summary["requeued"], 1)
            self.assertEqual(summary["failed"], 0)

            async with session_factory() as verify_session:
                rows = (
                    await verify_session.execute(
                        select(InferenceJob).where(
                            InferenceJob.id.in_([ids["job_1_id"], ids["job_2_id"]])
                        )
                    )
                ).scalars().all()
                by_id = {row.id: row for row in rows}

                job_1 = by_id[ids["job_1_id"]]
                self.assertEqual(job_1.status, InferenceJobStatus.PROCESSING)
                self.assertEqual(job_1.attempts, 1)

                job_2 = by_id[ids["job_2_id"]]
                self.assertEqual(job_2.status, InferenceJobStatus.QUEUED)
                self.assertEqual(job_2.attempts, 1)
                self.assertEqual(job_2.error_code, "LEASE_EXPIRED")
                self.assertIsNone(job_2.worker_id)
                self.assertIsNone(job_2.lease_expires_at)
                self.assertIsNone(job_2.heartbeat_at)
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_test_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()


@unittest.skipUnless(
    os.getenv("TEST_DATABASE_URL"),
    "Requires a dedicated TEST_DATABASE_URL PostgreSQL instance for live crash recovery and reconciliation verification.",
)
class TestPostgreSQLCrashRecoveryAndReconciliationIntegration(unittest.IsolatedAsyncioTestCase):
    async def _create_verified_test_engine(self):
        return await TestPostgreSQLSkipLockedIntegration._create_verified_test_engine(self)

    @staticmethod
    def _build_test_ids():
        return TestPostgreSQLSkipLockedIntegration._build_test_ids()

    @staticmethod
    async def _insert_single_job(session_factory, ids, **kwargs):
        return await TestPostgreSQLRecoveryAndFencingIntegration._insert_single_job(
            session_factory, ids, **kwargs
        )

    @staticmethod
    async def _insert_two_queued_jobs(session_factory, ids):
        return await TestPostgreSQLSkipLockedIntegration._insert_two_queued_jobs(
            session_factory, ids
        )

    @staticmethod
    async def _cleanup_single_job_records(session_factory, ids):
        return await TestPostgreSQLRecoveryAndFencingIntegration._cleanup_single_job_records(
            session_factory, ids
        )

    @staticmethod
    async def _cleanup_test_records(session_factory, ids):
        return await TestPostgreSQLSkipLockedIntegration._cleanup_test_records(
            session_factory, ids
        )

    @staticmethod
    def _write_backup_entry(processed_dir: Path, stem: str, job_id, attempt: int, content: str):
        backup_root = processed_dir / ".backup"
        backup_root.mkdir(parents=True, exist_ok=True)
        backup_name = f"{stem}__{job_id}__attempt{attempt}__deadbeef"
        backup_dir = backup_root / backup_name
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "results.json").write_text(content, encoding="utf-8")
        meta_path = backup_root / f"{backup_name}.meta.json"
        meta_path.write_text(
            json.dumps(
                {
                    "stem": stem,
                    "job_id": str(job_id),
                    "attempt": attempt,
                    "processing_version": "pipeline_v1",
                }
            ),
            encoding="utf-8",
        )
        return backup_dir, meta_path

    @staticmethod
    def _write_staging_entry(processed_dir: Path, stem: str, job_id, attempt: int, content: str = "partial"):
        staging_root = processed_dir / ".staging"
        staging_root.mkdir(parents=True, exist_ok=True)
        staging_dir = staging_root / f"{stem}__{job_id}__attempt{attempt}"
        staging_dir.mkdir(parents=True, exist_ok=True)
        (staging_dir / "results.json").write_text(content, encoding="utf-8")
        return staging_dir

    async def test_crash_during_inference_requeues_and_removes_staging_only(self):
        from sqlalchemy import select

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        stem = f"crash_a_{ids['run_tag']}"

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_single_job(
                session_factory,
                ids,
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                max_attempts=3,
                worker_id=f"dead-worker-{ids['run_tag']}",
                lease_offset_seconds=-120,
                heartbeat_offset_seconds=-180,
            )

            with tempfile.TemporaryDirectory() as tmp:
                processed_dir = Path(tmp) / "processed"
                processed_dir.mkdir()
                staging_dir = self._write_staging_entry(processed_dir, stem, ids["job_1_id"], 1)
                final_dir = processed_dir / stem
                final_dir.mkdir()
                (final_dir / "results.json").write_text('{"sentinel": "committed_v0"}', encoding="utf-8")
                unrelated_dir = processed_dir / f"unrelated_{ids['run_tag']}"
                unrelated_dir.mkdir()
                (unrelated_dir / "keep.txt").write_text("keep", encoding="utf-8")

                async with session_factory() as rec_session:
                    rec_summary = await job_service.recover_stale_jobs(rec_session, limit=50)
                self.assertEqual(rec_summary["requeued"], 1)
                self.assertEqual(rec_summary["failed"], 0)

                fs_summary_1 = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                self.assertEqual(fs_summary_1["staging_removed"], 1)
                self.assertFalse(staging_dir.exists())
                self.assertEqual(
                    (final_dir / "results.json").read_text(encoding="utf-8"),
                    '{"sentinel": "committed_v0"}',
                )
                self.assertTrue((unrelated_dir / "keep.txt").is_file())

                fs_summary_2 = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                self.assertEqual(
                    fs_summary_2,
                    {"backups_restored": 0, "backups_pruned": 0, "staging_removed": 0},
                )

            async with session_factory() as verify_session:
                row = (
                    await verify_session.execute(
                        select(InferenceJob).where(InferenceJob.id == ids["job_1_id"])
                    )
                ).scalar_one()
                self.assertEqual(row.status, InferenceJobStatus.QUEUED)
                self.assertEqual(row.error_code, "LEASE_EXPIRED")
                self.assertIsNone(row.worker_id)
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_single_job_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    async def test_crash_during_promotion_restores_backup_when_final_dir_missing(self):
        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        stem = f"crash_b1_{ids['run_tag']}"

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_single_job(
                session_factory,
                ids,
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                max_attempts=3,
                worker_id=f"dead-worker-{ids['run_tag']}",
                lease_offset_seconds=-120,
                heartbeat_offset_seconds=-180,
            )

            with tempfile.TemporaryDirectory() as tmp:
                processed_dir = Path(tmp) / "processed"
                processed_dir.mkdir()
                backup_content = '{"sentinel": "backup_b1"}'
                backup_dir, meta_path = self._write_backup_entry(
                    processed_dir, stem, ids["job_1_id"], 1, backup_content
                )
                final_dir = processed_dir / stem
                self.assertFalse(final_dir.exists())

                summary = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                self.assertEqual(summary["backups_restored"], 1)
                self.assertFalse(backup_dir.exists())
                self.assertFalse(meta_path.exists())
                self.assertTrue(final_dir.is_dir())
                self.assertEqual(
                    (final_dir / "results.json").read_text(encoding="utf-8"),
                    backup_content,
                )
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_single_job_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    async def test_crash_during_promotion_replaces_uncommitted_final_dir_with_backup(self):
        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        stem = f"crash_b2_{ids['run_tag']}"

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_single_job(
                session_factory,
                ids,
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                max_attempts=3,
                worker_id=f"dead-worker-{ids['run_tag']}",
                lease_offset_seconds=-120,
                heartbeat_offset_seconds=-180,
            )

            with tempfile.TemporaryDirectory() as tmp:
                processed_dir = Path(tmp) / "processed"
                processed_dir.mkdir()
                backup_content = '{"sentinel": "backup_b2_valid"}'
                backup_dir, meta_path = self._write_backup_entry(
                    processed_dir, stem, ids["job_1_id"], 1, backup_content
                )
                final_dir = processed_dir / stem
                final_dir.mkdir()
                (final_dir / "results.json").write_text('{"sentinel": "uncommitted"}', encoding="utf-8")
                (final_dir / ".job_manifest.json").write_text(
                    json.dumps(
                        {
                            "job_id": str(ids["job_1_id"]),
                            "attempt": 1,
                            "processing_version": "pipeline_v1",
                        }
                    ),
                    encoding="utf-8",
                )

                summary = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                self.assertEqual(summary["backups_restored"], 1)
                self.assertFalse(backup_dir.exists())
                self.assertFalse(meta_path.exists())
                self.assertFalse((final_dir / ".job_manifest.json").exists())
                self.assertEqual(
                    (final_dir / "results.json").read_text(encoding="utf-8"),
                    backup_content,
                )
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_single_job_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    async def test_crash_after_db_commit_prunes_backup_and_preserves_final_dir(self):
        from sqlalchemy import select

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        stem = f"crash_c_{ids['run_tag']}"

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_single_job(
                session_factory,
                ids,
                status=InferenceJobStatus.SUCCEEDED,
                attempts=1,
                max_attempts=3,
                worker_id=None,
                lease_offset_seconds=None,
                heartbeat_offset_seconds=None,
            )

            with tempfile.TemporaryDirectory() as tmp:
                processed_dir = Path(tmp) / "processed"
                processed_dir.mkdir()
                backup_dir, meta_path = self._write_backup_entry(
                    processed_dir, stem, ids["job_1_id"], 1, '{"sentinel": "old_backup"}'
                )
                final_dir = processed_dir / stem
                final_dir.mkdir()
                final_content = '{"sentinel": "new_committed"}'
                (final_dir / "results.json").write_text(final_content, encoding="utf-8")

                summary_1 = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                self.assertEqual(summary_1["backups_pruned"], 1)
                self.assertFalse(backup_dir.exists())
                self.assertFalse(meta_path.exists())
                self.assertEqual(
                    (final_dir / "results.json").read_text(encoding="utf-8"),
                    final_content,
                )

                summary_2 = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                self.assertEqual(
                    summary_2,
                    {"backups_restored": 0, "backups_pruned": 0, "staging_removed": 0},
                )
                self.assertEqual(
                    (final_dir / "results.json").read_text(encoding="utf-8"),
                    final_content,
                )

            async with session_factory() as verify_session:
                row = (
                    await verify_session.execute(
                        select(InferenceJob).where(InferenceJob.id == ids["job_1_id"])
                    )
                ).scalar_one()
                self.assertEqual(row.status, InferenceJobStatus.SUCCEEDED)
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_single_job_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    async def test_active_lease_protects_staging_and_backup_from_reconciliation(self):
        from sqlalchemy import func, update

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        stem_active = f"active_{ids['run_tag']}"
        stem_expired = f"expired_{ids['run_tag']}"

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_two_queued_jobs(session_factory, ids)
            async with session_factory() as s_prep:
                await s_prep.execute(
                    update(InferenceJob)
                    .where(InferenceJob.id == ids["job_1_id"])
                    .values(
                        status=InferenceJobStatus.PROCESSING,
                        attempts=1,
                        worker_id=f"live-worker-{ids['run_tag']}",
                        lease_expires_at=func.now() + timedelta(seconds=300),
                        heartbeat_at=func.now(),
                    )
                )
                await s_prep.execute(
                    update(InferenceJob)
                    .where(InferenceJob.id == ids["job_2_id"])
                    .values(
                        status=InferenceJobStatus.PROCESSING,
                        attempts=1,
                        worker_id=f"dead-worker-{ids['run_tag']}",
                        lease_expires_at=func.now() - timedelta(seconds=120),
                        heartbeat_at=func.now() - timedelta(seconds=180),
                    )
                )
                await s_prep.commit()

            with tempfile.TemporaryDirectory() as tmp:
                processed_dir = Path(tmp) / "processed"
                processed_dir.mkdir()

                active_staging = self._write_staging_entry(processed_dir, stem_active, ids["job_1_id"], 1)
                active_backup, active_meta = self._write_backup_entry(
                    processed_dir, stem_active, ids["job_1_id"], 1, '{"sentinel": "active_backup"}'
                )

                expired_staging = self._write_staging_entry(processed_dir, stem_expired, ids["job_2_id"], 1)
                expired_backup, expired_meta = self._write_backup_entry(
                    processed_dir, stem_expired, ids["job_2_id"], 1, '{"sentinel": "expired_backup"}'
                )

                summary = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                self.assertEqual(summary["staging_removed"], 1)
                self.assertEqual(summary["backups_restored"], 1)

                self.assertTrue(active_staging.is_dir())
                self.assertTrue(active_backup.is_dir())
                self.assertTrue(active_meta.is_file())

                self.assertFalse(expired_staging.exists())
                self.assertFalse(expired_backup.exists())
                self.assertFalse(expired_meta.exists())
                self.assertEqual(
                    (processed_dir / stem_expired / "results.json").read_text(encoding="utf-8"),
                    '{"sentinel": "expired_backup"}',
                )
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_test_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    async def test_reconciliation_idempotency_across_repeated_runs(self):
        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        stem = f"idem_{ids['run_tag']}"

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            await self._insert_single_job(
                session_factory,
                ids,
                status=InferenceJobStatus.PROCESSING,
                attempts=1,
                max_attempts=3,
                worker_id=f"dead-worker-{ids['run_tag']}",
                lease_offset_seconds=-120,
                heartbeat_offset_seconds=-180,
            )

            with tempfile.TemporaryDirectory() as tmp:
                processed_dir = Path(tmp) / "processed"
                processed_dir.mkdir()
                self._write_staging_entry(processed_dir, stem, ids["job_1_id"], 1)
                self._write_backup_entry(
                    processed_dir, stem, ids["job_1_id"], 1, '{"sentinel": "restored"}'
                )

                first = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                second = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                third = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )

                self.assertEqual(
                    first,
                    {"backups_restored": 1, "backups_pruned": 0, "staging_removed": 1},
                )
                self.assertEqual(
                    second,
                    {"backups_restored": 0, "backups_pruned": 0, "staging_removed": 0},
                )
                self.assertEqual(third, second)
                self.assertEqual(
                    (processed_dir / stem / "results.json").read_text(encoding="utf-8"),
                    '{"sentinel": "restored"}',
                )
        finally:
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_single_job_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()

    async def test_real_subprocess_termination_recovery_and_reconciliation(self):
        import subprocess
        import sys
        import textwrap

        from sqlalchemy import func, select, update

        cleanup_allowed = False
        engine = None
        session_factory = None
        ids = self._build_test_ids()
        stem = f"subproc_{ids['run_tag']}"
        proc = None

        try:
            engine, session_factory = await self._create_verified_test_engine()
            cleanup_allowed = True

            with tempfile.TemporaryDirectory() as tmp:
                processed_dir = Path(tmp) / "processed"
                processed_dir.mkdir()

                child_script = textwrap.dedent(
                    """
                    import asyncio, json, os, sys, time
                    from pathlib import Path
                    from uuid import UUID
                    from sqlalchemy import text
                    from sqlalchemy.engine import make_url
                    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
                    from sqlalchemy.pool import NullPool

                    if sys.platform == "win32":
                        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

                    async def main():
                        url = make_url(os.environ["TEST_DATABASE_URL"].strip())
                        engine = create_async_engine(url, poolclass=NullPool)
                        try:
                            async with engine.connect() as conn:
                                db_name = (await conn.execute(text("SELECT current_database()"))).scalar_one()
                                if str(db_name).strip().lower() != "sitesyncai_concurrency_test":
                                    raise RuntimeError(f"Unexpected DB: {db_name}")

                            sf = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
                            from backend.models.inference_job import InferenceJob, InferenceJobStatus
                            from backend.models.project import Project
                            from backend.models.project_file import ProjectFile, ProjectFileType
                            from backend.models.user import User

                            ids = {k: (UUID(v) if k.endswith("_id") else v) for k, v in json.loads(sys.argv[1]).items()}
                            processed = Path(sys.argv[2])
                            stem = sys.argv[3]

                            async with sf() as s:
                                s.add_all([
                                    User(
                                        id=ids["user_id"],
                                        google_id=f"subproc-{ids['run_tag']}",
                                        email=f"subproc-{ids['run_tag']}@example.test",
                                        full_name="Subprocess Test User",
                                        is_active=True,
                                        email_verified=True,
                                    ),
                                    Project(
                                        id=ids["project_id"],
                                        project_name=f"subproc-{ids['run_tag']}",
                                        owner_id=ids["user_id"],
                                    ),
                                    ProjectFile(
                                        id=ids["image_1_id"],
                                        project_id=ids["project_id"],
                                        uploaded_by=ids["user_id"],
                                        original_filename="subproc.jpg",
                                        stored_filename=f"{ids['image_1_id']}.jpg",
                                        file_type=ProjectFileType.SITE_IMAGE,
                                        file_format="jpeg",
                                        mime_type="image/jpeg",
                                        storage_path=f"/nonexistent/{ids['image_1_id']}.jpg",
                                        file_size=64,
                                    ),
                                ])
                                await s.flush()
                                s.add(
                                    InferenceJob(
                                        id=ids["job_1_id"],
                                        project_id=ids["project_id"],
                                        image_id=ids["image_1_id"],
                                        status=InferenceJobStatus.PROCESSING,
                                        prompt_profile="general",
                                        processing_version="pipeline_v1",
                                        attempts=1,
                                        max_attempts=3,
                                        worker_id=f"subproc-worker-{ids['run_tag']}",
                                    )
                                )
                                await s.commit()

                            backup_root = processed / ".backup"
                            backup_root.mkdir(parents=True, exist_ok=True)
                            bname = f"{stem}__{ids['job_1_id']}__attempt1__cafebabe"
                            bdir = backup_root / bname
                            bdir.mkdir(parents=True, exist_ok=True)
                            (bdir / "results.json").write_text('{"sentinel": "pre_crash_backup"}', encoding="utf-8")
                            (backup_root / f"{bname}.meta.json").write_text(
                                json.dumps({
                                    "stem": stem,
                                    "job_id": str(ids["job_1_id"]),
                                    "attempt": 1,
                                    "processing_version": "pipeline_v1",
                                }),
                                encoding="utf-8",
                            )
                            sdir = processed / ".staging" / f"{stem}__{ids['job_1_id']}__attempt1"
                            sdir.mkdir(parents=True, exist_ok=True)
                            (sdir / "results.json").write_text("partial", encoding="utf-8")
                            fdir = processed / stem
                            fdir.mkdir(parents=True, exist_ok=True)
                            (fdir / "results.json").write_text('{"sentinel": "uncommitted_child"}', encoding="utf-8")
                            (fdir / ".job_manifest.json").write_text(
                                json.dumps({
                                    "job_id": str(ids["job_1_id"]),
                                    "attempt": 1,
                                    "processing_version": "pipeline_v1",
                                }),
                                encoding="utf-8",
                            )

                            print("READY_FOR_TERMINATION", flush=True)
                            time.sleep(60)
                        finally:
                            await engine.dispose()

                    asyncio.run(main())
                    """
                )

                serialized_ids = json.dumps(
                    {k: str(v) for k, v in ids.items()}
                )
                proc = subprocess.Popen(
                    [sys.executable, "-c", child_script, serialized_ids, str(processed_dir), stem],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )

                ready_line = proc.stdout.readline().strip()
                self.assertEqual(ready_line, "READY_FOR_TERMINATION")

                proc.terminate()
                exit_code = proc.wait(timeout=10)
                self.assertIsNotNone(exit_code)

                # Confirm incomplete state before recovery.
                async with session_factory() as pre_session:
                    row = (
                        await pre_session.execute(
                            select(InferenceJob).where(InferenceJob.id == ids["job_1_id"])
                        )
                    ).scalar_one()
                    self.assertEqual(row.status, InferenceJobStatus.PROCESSING)

                # Expire the terminated child's lease using PostgreSQL server time.
                async with session_factory() as exp_session:
                    await exp_session.execute(
                        update(InferenceJob)
                        .where(InferenceJob.id == ids["job_1_id"])
                        .values(
                            lease_expires_at=func.now() - timedelta(seconds=60),
                            heartbeat_at=func.now() - timedelta(seconds=120),
                        )
                    )
                    await exp_session.commit()

                async with session_factory() as rec_session:
                    rec_summary = await job_service.recover_stale_jobs(rec_session, limit=50)
                self.assertEqual(rec_summary["requeued"], 1)

                fs_summary = await worker_module.reconcile_filesystem_artifacts(
                    session_factory, processed_dir
                )
                self.assertEqual(
                    fs_summary,
                    {"backups_restored": 1, "backups_pruned": 0, "staging_removed": 1},
                )
                self.assertEqual(
                    (processed_dir / stem / "results.json").read_text(encoding="utf-8"),
                    '{"sentinel": "pre_crash_backup"}',
                )
                self.assertFalse((processed_dir / stem / ".job_manifest.json").exists())

                async with session_factory() as post_session:
                    row = (
                        await post_session.execute(
                            select(InferenceJob).where(InferenceJob.id == ids["job_1_id"])
                        )
                    ).scalar_one()
                    self.assertEqual(row.status, InferenceJobStatus.QUEUED)
                    self.assertEqual(row.error_code, "LEASE_EXPIRED")
        finally:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            try:
                if cleanup_allowed and session_factory is not None:
                    await self._cleanup_single_job_records(session_factory, ids)
            finally:
                if engine is not None:
                    await engine.dispose()


class TestPhase255CReconciliationHardening(unittest.IsolatedAsyncioTestCase):
    def test_resolve_contained_final_dir_rejects_unsafe_stems(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "processed"
            root.mkdir()
            unsafe_stems = [
                "",
                "   ",
                ".",
                "..",
                "../escape",
                "..\\escape",
                "nested/dir",
                "nested\\dir",
                "/abs/path",
                "\\abs\\path",
                "C:\\Windows\\System32",
                "C:relative",
                "\\\\server\\share\\dir",
                "bad\x00stem",
                " leading_space",
                "trailing_space ",
                None,
                123,
            ]
            for stem in unsafe_stems:
                self.assertIsNone(
                    worker_module._resolve_contained_final_dir(root, stem),
                    f"Expected unsafe stem {stem!r} to be rejected",
                )

            valid = worker_module._resolve_contained_final_dir(root, "site_image_001")
            self.assertEqual(valid, root.resolve() / "site_image_001")

    async def test_reconciliation_rejects_unsafe_metadata_stem_and_preserves_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            processed_dir = Path(tmp) / "processed"
            backup_root = processed_dir / ".backup"
            backup_root.mkdir(parents=True)
            job_id = uuid4()
            bname = f"escape__{job_id}__attempt1__deadbeef"
            bdir = backup_root / bname
            bdir.mkdir()
            (bdir / "results.json").write_text("{}", encoding="utf-8")
            meta_path = backup_root / f"{bname}.meta.json"
            meta_path.write_text(
                json.dumps({"stem": "../outside", "job_id": str(job_id), "attempt": 1}),
                encoding="utf-8",
            )

            summary = await worker_module.reconcile_filesystem_artifacts(
                _DummySessionFactory(), processed_dir
            )
            self.assertEqual(summary["backups_restored"], 0)
            self.assertEqual(summary["backups_pruned"], 0)
            self.assertTrue(bdir.is_dir())
            self.assertTrue(meta_path.is_file())

    async def test_reconciliation_skips_symlinked_staging_entry_without_deleting_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            processed_dir = Path(tmp) / "processed"
            staging_root = processed_dir / ".staging"
            staging_root.mkdir(parents=True)
            job_id = uuid4()
            entry = staging_root / f"img__{job_id}__attempt1"
            entry.mkdir()
            sentinel = entry / "keep.txt"
            sentinel.write_text("must survive", encoding="utf-8")

            orig_is_symlink = Path.is_symlink

            def fake_is_symlink(self_path):
                if self_path.resolve() == entry.resolve():
                    return True
                return orig_is_symlink(self_path)

            with patch.object(Path, "is_symlink", fake_is_symlink):
                summary = await worker_module.reconcile_filesystem_artifacts(
                    _DummySessionFactory(), processed_dir
                )

            self.assertEqual(summary["staging_removed"], 0)
            self.assertTrue(sentinel.is_file())

    async def test_orphan_backup_preserved_when_final_dir_missing_or_unmanifested(self):
        with tempfile.TemporaryDirectory() as tmp:
            processed_dir = Path(tmp) / "processed"
            backup_root = processed_dir / ".backup"
            backup_root.mkdir(parents=True)
            job_id = uuid4()
            bdir = backup_root / f"orphan__{job_id}__attempt1__deadbeef"
            bdir.mkdir()
            (bdir / "results.json").write_text('{"keep": true}', encoding="utf-8")

            job = InferenceJob(
                id=job_id,
                project_id=uuid4(),
                image_id=uuid4(),
                status=InferenceJobStatus.SUCCEEDED,
                prompt_profile="general",
                processing_version="pipeline_v1",
                attempts=1,
                max_attempts=3,
            )

            with (
                patch.object(worker_module, "get_database_now", AsyncMock(return_value=datetime.now(timezone.utc))),
                patch.object(worker_module, "get_inference_job", AsyncMock(return_value=job)),
            ):
                # Final dir missing -> orphan backup MUST be preserved.
                s1 = await worker_module.reconcile_filesystem_artifacts(_DummySessionFactory(), processed_dir)
                self.assertEqual(s1["backups_pruned"], 0)
                self.assertTrue(bdir.is_dir())

                # Final dir exists with valid manifest + SUCCEEDED -> orphan backup pruned.
                fdir = processed_dir / "orphan"
                fdir.mkdir()
                (fdir / ".job_manifest.json").write_text(
                    json.dumps({"job_id": str(job_id), "attempt": 1}),
                    encoding="utf-8",
                )
                s2 = await worker_module.reconcile_filesystem_artifacts(_DummySessionFactory(), processed_dir)
                self.assertEqual(s2["backups_pruned"], 1)
                self.assertFalse(bdir.exists())

    def test_reconciliation_lock_releases_after_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            processed_dir = Path(tmp) / "processed"
            with self.assertRaises(RuntimeError):
                with worker_module._reconciliation_lock(processed_dir) as acquired:
                    self.assertTrue(acquired)
                    raise RuntimeError("boom")
            with worker_module._reconciliation_lock(processed_dir) as acquired_again:
                self.assertTrue(acquired_again)
            # Lock file itself is intentionally never deleted on release.
            self.assertTrue((processed_dir / ".reconcile.lock").is_file())

    async def test_cross_process_reconciliation_lock_contention_and_termination_recovery(self):
        import subprocess
        import sys
        import textwrap

        with tempfile.TemporaryDirectory() as tmp:
            processed_dir = Path(tmp) / "processed"
            processed_dir.mkdir()
            child_code = textwrap.dedent(
                """
                import sys, time
                from pathlib import Path
                from backend.worker.inference_worker import _reconciliation_lock

                processed_dir = Path(sys.argv[1])
                with _reconciliation_lock(processed_dir) as acquired:
                    if not acquired:
                        print("LOCK_FAILED", flush=True)
                        sys.exit(2)
                    print("LOCK_HELD", flush=True)
                    time.sleep(60)
                """
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", child_code, str(processed_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), "LOCK_HELD")
                contended = await worker_module.reconcile_filesystem_artifacts(
                    _DummySessionFactory(), processed_dir
                )
                self.assertEqual(contended["skipped_locked"], 1)
            finally:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                else:
                    proc.terminate()
                proc.wait(timeout=10)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

            after_exit = await worker_module.reconcile_filesystem_artifacts(
                _DummySessionFactory(), processed_dir
            )
            self.assertEqual(after_exit.get("skipped_locked", 0), 0)

    async def test_finalize_job_succeeded_ambiguous_commit_outcomes(self):
        job_id = uuid4()

        def _make_job():
            return InferenceJob(
                id=job_id,
                project_id=uuid4(),
                image_id=uuid4(),
                status=InferenceJobStatus.PROCESSING,
                prompt_profile="general",
                processing_version="pipeline_v1",
                attempts=1,
                max_attempts=3,
                worker_id="worker-1",
                lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )

        for verify_result, expect_return, expect_rollback, expect_raise in [
            (True, True, False, False),
            (False, None, True, True),
            (None, None, False, True),
        ]:
            session = AsyncMock()
            exec_res = MagicMock()
            exec_res.scalar_one_or_none.return_value = _make_job()
            session.execute = AsyncMock(return_value=exec_res)
            session.commit = AsyncMock(side_effect=RuntimeError("lost commit ack"))
            session.rollback = AsyncMock()

            rollback_called = False

            def _publish():
                def _rb():
                    nonlocal rollback_called
                    rollback_called = True
                return _rb

            async def _verify():
                return verify_result

            with patch.object(job_service, "get_database_now", AsyncMock(return_value=datetime.now(timezone.utc))):
                if expect_raise:
                    with self.assertRaises(RuntimeError):
                        await job_service.finalize_job_succeeded(
                            session,
                            job_id=job_id,
                            worker_id="worker-1",
                            claimed_attempts=1,
                            publish_artifacts_fn=_publish,
                            verify_committed_fn=_verify,
                        )
                else:
                    result = await job_service.finalize_job_succeeded(
                        session,
                        job_id=job_id,
                        worker_id="worker-1",
                        claimed_attempts=1,
                        publish_artifacts_fn=_publish,
                        verify_committed_fn=_verify,
                    )
                    self.assertEqual(result, expect_return)

            self.assertEqual(rollback_called, expect_rollback)


class _DummySessionFactory:
    def __call__(self):
        return self

    async def __aenter__(self):
        return AsyncMock()

    async def __aexit__(self, exc_type, exc, tb):
        return False


if __name__ == "__main__":
    unittest.main()
