"""Standalone GPU inference worker backed by PostgreSQL inference_jobs.

Run continuously:
    python -m backend.worker.inference_worker

Single-cycle smoke run:
    python -m backend.worker.inference_worker --once
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sys
import threading
import time
from typing import Any
from uuid import UUID, uuid4

from PIL import UnidentifiedImageError
from sqlalchemy import text
import torch

from backend.database.connection import AsyncSessionLocal, close_database
from backend.models.inference_job import InferenceJob, InferenceJobStatus
from backend.services.construction_vision_pipeline import ConstructionVisionPipeline
from backend.services.inference_job_service import (
    claim_next_job,
    finalize_job_succeeded,
    get_database_now,
    get_inference_job,
    load_job_image,
    mark_job_failed_or_retry,
    recover_stale_jobs,
    renew_job_lease,
)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
UPLOAD_DIR = PROJECT_ROOT / "storage" / "uploads"
PROCESSED_DIR = PROJECT_ROOT / "storage" / "processed"

_STAGING_DIR_RE = re.compile(r"^(.+)__([0-9a-fA-F-]{36})__attempt(\d+)$")
_BACKUP_DIR_RE = re.compile(r"^(.+)__([0-9a-fA-F-]{36})__attempt(\d+)__([0-9a-fA-F]+)$")


def _read_positive_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as error:
        raise RuntimeError(f"Configuration {name} must be an integer, got {raw!r}.") from error
    if value < minimum:
        raise RuntimeError(f"Configuration {name} must be >= {minimum}, got {value}.")
    return value


def build_default_worker_id() -> str:
    configured = os.getenv("WORKER_ID", "").strip()
    if configured:
        return configured[:128]
    hostname = socket.gethostname() or "worker"
    return f"{hostname}-{os.getpid()}-{uuid4().hex[:8]}"[:128]


@dataclass(frozen=True)
class WorkerConfig:
    worker_id: str
    poll_interval_seconds: int = 2
    lease_seconds: int = 300
    heartbeat_interval_seconds: float = 30.0
    recovery_interval_seconds: int = 60
    heartbeat_retry_attempts: int = 3
    heartbeat_retry_delay_seconds: float = 2.0
    safety_margin_seconds: float = 15.0

    def __post_init__(self) -> None:
        if not isinstance(self.worker_id, str) or not self.worker_id.strip():
            raise ValueError("worker_id must be a non-empty string.")
        if isinstance(self.poll_interval_seconds, bool) or self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive.")
        if isinstance(self.lease_seconds, bool) or self.lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive.")
        if (
            isinstance(self.heartbeat_interval_seconds, bool)
            or not math.isfinite(self.heartbeat_interval_seconds)
            or self.heartbeat_interval_seconds <= 0
            or self.heartbeat_interval_seconds >= self.lease_seconds
        ):
            raise ValueError(
                "heartbeat_interval_seconds must be positive and less than lease_seconds."
            )
        if isinstance(self.recovery_interval_seconds, bool) or self.recovery_interval_seconds <= 0:
            raise ValueError("recovery_interval_seconds must be positive.")
        if (
            isinstance(self.safety_margin_seconds, bool)
            or not math.isfinite(self.safety_margin_seconds)
            or self.safety_margin_seconds < 0
            or self.safety_margin_seconds >= self.lease_seconds
        ):
            raise ValueError(
                "safety_margin_seconds must be non-negative and less than lease_seconds."
            )
        if isinstance(self.heartbeat_retry_attempts, bool) or self.heartbeat_retry_attempts < 1:
            raise ValueError("heartbeat_retry_attempts must be >= 1.")
        if (
            isinstance(self.heartbeat_retry_delay_seconds, bool)
            or not math.isfinite(self.heartbeat_retry_delay_seconds)
            or self.heartbeat_retry_delay_seconds < 0
        ):
            raise ValueError("heartbeat_retry_delay_seconds must be non-negative.")

    @classmethod
    def from_env(cls, *, worker_id: str | None = None) -> "WorkerConfig":
        lease_seconds = _read_positive_int_env("WORKER_LEASE_SECONDS", 300, minimum=5)
        heartbeat_default = min(30, max(1, lease_seconds // 3))
        heartbeat_interval = _read_positive_int_env(
            "WORKER_HEARTBEAT_INTERVAL_SECONDS",
            heartbeat_default,
            minimum=1,
        )
        safety_margin = _read_positive_int_env(
            "WORKER_SAFETY_MARGIN_SECONDS",
            min(15, max(1, lease_seconds // 4)),
            minimum=0,
        )
        return cls(
            worker_id=worker_id or build_default_worker_id(),
            poll_interval_seconds=_read_positive_int_env("WORKER_POLL_INTERVAL_SECONDS", 2, minimum=1),
            lease_seconds=lease_seconds,
            heartbeat_interval_seconds=heartbeat_interval,
            recovery_interval_seconds=_read_positive_int_env("WORKER_RECOVERY_INTERVAL_SECONDS", 60, minimum=1),
            heartbeat_retry_attempts=_read_positive_int_env("WORKER_HEARTBEAT_RETRY_ATTEMPTS", 3, minimum=1),
            safety_margin_seconds=safety_margin,
        )


class PermanentJobError(Exception):
    """Error caused by invalid or missing job inputs that must not be retried."""

    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code


class RetryableJobError(Exception):
    """Transient execution or storage failure eligible for bounded retry."""

    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code


@dataclass
class HeartbeatState:
    """Monotonic-time lease tracker for the currently executing attempt."""

    ownership_lost: bool = False
    unconfirmed_deadline_passed: bool = False
    last_confirmed_lease_expires_at: datetime | None = None
    last_confirmed_monotonic: float = field(default_factory=time.monotonic)
    lease_window_seconds: float = 300.0
    safety_margin_seconds: float = 15.0

    @property
    def can_finalize(self) -> bool:
        return (
            not self.ownership_lost
            and not self.unconfirmed_deadline_passed
            and self.last_confirmed_lease_expires_at is not None
        )


def resolve_safe_image_path(storage_path: str, uploads_dir: Path | None = None) -> Path:
    """Ensure ProjectFile.storage_path resolves strictly inside storage/uploads."""
    if not storage_path or not storage_path.strip():
        raise PermanentJobError("INVALID_STORAGE_PATH", "Empty image storage path.")

    uploads_root = (uploads_dir or UPLOAD_DIR).resolve()
    candidate = Path(storage_path).resolve()
    try:
        candidate.relative_to(uploads_root)
    except ValueError as error:
        raise PermanentJobError(
            "INVALID_STORAGE_PATH",
            "Image path escapes uploads root.",
        ) from error

    if not candidate.is_file():
        raise PermanentJobError(
            "MISSING_IMAGE_FILE",
            "Original uploaded image file is missing on disk.",
        )

    return candidate


def _require_non_empty_staged_file(staging_root: Path, candidate: Path, code: str, label: str) -> Path:
    resolved = candidate.resolve()
    try:
        resolved.relative_to(staging_root)
    except ValueError as error:
        raise RetryableJobError(code, f"{label} escapes staging directory.") from error

    if not resolved.is_file() or resolved.stat().st_size <= 0:
        raise RetryableJobError(code, f"{label} is missing or empty.")

    return resolved


def verify_and_rewrite_staged_artifacts(
    staging_dir: Path,
    final_dir: Path,
    *,
    job_id: str,
    attempt: int,
    processing_version: str,
) -> dict[str, Any]:
    """Verify required non-empty artifacts in staging and canonicalize JSON paths."""
    staging_root = staging_dir.resolve()
    results_path = _require_non_empty_staged_file(
        staging_root,
        staging_root / "results.json",
        "MISSING_PIPELINE_ARTIFACTS",
        "results.json",
    )
    _require_non_empty_staged_file(
        staging_root,
        staging_root / "annotated_image.jpg",
        "MISSING_PIPELINE_ARTIFACTS",
        "annotated_image.jpg",
    )

    try:
        payload = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RetryableJobError(
            "MISSING_PIPELINE_ARTIFACTS",
            "Pipeline results.json is unreadable or invalid JSON.",
        ) from error

    if not isinstance(payload, dict):
        raise RetryableJobError(
            "MISSING_PIPELINE_ARTIFACTS",
            "Pipeline results.json did not contain a JSON object.",
        )

    if payload.get("has_segmented_overlay"):
        _require_non_empty_staged_file(
            staging_root,
            staging_root / "segmented_overlay.jpg",
            "MISSING_PIPELINE_ARTIFACTS",
            "segmented_overlay.jpg",
        )

    for obj in payload.get("objects") or []:
        if not isinstance(obj, dict):
            continue
        raw_mask = obj.get("mask_path")
        if not raw_mask:
            continue

        raw_path = Path(raw_mask)
        mask_candidate = raw_path if raw_path.is_absolute() else (staging_root / raw_path)
        valid_mask = _require_non_empty_staged_file(
            staging_root,
            mask_candidate,
            "INVALID_STAGED_MASK",
            f"mask for {obj.get('object_id', 'object')}",
        )
        obj["mask_path"] = str(final_dir / valid_mask.name)

    payload["annotated_image"] = str(final_dir / "annotated_image.jpg")
    results_path.write_text(json.dumps(payload, indent=4), encoding="utf-8")

    manifest_path = staging_root / ".job_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "attempt": attempt,
                "processing_version": processing_version,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    return payload


def publish_staged_artifacts(
    staging_dir: Path,
    final_dir: Path,
    backup_root: Path,
    *,
    job_id: str,
    attempt: int,
    processing_version: str = "pipeline_v1",
) -> tuple[Callable[[], None], Callable[[], None]]:
    """Promote staged outputs into ``final_dir`` with recoverable backup metadata.

    Note: Local filesystem operations and PostgreSQL commits are not two-phase
    atomic. If commit fails, calling the returned ``restore`` callback restores
    any previous published directory; if the process is force-killed after move
    and before commit, startup reconciliation uses the backup metadata to recover.
    """
    final_dir.parent.mkdir(parents=True, exist_ok=True)
    backup_root.mkdir(parents=True, exist_ok=True)

    backup_name = f"{final_dir.name}__{job_id}__attempt{attempt}__{uuid4().hex[:8]}"
    backup_dir = backup_root / backup_name
    backup_meta = backup_root / f"{backup_name}.meta.json"

    moved_old_to_backup = False
    moved_staging_to_final = False

    try:
        if final_dir.exists():
            backup_meta.write_text(
                json.dumps(
                    {
                        "stem": final_dir.name,
                        "job_id": str(job_id),
                        "attempt": attempt,
                        "processing_version": processing_version,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            shutil.move(str(final_dir), str(backup_dir))
            moved_old_to_backup = True

        shutil.move(str(staging_dir), str(final_dir))
        moved_staging_to_final = True
    except Exception:
        if not moved_staging_to_final and moved_old_to_backup and backup_dir.exists() and not final_dir.exists():
            try:
                shutil.move(str(backup_dir), str(final_dir))
            except OSError:
                logger.exception("Failed to restore backup directory during failed promotion: %s", backup_dir)
        backup_meta.unlink(missing_ok=True)
        raise

    def restore_on_db_failure() -> None:
        failed_staging = backup_root / f"failed_{final_dir.name}_{uuid4().hex[:8]}"
        try:
            if moved_staging_to_final and final_dir.exists():
                shutil.move(str(final_dir), str(failed_staging))
            if moved_old_to_backup and backup_dir.exists() and not final_dir.exists():
                shutil.move(str(backup_dir), str(final_dir))
            backup_meta.unlink(missing_ok=True)
        finally:
            if failed_staging.exists():
                shutil.rmtree(failed_staging, ignore_errors=True)

    def cleanup_backup() -> None:
        if moved_old_to_backup and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        backup_meta.unlink(missing_ok=True)

    return restore_on_db_failure, cleanup_backup


def _is_active_lease(job: InferenceJob | None, expected_attempt: int, db_now: datetime) -> bool:
    if job is None:
        return False
    if job.status != InferenceJobStatus.PROCESSING:
        return False
    if job.attempts != expected_attempt:
        return False
    if job.lease_expires_at is None:
        return False
    lease = (
        job.lease_expires_at.replace(tzinfo=timezone.utc)
        if job.lease_expires_at.tzinfo is None
        else job.lease_expires_at
    )
    return lease > db_now


def _resolve_contained_final_dir(processed_root: Path, stem: str) -> Path | None:
    """Validate a metadata ``stem`` as a single child directory name under ``processed_root``.

    Rejects empty strings, ``.``/``..``, POSIX/Windows path separators, drive-letter
    prefixes, and any resolved path whose parent is not strictly ``processed_root``.
    """
    if not isinstance(stem, str):
        return None
    if not stem or stem != stem.strip():
        return None
    if stem in {".", ".."}:
        return None
    if "/" in stem or "\\" in stem or "\x00" in stem:
        return None
    # Reject Windows drive-letter prefixes (e.g. "C:foo" or "C:") even on POSIX.
    if len(stem) >= 2 and stem[1] == ":" and stem[0].isalpha():
        return None

    root_resolved = processed_root.resolve()
    candidate = root_resolved / stem
    if candidate.is_symlink():
        return None
    resolved = candidate.resolve()
    if resolved == root_resolved or resolved.parent != root_resolved:
        return None
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        return None
    return resolved


def _is_safe_real_dir(path: Path, root: Path) -> bool:
    """Return True if ``path`` is a real (non-symlink) directory contained in ``root``.

    Note: Userspace checks reduce risk against unexpected symlinks and traversal
    but cannot completely eliminate OS-level TOCTOU races.
    """
    try:
        if path.is_symlink() or not path.is_dir():
            return False
        root_resolved = root.resolve()
        path_resolved = path.resolve()
        if path_resolved == root_resolved:
            return False
        path_resolved.relative_to(root_resolved)
        return True
    except OSError:
        return False
    except ValueError:
        return False


def _has_valid_committed_manifest(final_dir: Path, job_id: UUID, attempt: int) -> bool:
    """Check whether ``final_dir/.job_manifest.json`` is a real file matching ``(job_id, attempt)``."""
    manifest_path = final_dir / ".job_manifest.json"
    try:
        if manifest_path.is_symlink() or not manifest_path.is_file():
            return False
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        return (
            isinstance(manifest, dict)
            and manifest.get("job_id") == str(job_id)
            and int(manifest.get("attempt", -1)) == attempt
        )
    except Exception:
        return False


@contextlib.contextmanager
def _reconciliation_lock(processed_dir: Path):
    """Non-blocking cross-process OS-level lock for startup artifact reconciliation.

    Uses ``msvcrt.locking`` on Windows and ``fcntl.flock`` on POSIX. The lock file
    is intentionally never unlinked on release so concurrent waiters always lock
    the same inode/file; the OS automatically releases the lock on process exit.
    """
    processed_dir.mkdir(parents=True, exist_ok=True)
    lock_path = processed_dir / ".reconcile.lock"
    fh = None
    acquired = False
    try:
        fh = open(lock_path, "a+b")
        # Ensure at least 1 byte exists for msvcrt.locking on Windows.
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\x00")
            fh.flush()
        fh.seek(0)

        if sys.platform == "win32":
            import msvcrt

            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False

        yield acquired
    finally:
        if fh is not None:
            if acquired:
                try:
                    fh.seek(0)
                    if sys.platform == "win32":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    logger.warning("Failed to release reconciliation lock: %s", lock_path)
            try:
                fh.close()
            except OSError:
                pass


async def reconcile_filesystem_artifacts(
    session_factory,
    processed_dir: Path,
) -> dict[str, int]:
    """Reconcile orphaned `.backup` and `.staging` directories on worker startup.

    Idempotent: acquires a non-blocking cross-process OS lock, preserves active
    jobs and committed outputs, rejects unsafe paths/symlinks, restores backups
    for uncommitted promotions, and preserves orphan backups when final artifact
    integrity cannot be confirmed against PostgreSQL.
    """
    summary = {
        "backups_restored": 0,
        "backups_pruned": 0,
        "staging_removed": 0,
    }
    processed_root = processed_dir.resolve()
    backup_root = processed_root / ".backup"
    staging_root = processed_root / ".staging"

    with _reconciliation_lock(processed_root) as acquired:
        if not acquired:
            logger.info("Reconciliation lock held by another process; skipping reconciliation.")
            return {**summary, "skipped_locked": 1}

        # 1. Reconcile tracked backups (.meta.json or matching backup directory name).
        if not backup_root.is_symlink() and backup_root.is_dir():
            meta_files = sorted(backup_root.glob("*.meta.json"))
            seen_backup_dirs: set[str] = set()

            for meta_path in meta_files:
                if meta_path.is_symlink():
                    logger.warning("Skipping symlinked backup metadata: %s", meta_path)
                    continue
                backup_dir_name = meta_path.name[: -len(".meta.json")]
                seen_backup_dirs.add(backup_dir_name)
                backup_dir = backup_root / backup_dir_name

                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    stem = meta["stem"]
                    job_id = UUID(str(meta["job_id"]))
                    attempt = int(meta["attempt"])
                except Exception:
                    logger.warning("Skipping unrecognized backup metadata: %s", meta_path)
                    continue

                final_dir = _resolve_contained_final_dir(processed_root, stem)
                if final_dir is None:
                    logger.warning(
                        "Rejecting unsafe metadata stem %r in %s; preserving entry",
                        stem,
                        meta_path,
                    )
                    continue

                if backup_dir.is_symlink():
                    logger.warning(
                        "Skipping symlinked backup directory %s; preserving entry",
                        backup_dir,
                    )
                    continue

                async with session_factory() as session:
                    db_now = await get_database_now(session)
                    job = await get_inference_job(session, job_id)

                if _is_active_lease(job, attempt, db_now):
                    continue

                if job is not None and job.status == InferenceJobStatus.SUCCEEDED:
                    # Commit succeeded before cleanup_backup() ran.
                    if _is_safe_real_dir(backup_dir, backup_root):
                        shutil.rmtree(backup_dir, ignore_errors=True)
                    meta_path.unlink(missing_ok=True)
                    summary["backups_pruned"] += 1
                    continue

                # Job did not commit SUCCEEDED for this promotion; restore backup if safe.
                if not _is_safe_real_dir(backup_dir, backup_root):
                    if not backup_dir.exists() and not backup_dir.is_symlink():
                        meta_path.unlink(missing_ok=True)
                        summary["backups_pruned"] += 1
                    continue

                if not final_dir.exists() and not final_dir.is_symlink():
                    shutil.move(str(backup_dir), str(final_dir))
                    meta_path.unlink(missing_ok=True)
                    summary["backups_restored"] += 1
                    continue

                if _is_safe_real_dir(final_dir, processed_root) and _has_valid_committed_manifest(
                    final_dir, job_id, attempt
                ):
                    shutil.rmtree(final_dir, ignore_errors=True)
                    shutil.move(str(backup_dir), str(final_dir))
                    meta_path.unlink(missing_ok=True)
                    summary["backups_restored"] += 1
                else:
                    shutil.rmtree(backup_dir, ignore_errors=True)
                    meta_path.unlink(missing_ok=True)
                    summary["backups_pruned"] += 1

            # Conservative cleanup for orphan backup dirs without a .meta.json:
            # only prune if final_dir is a safe real dir with a valid manifest AND
            # PostgreSQL confirms SUCCEEDED for the matching job/attempt.
            for entry in sorted(backup_root.iterdir()):
                if entry.name in seen_backup_dirs:
                    continue
                if entry.is_symlink():
                    logger.warning("Skipping symlinked orphan backup entry: %s", entry)
                    continue
                if not entry.is_dir():
                    continue
                match = _BACKUP_DIR_RE.match(entry.name)
                if not match:
                    continue
                raw_stem, raw_job_id, raw_attempt, _ = match.groups()
                final_dir = _resolve_contained_final_dir(processed_root, raw_stem)
                if final_dir is None:
                    logger.warning(
                        "Preserving orphan backup %s: unsafe stem %r",
                        entry,
                        raw_stem,
                    )
                    continue
                job_id = UUID(raw_job_id)
                attempt = int(raw_attempt)
                async with session_factory() as session:
                    db_now = await get_database_now(session)
                    job = await get_inference_job(session, job_id)
                if _is_active_lease(job, attempt, db_now):
                    continue
                if (
                    job is not None
                    and job.status == InferenceJobStatus.SUCCEEDED
                    and _is_safe_real_dir(final_dir, processed_root)
                    and _has_valid_committed_manifest(final_dir, job_id, attempt)
                    and _is_safe_real_dir(entry, backup_root)
                ):
                    shutil.rmtree(entry, ignore_errors=True)
                    summary["backups_pruned"] += 1
                else:
                    logger.warning(
                        "Preserving orphan backup %s: committed final directory could not be verified",
                        entry,
                    )

        # 2. Clean up abandoned staging directories (never touch active attempts or symlinks).
        if not staging_root.is_symlink() and staging_root.is_dir():
            for entry in sorted(staging_root.iterdir()):
                if entry.is_symlink():
                    logger.warning("Skipping symlinked staging entry: %s", entry)
                    continue
                if not entry.is_dir():
                    continue
                match = _STAGING_DIR_RE.match(entry.name)
                if not match:
                    continue
                _, raw_job_id, raw_attempt = match.groups()
                async with session_factory() as session:
                    db_now = await get_database_now(session)
                    job = await get_inference_job(session, UUID(raw_job_id))
                if _is_active_lease(job, int(raw_attempt), db_now):
                    continue
                if _is_safe_real_dir(entry, staging_root):
                    shutil.rmtree(entry, ignore_errors=True)
                    summary["staging_removed"] += 1

    if any(summary.values()):
        logger.info("Reconciled filesystem artifacts: %s", summary)

    return summary


def classify_pipeline_exception(error: Exception) -> tuple[str, bool]:
    """Map an exception raised during inference to ``(error_code, retryable)``."""
    if isinstance(error, PermanentJobError):
        return error.error_code, False
    if isinstance(error, RetryableJobError):
        return error.error_code, True
    if isinstance(error, (UnidentifiedImageError, FileNotFoundError)):
        return "CORRUPT_OR_MISSING_IMAGE", False

    message = str(error).lower()
    if "out of memory" in message or isinstance(error, torch.cuda.OutOfMemoryError):
        return "CUDA_OUT_OF_MEMORY", True

    if isinstance(error, OSError):
        return "IMAGE_OR_IO_ERROR", True

    return "PIPELINE_EXECUTION_ERROR", True


def _release_cuda_cache() -> None:
    if torch.cuda.is_available():
        try:
            torch.cuda.empty_cache()
        except Exception:
            logger.exception("Failed to release CUDA memory cache.")


class GPUInferenceWorker:
    """Standalone sequential GPU worker executing durable PostgreSQL InferenceJobs."""

    def __init__(
        self,
        *,
        config: WorkerConfig | None = None,
        session_factory=AsyncSessionLocal,
        pipeline: ConstructionVisionPipeline | None = None,
        uploads_dir: Path | None = None,
        processed_dir: Path | None = None,
    ):
        self.config = config or WorkerConfig.from_env()
        self.session_factory = session_factory
        self.pipeline = pipeline or ConstructionVisionPipeline()
        self.uploads_dir = (uploads_dir or UPLOAD_DIR).resolve()
        self.processed_dir = (processed_dir or PROCESSED_DIR).resolve()
        self.shutdown_event = asyncio.Event()
        self._last_recovery_monotonic = 0.0

    def request_shutdown(self) -> None:
        if not self.shutdown_event.is_set():
            logger.info("Shutdown requested for worker_id=%s", self.config.worker_id)
            self.shutdown_event.set()

    async def startup(self) -> None:
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.processed_dir.mkdir(parents=True, exist_ok=True)

        logger.info("Starting GPU inference worker_id=%s", self.config.worker_id)

        async with self.session_factory() as session:
            await session.execute(text("SELECT 1"))

        if not self.pipeline.models_loaded:
            await asyncio.to_thread(self.pipeline.load_models)

        await self.run_recovery()
        await reconcile_filesystem_artifacts(self.session_factory, self.processed_dir)
        logger.info("GPU inference worker_id=%s ready.", self.config.worker_id)

    async def run_recovery(self) -> dict[str, int]:
        async with self.session_factory() as session:
            summary = await recover_stale_jobs(session)
        self._last_recovery_monotonic = time.monotonic()
        return summary

    def _is_within_safety_deadline(self, hb_state: HeartbeatState) -> bool:
        if hb_state.last_confirmed_lease_expires_at is None:
            return False
        cutoff_seconds = max(
            0.0,
            hb_state.lease_window_seconds - hb_state.safety_margin_seconds,
        )
        return (time.monotonic() - hb_state.last_confirmed_monotonic) < cutoff_seconds

    async def _heartbeat_loop(
        self,
        *,
        job_id,
        claimed_attempts: int,
        hb_state: HeartbeatState,
        stop_event: asyncio.Event,
    ) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self.config.heartbeat_interval_seconds,
                )
                break
            except asyncio.TimeoutError:
                pass

            renewed = False
            for retry_idx in range(self.config.heartbeat_retry_attempts):
                if stop_event.is_set():
                    break
                attempt_started_monotonic = time.monotonic()
                try:
                    async with self.session_factory() as session:
                        new_lease = await renew_job_lease(
                            session,
                            job_id=job_id,
                            worker_id=self.config.worker_id,
                            claimed_attempts=claimed_attempts,
                            lease_seconds=self.config.lease_seconds,
                        )
                    if new_lease is None:
                        hb_state.ownership_lost = True
                        logger.warning(
                            "Heartbeat rejected (ownership or lease lost) for job_id=%s attempt=%d worker=%s",
                            job_id,
                            claimed_attempts,
                            self.config.worker_id,
                        )
                        return
                    hb_state.last_confirmed_lease_expires_at = new_lease
                    hb_state.last_confirmed_monotonic = attempt_started_monotonic
                    renewed = True
                    break
                except Exception:
                    logger.exception(
                        "Transient heartbeat DB failure (%d/%d) for job_id=%s",
                        retry_idx + 1,
                        self.config.heartbeat_retry_attempts,
                        job_id,
                    )
                    if retry_idx + 1 < self.config.heartbeat_retry_attempts and not stop_event.is_set():
                        try:
                            await asyncio.wait_for(
                                stop_event.wait(),
                                timeout=self.config.heartbeat_retry_delay_seconds,
                            )
                            break
                        except asyncio.TimeoutError:
                            pass

            if not renewed and not self._is_within_safety_deadline(hb_state):
                hb_state.unconfirmed_deadline_passed = True
                logger.error(
                    "Heartbeat could not confirm ownership before monotonic safety deadline "
                    "for job_id=%s; aborting finalization",
                    job_id,
                )
                return

    async def process_job(self, job: InferenceJob) -> str:
        """Execute one claimed job end-to-end without holding a DB transaction."""
        claimed_attempts = job.attempts
        job_start = time.perf_counter()

        try:
            async with self.session_factory() as session:
                project_file = await load_job_image(session, job.image_id)

            if project_file is None:
                raise PermanentJobError("MISSING_IMAGE_RECORD", "Referenced ProjectFile does not exist.")

            if project_file.project_id != job.project_id:
                raise PermanentJobError(
                    "PROJECT_IMAGE_MISMATCH",
                    "ProjectFile does not belong to the job's project.",
                )

            image_path = resolve_safe_image_path(
                project_file.storage_path,
                uploads_dir=self.uploads_dir,
            )
        except PermanentJobError as error:
            async with self.session_factory() as session:
                await mark_job_failed_or_retry(
                    session,
                    job_id=job.id,
                    worker_id=self.config.worker_id,
                    claimed_attempts=claimed_attempts,
                    error_code=error.error_code,
                    retryable=False,
                )
            logger.warning(
                "Job failed permanently before inference: job_id=%s error_code=%s",
                job.id,
                error.error_code,
            )
            return error.error_code

        stem = image_path.stem
        staging_dir = (
            self.processed_dir / ".staging" / f"{stem}__{job.id}__attempt{claimed_attempts}"
        ).resolve()
        final_dir = (self.processed_dir / stem).resolve()
        backup_root = (self.processed_dir / ".backup").resolve()

        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)

        hb_state = HeartbeatState(
            last_confirmed_lease_expires_at=job.lease_expires_at,
            last_confirmed_monotonic=time.monotonic(),
            lease_window_seconds=float(self.config.lease_seconds),
            safety_margin_seconds=float(self.config.safety_margin_seconds),
        )
        hb_stop = asyncio.Event()
        hb_task = asyncio.create_task(
            self._heartbeat_loop(
                job_id=job.id,
                claimed_attempts=claimed_attempts,
                hb_state=hb_state,
                stop_event=hb_stop,
            )
        )

        thread_entered = threading.Event()
        thread_done = threading.Event()

        def _run_pipeline_in_thread():
            thread_entered.set()
            try:
                return self.pipeline.process_image(
                    image_path=str(image_path),
                    output_dir=str(staging_dir),
                    prompt_profile=job.prompt_profile,
                )
            finally:
                thread_done.set()

        inference_future = asyncio.ensure_future(asyncio.to_thread(_run_pipeline_in_thread))
        cleanup_backup_fn = None
        pending_cancel: asyncio.CancelledError | None = None
        inference_error: Exception | None = None

        try:
            # Wait for the actual worker thread to complete even across repeated
            # coroutine cancellations so staging_dir, GPU memory, and DB pools are
            # never torn down while inference is still running.
            while True:
                try:
                    await asyncio.shield(inference_future)
                    break
                except asyncio.CancelledError as cancel_err:
                    pending_cancel = cancel_err
                    logger.warning(
                        "Cancellation received while awaiting GPU inference thread "
                        "for job_id=%s; waiting for thread completion before cleanup",
                        job.id,
                    )
                    if not thread_entered.is_set() and inference_future.cancelled():
                        break
                except Exception as err:
                    inference_error = err
                    break

            if pending_cancel is not None:
                if inference_error is None:
                    logger.info(
                        "Inference thread finished after cancellation for job_id=%s; "
                        "cleaning staging without publishing",
                        job.id,
                    )
                raise pending_cancel

            if inference_error is not None:
                raise inference_error

            hb_stop.set()
            await hb_task

            if not hb_state.can_finalize:
                logger.warning(
                    "Abandoning job_id=%s attempt=%d after inference: ownership lost or unconfirmed",
                    job.id,
                    claimed_attempts,
                )
                return "OWNERSHIP_LOST"

            verify_and_rewrite_staged_artifacts(
                staging_dir,
                final_dir,
                job_id=str(job.id),
                attempt=claimed_attempts,
                processing_version=job.processing_version,
            )

            def _publish():
                nonlocal cleanup_backup_fn
                restore_fn, cleanup_fn = publish_staged_artifacts(
                    staging_dir,
                    final_dir,
                    backup_root,
                    job_id=str(job.id),
                    attempt=claimed_attempts,
                    processing_version=job.processing_version,
                )
                cleanup_backup_fn = cleanup_fn
                return restore_fn

            async def _verify_committed() -> bool | None:
                try:
                    async with self.session_factory() as verify_session:
                        refreshed = await get_inference_job(verify_session, job.id)
                    if refreshed is None:
                        return False
                    return (
                        refreshed.status == InferenceJobStatus.SUCCEEDED
                        and refreshed.worker_id == self.config.worker_id
                        and refreshed.attempts == claimed_attempts
                    )
                except Exception:
                    return None

            async with self.session_factory() as session:
                finalize_kwargs = {
                    "job_id": job.id,
                    "worker_id": self.config.worker_id,
                    "claimed_attempts": claimed_attempts,
                    "publish_artifacts_fn": _publish,
                }
                import inspect

                try:
                    target_fn = finalize_job_succeeded
                    if hasattr(target_fn, "side_effect") and callable(target_fn.side_effect):
                        target_fn = target_fn.side_effect
                    sig = inspect.signature(target_fn)
                    if "verify_committed_fn" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    ):
                        finalize_kwargs["verify_committed_fn"] = _verify_committed
                except (TypeError, ValueError):
                    finalize_kwargs["verify_committed_fn"] = _verify_committed
                finalized = await finalize_job_succeeded(session, **finalize_kwargs)

            if not finalized:
                return "OWNERSHIP_LOST"

            if cleanup_backup_fn is not None:
                cleanup_backup_fn()

            logger.info(
                "Completed inference job_id=%s attempt=%d duration=%.2fs",
                job.id,
                claimed_attempts,
                time.perf_counter() - job_start,
            )
            return "SUCCEEDED"

        except asyncio.CancelledError:
            raise
        except Exception as error:
            hb_stop.set()
            if not hb_task.done():
                await hb_task

            error_code, retryable = classify_pipeline_exception(error)
            if error_code == "CUDA_OUT_OF_MEMORY":
                _release_cuda_cache()

            logger.exception(
                "Inference job failed: job_id=%s attempt=%d error_code=%s retryable=%s",
                job.id,
                claimed_attempts,
                error_code,
                retryable,
            )

            if not hb_state.ownership_lost and not hb_state.unconfirmed_deadline_passed:
                try:
                    async with self.session_factory() as session:
                        await mark_job_failed_or_retry(
                            session,
                            job_id=job.id,
                            worker_id=self.config.worker_id,
                            claimed_attempts=claimed_attempts,
                            error_code=error_code,
                            retryable=retryable,
                        )
                except Exception:
                    logger.exception(
                        "Failed to update failure/retry status for job_id=%s",
                        job.id,
                    )

            return error_code
        finally:
            hb_stop.set()
            if not hb_task.done():
                while not hb_task.done():
                    try:
                        await asyncio.shield(hb_task)
                    except asyncio.CancelledError:
                        hb_task.cancel()
                    except Exception:
                        break

            # Only remove staging_dir after verifying the inference thread has exited.
            if (not thread_entered.is_set() or thread_done.is_set()) and staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

    async def run_once(self) -> bool:
        """Optionally run recovery, claim at most one job, and process it.

        Returns True if a job was claimed and processed.
        """
        now_mono = time.monotonic()
        if now_mono - self._last_recovery_monotonic >= self.config.recovery_interval_seconds:
            await self.run_recovery()

        async with self.session_factory() as session:
            job = await claim_next_job(
                session,
                worker_id=self.config.worker_id,
                lease_seconds=self.config.lease_seconds,
            )

        if job is None:
            return False

        await self.process_job(job)
        return True

    async def run_forever(self) -> None:
        await self.startup()
        try:
            while not self.shutdown_event.is_set():
                try:
                    processed = await self.run_once()
                except Exception:
                    logger.exception("Unexpected error in worker polling loop.")
                    processed = False

                if self.shutdown_event.is_set():
                    break

                if not processed:
                    try:
                        await asyncio.wait_for(
                            self.shutdown_event.wait(),
                            timeout=self.config.poll_interval_seconds,
                        )
                    except asyncio.TimeoutError:
                        pass
        finally:
            _release_cuda_cache()
            await close_database()
            logger.info("GPU inference worker_id=%s stopped cleanly.", self.config.worker_id)


def _install_signal_handlers(worker: GPUInferenceWorker, loop: asyncio.AbstractEventLoop) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.request_shutdown)
        except NotImplementedError:
            signal.signal(sig, lambda *_args: loop.call_soon_threadsafe(worker.request_shutdown))


async def _async_main(once: bool) -> None:
    worker = GPUInferenceWorker()
    loop = asyncio.get_running_loop()
    _install_signal_handlers(worker, loop)

    if once:
        await worker.startup()
        try:
            await worker.run_once()
        finally:
            _release_cuda_cache()
            await close_database()
            logger.info("GPU inference worker_id=%s --once run finished.", worker.config.worker_id)
    else:
        await worker.run_forever()


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(description="SiteSyncAI standalone GPU inference worker.")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run recovery and process at most one queued job, then exit.",
    )
    args = parser.parse_args(argv)

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    asyncio.run(_async_main(once=args.once))


if __name__ == "__main__":
    main()
