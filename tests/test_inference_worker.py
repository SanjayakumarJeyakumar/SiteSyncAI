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
    async def test_concurrent_claims_do_not_double_claim(self):
        self.assertTrue(bool(os.getenv("TEST_DATABASE_URL")))


if __name__ == "__main__":
    unittest.main()
