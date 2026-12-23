import os
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import CheckConstraint, UniqueConstraint

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "sitesync_test")
os.environ.setdefault("DB_USER", "sitesync_test")
os.environ.setdefault("DB_PASSWORD", "sitesync_test")

from backend.models import InferenceJob, InferenceJobStatus
from backend.models.inference_job import (
    ALLOWED_JOB_TRANSITIONS,
    validate_job_transition,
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


class TestInferenceJobModelAndSchema(unittest.TestCase):
    def test_valid_statuses(self):
        self.assertEqual(
            {s.value for s in InferenceJobStatus},
            {"queued", "processing", "succeeded", "failed"},
        )

    def test_table_constraints_and_indexes(self):
        table = InferenceJob.__table__
        self.assertEqual(table.name, "inference_jobs")

        # Non-nullable foreign keys with CASCADE, image_id NOT unique (multi-job history)
        project_fk = list(table.c.project_id.foreign_keys)[0]
        image_fk = list(table.c.image_id.foreign_keys)[0]
        self.assertEqual(project_fk.target_fullname, "projects.id")
        self.assertEqual(project_fk.ondelete, "CASCADE")
        self.assertFalse(table.c.project_id.nullable)

        self.assertEqual(image_fk.target_fullname, "project_files.id")
        self.assertEqual(image_fk.ondelete, "CASCADE")
        self.assertFalse(table.c.image_id.nullable)
        self.assertFalse(bool(table.c.image_id.unique))

        # Idempotency key is optional and project-scoped unique (not globally unique)
        self.assertTrue(table.c.idempotency_key.nullable)
        self.assertFalse(bool(table.c.idempotency_key.unique))
        unique_constraints = {
            c.name: tuple(col.name for col in c.columns)
            for c in table.constraints
            if isinstance(c, UniqueConstraint)
        }
        self.assertEqual(
            unique_constraints.get("uq_inference_jobs_project_id_idempotency_key"),
            ("project_id", "idempotency_key"),
        )

        # Check constraints for attempts / max_attempts
        check_names = {
            c.name for c in table.constraints if isinstance(c, CheckConstraint)
        }
        self.assertIn("ck_inference_jobs_attempts_non_negative", check_names)
        self.assertIn("ck_inference_jobs_max_attempts_positive", check_names)
        self.assertIn("ck_inference_jobs_attempts_within_max", check_names)

        # Partial queue and stale-lease indexes
        index_names = {idx.name for idx in table.indexes}
        self.assertIn("ix_inference_jobs_claim_queue", index_names)
        self.assertIn("ix_inference_jobs_stale_lease", index_names)

    def test_model_creation_defaults(self):
        job = _make_job()
        self.assertEqual(job.status, InferenceJobStatus.QUEUED)
        self.assertEqual(job.attempts, 0)
        self.assertEqual(job.max_attempts, 3)
        self.assertIsNone(job.worker_id)
        self.assertIsNone(job.lease_expires_at)
        self.assertIsNone(job.heartbeat_at)
        self.assertIsNone(job.error_code)
        self.assertIsNone(job.started_at)
        self.assertIsNone(job.completed_at)


class TestInferenceJobStateMachine(unittest.TestCase):
    def test_valid_transitions_and_timestamps_and_lease(self):
        t0 = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=30)
        t2 = t1 + timedelta(seconds=10)
        t3 = t2 + timedelta(seconds=45)
        lease = t0 + timedelta(minutes=5)

        job = _make_job(max_attempts=2)

        # queued -> processing (attempt 1)
        job.transition_to(
            InferenceJobStatus.PROCESSING,
            worker_id="gpu-worker-1",
            lease_expires_at=lease,
            at=t0,
        )
        self.assertEqual(job.status, InferenceJobStatus.PROCESSING)
        self.assertEqual(job.attempts, 1)
        self.assertEqual(job.worker_id, "gpu-worker-1")
        self.assertEqual(job.lease_expires_at, lease)
        self.assertEqual(job.heartbeat_at, t0)
        self.assertEqual(job.started_at, t0)
        self.assertIsNone(job.completed_at)

        # processing -> queued (recoverable retry; attempts=1 < max_attempts=2)
        job.transition_to(
            InferenceJobStatus.QUEUED,
            error_code="TRANSIENT_CUDA_ERROR",
            at=t1,
        )
        self.assertEqual(job.status, InferenceJobStatus.QUEUED)
        self.assertIsNone(job.worker_id)
        self.assertIsNone(job.lease_expires_at)
        self.assertIsNone(job.heartbeat_at)
        self.assertEqual(job.error_code, "TRANSIENT_CUDA_ERROR")

        # queued -> processing (attempt 2; preserves original started_at)
        job.transition_to(
            InferenceJobStatus.PROCESSING,
            worker_id="gpu-worker-2",
            lease_expires_at=lease + timedelta(minutes=5),
            at=t2,
        )
        self.assertEqual(job.attempts, 2)
        self.assertEqual(job.started_at, t0)
        self.assertIsNone(job.error_code)

        # retry forbidden when attempts == max_attempts
        with self.assertRaises(ValueError):
            job.transition_to(InferenceJobStatus.QUEUED, at=t3)

        # processing -> succeeded
        job.transition_to(InferenceJobStatus.SUCCEEDED, at=t3)
        self.assertEqual(job.status, InferenceJobStatus.SUCCEEDED)
        self.assertIsNone(job.lease_expires_at)
        self.assertEqual(job.completed_at, t3)
        self.assertIsNone(job.error_code)

    def test_processing_to_failed_records_error_and_clears_lease(self):
        t0 = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=20)
        job = _make_job(max_attempts=1)

        job.transition_to(
            InferenceJobStatus.PROCESSING,
            worker_id="gpu-worker-1",
            lease_expires_at=t0 + timedelta(minutes=5),
            at=t0,
        )
        job.transition_to(
            InferenceJobStatus.FAILED,
            error_code="OOM_ERROR",
            at=t1,
        )
        self.assertEqual(job.status, InferenceJobStatus.FAILED)
        self.assertIsNone(job.lease_expires_at)
        self.assertEqual(job.completed_at, t1)
        self.assertEqual(job.error_code, "OOM_ERROR")

    def test_invalid_transitions_and_unknown_statuses_rejected(self):
        forbidden = [
            (InferenceJobStatus.QUEUED, InferenceJobStatus.SUCCEEDED),
            (InferenceJobStatus.QUEUED, InferenceJobStatus.FAILED),
            (InferenceJobStatus.QUEUED, InferenceJobStatus.QUEUED),
            (InferenceJobStatus.SUCCEEDED, InferenceJobStatus.PROCESSING),
            (InferenceJobStatus.SUCCEEDED, InferenceJobStatus.QUEUED),
            (InferenceJobStatus.SUCCEEDED, InferenceJobStatus.FAILED),
            (InferenceJobStatus.FAILED, InferenceJobStatus.PROCESSING),
            (InferenceJobStatus.FAILED, InferenceJobStatus.QUEUED),
            (InferenceJobStatus.FAILED, InferenceJobStatus.SUCCEEDED),
        ]
        for current, target in forbidden:
            with self.subTest(current=current, target=target):
                with self.assertRaises(ValueError):
                    validate_job_transition(current, target)

        with self.assertRaises(ValueError):
            validate_job_transition("unknown", InferenceJobStatus.PROCESSING)
        with self.assertRaises(ValueError):
            validate_job_transition(InferenceJobStatus.QUEUED, "cancelled")

        self.assertEqual(ALLOWED_JOB_TRANSITIONS[InferenceJobStatus.SUCCEEDED], frozenset())
        self.assertEqual(ALLOWED_JOB_TRANSITIONS[InferenceJobStatus.FAILED], frozenset())

    def test_processing_transition_defaults_to_utc_aware_timestamp(self):
        job = _make_job()
        lease = datetime.now(timezone.utc) + timedelta(minutes=5)
        job.transition_to(
            InferenceJobStatus.PROCESSING,
            worker_id="  worker-1  ",
            lease_expires_at=lease,
        )
        self.assertEqual(job.worker_id, "worker-1")
        self.assertIsNotNone(job.started_at)
        self.assertIsNotNone(job.heartbeat_at)
        self.assertIsNotNone(job.started_at.tzinfo)
        self.assertIsNotNone(job.started_at.utcoffset())
        self.assertIsNotNone(job.heartbeat_at.tzinfo)
        self.assertIsNotNone(job.heartbeat_at.utcoffset())

    def test_processing_transition_rejects_invalid_inputs_without_mutation(self):
        aware_lease = datetime.now(timezone.utc) + timedelta(minutes=5)
        naive_lease = datetime(2026, 12, 23, 12, 0, 0)

        cases = [
            ("attempts exhausted", {"attempts": 3, "max_attempts": 3}, {"worker_id": "w1", "lease_expires_at": aware_lease}),
            ("missing worker_id", {}, {"worker_id": None, "lease_expires_at": aware_lease}),
            ("blank worker_id", {}, {"worker_id": "   ", "lease_expires_at": aware_lease}),
            ("missing lease", {}, {"worker_id": "w1", "lease_expires_at": None}),
            ("naive lease", {}, {"worker_id": "w1", "lease_expires_at": naive_lease}),
        ]
        for label, job_overrides, call_kwargs in cases:
            with self.subTest(case=label):
                job = _make_job(**job_overrides)
                orig_status = job.status
                orig_attempts = job.attempts
                orig_worker = job.worker_id
                orig_lease = job.lease_expires_at
                orig_started = job.started_at
                orig_hb = job.heartbeat_at

                with self.assertRaises(ValueError):
                    job.transition_to(InferenceJobStatus.PROCESSING, **call_kwargs)

                # Confirm zero partial mutation
                self.assertEqual(job.status, orig_status)
                self.assertEqual(job.attempts, orig_attempts)
                self.assertEqual(job.worker_id, orig_worker)
                self.assertEqual(job.lease_expires_at, orig_lease)
                self.assertEqual(job.started_at, orig_started)
                self.assertEqual(job.heartbeat_at, orig_hb)


if __name__ == "__main__":
    unittest.main()
