"""Standalone CPU/RAM BIM/IFC processing worker backed by PostgreSQL bim_processing_jobs.

Completely independent of the GPU inference worker (no PyTorch, CUDA, or CV models).

Run continuously:
    python -m backend.worker.bim_worker

Single-job execution:
    python -m backend.worker.bim_worker --once
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sys
import time
from uuid import uuid4

from sqlalchemy import text

from backend.database.connection import AsyncSessionLocal, close_database
from backend.models.bim import BIMModelVersion, BIMProcessingJob
from backend.models.project_file import ProjectFile
from backend.services.bim_job_service import (
    claim_next_bim_job,
    mark_bim_job_failed_or_retry,
    persist_and_finalize_bim_job,
    recover_stale_bim_jobs,
    renew_bim_job_lease,
)
from backend.services.ifc_processing_service import (
    IFCProcessingError,
    export_ifc_to_glb,
    extract_ifc_metadata,
)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_UPLOAD_DIR = PROJECT_ROOT / "storage" / "uploads"
DEFAULT_BIM_PROCESSED_DIR = PROJECT_ROOT / "storage" / "bim" / "processed"
DEFAULT_MAX_IFC_SIZE_BYTES = 200 * 1024 * 1024  # 200 MB (configurable)
_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MB streaming chunks


class PermanentBIMJobError(RuntimeError):
    """Non-retryable BIM job error carrying a stable error code."""

    def __init__(self, error_code: str, message: str = "") -> None:
        super().__init__(message or error_code)
        self.error_code = error_code


@dataclass(frozen=True)
class BIMWorkerConfig:
    worker_id: str
    lease_seconds: int = 300
    heartbeat_interval_seconds: float = 30.0
    poll_interval_seconds: float = 5.0
    element_batch_size: int = 500
    max_ifc_size_bytes: int = DEFAULT_MAX_IFC_SIZE_BYTES

    def __post_init__(self) -> None:
        if not self.worker_id or not self.worker_id.strip():
            raise ValueError("worker_id must be non-empty.")
        if self.lease_seconds < 10:
            raise ValueError("lease_seconds must be >= 10.")
        if self.heartbeat_interval_seconds <= 0 or self.heartbeat_interval_seconds >= self.lease_seconds:
            raise ValueError("heartbeat_interval_seconds must be > 0 and < lease_seconds.")
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0.")
        if self.element_batch_size < 1:
            raise ValueError("element_batch_size must be >= 1.")
        if self.max_ifc_size_bytes < 1:
            raise ValueError("max_ifc_size_bytes must be >= 1.")


def build_default_worker_id() -> str:
    host = socket.gethostname().replace(" ", "-")[:40]
    return f"bim-{host}-{os.getpid()}-{uuid4().hex[:8]}"


def _compute_sha256_streaming(file_path: Path) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def validate_ifc_file_path(
    storage_path: str,
    upload_root: Path,
    *,
    expected_sha256: str,
    max_size_bytes: int = DEFAULT_MAX_IFC_SIZE_BYTES,
) -> Path:
    """Validate an IFC file path from DB records before parsing.

    Rejects path traversal, symlinks escaping ``upload_root``, non-regular files,
    oversized files, and SHA-256 mismatches. Never loads the full file into RAM.
    """
    if not storage_path or not isinstance(storage_path, str):
        raise PermanentBIMJobError("INVALID_STORAGE_PATH", "Empty storage_path.")

    root_resolved = upload_root.resolve()
    raw_path = Path(storage_path)
    if raw_path.is_symlink():
        raise PermanentBIMJobError("INVALID_STORAGE_PATH", "Symlink IFC paths are rejected.")

    resolved = raw_path.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise PermanentBIMJobError(
            "INVALID_STORAGE_PATH",
            "IFC storage path escapes configured upload root.",
        ) from exc

    if not resolved.exists():
        raise PermanentBIMJobError("MISSING_IFC_FILE", "IFC file does not exist.")
    if not resolved.is_file():
        raise PermanentBIMJobError("INVALID_STORAGE_PATH", "IFC path is not a regular file.")

    size_bytes = resolved.stat().st_size
    if size_bytes <= 0:
        raise PermanentBIMJobError("INVALID_IFC_FILE", "IFC file is empty.")
    if size_bytes > max_size_bytes:
        raise PermanentBIMJobError(
            "IFC_FILE_TOO_LARGE",
            f"IFC file size {size_bytes} exceeds limit {max_size_bytes}.",
        )

    actual_sha256 = _compute_sha256_streaming(resolved)
    expected = (expected_sha256 or "").strip().lower()
    if expected and actual_sha256 != expected:
        raise PermanentBIMJobError("SHA256_MISMATCH", "IFC file checksum mismatch.")

    return resolved


def classify_bim_exception(error: Exception) -> tuple[str, bool]:
    """Map an exception raised during BIM processing to ``(error_code, retryable)``."""
    if isinstance(error, PermanentBIMJobError):
        return error.error_code, False
    if isinstance(error, IFCProcessingError):
        return "INVALID_IFC_FILE", False
    if isinstance(error, FileNotFoundError):
        return "MISSING_IFC_FILE", False
    return "BIM_PROCESSING_ERROR", True


_BIM_STAGING_RE = re.compile(
    r"^[0-9a-fA-F-]{36}__[0-9a-fA-F-]{36}__attempt\d+$"
)


def reconcile_bim_staging_dirs(
    processed_root: Path,
    *,
    min_age_seconds: float = 3600.0,
) -> dict[str, int]:
    """Conservatively remove abandoned `.staging/` directories older than ``min_age_seconds``.

    Never touches symlinks, directories outside `.staging/`, final version directories,
    or recent staging directories that may belong to an active worker.
    """
    summary = {"staging_removed": 0, "staging_skipped": 0}
    staging_root = processed_root.resolve() / ".staging"
    if staging_root.is_symlink() or not staging_root.is_dir():
        return summary

    now = time.time()
    staging_resolved = staging_root.resolve()
    for entry in sorted(staging_root.iterdir()):
        try:
            if entry.is_symlink() or not entry.is_dir():
                summary["staging_skipped"] += 1
                continue
            if not _BIM_STAGING_RE.match(entry.name):
                summary["staging_skipped"] += 1
                continue
            entry_resolved = entry.resolve()
            if entry_resolved.parent != staging_resolved:
                summary["staging_skipped"] += 1
                continue
            age = now - entry.stat().st_mtime
            if age < min_age_seconds:
                summary["staging_skipped"] += 1
                continue
            shutil.rmtree(entry, ignore_errors=False)
            summary["staging_removed"] += 1
        except OSError as exc:
            logger.warning("Skipping BIM staging cleanup for %s: %s", entry, exc)
            summary["staging_skipped"] += 1
    return summary


class BIMWorker:
    def __init__(
        self,
        *,
        session_factory=AsyncSessionLocal,
        config: BIMWorkerConfig | None = None,
        upload_root: Path | None = None,
        processed_root: Path | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.config = config or BIMWorkerConfig(worker_id=build_default_worker_id())
        self.upload_root = (upload_root or DEFAULT_UPLOAD_DIR).resolve()
        self.processed_root = (processed_root or DEFAULT_BIM_PROCESSED_DIR).resolve()
        self.shutdown_event = asyncio.Event()

    def request_shutdown(self) -> None:
        if not self.shutdown_event.is_set():
            logger.info("Shutdown requested for BIM worker_id=%s", self.config.worker_id)
            self.shutdown_event.set()

    async def startup(self) -> None:
        logger.info("Starting BIM worker_id=%s", self.config.worker_id)
        async with self.session_factory() as session:
            await session.execute(text("SELECT 1"))
        await self.run_recovery()
        try:
            reconcile_bim_staging_dirs(self.processed_root)
        except Exception:
            logger.exception("BIM staging reconciliation failed during startup; continuing.")
        logger.info("BIM worker_id=%s ready.", self.config.worker_id)

    async def run_recovery(self) -> dict[str, int]:
        async with self.session_factory() as session:
            return await recover_stale_bim_jobs(session)

    async def _heartbeat_loop(
        self,
        *,
        job_id,
        claimed_attempts: int,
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

            try:
                async with self.session_factory() as hb_session:
                    new_lease = await renew_bim_job_lease(
                        hb_session,
                        job_id=job_id,
                        worker_id=self.config.worker_id,
                        claimed_attempts=claimed_attempts,
                        lease_seconds=self.config.lease_seconds,
                    )
                if new_lease is None:
                    logger.warning(
                        "BIM heartbeat rejected (ownership/lease lost) for job_id=%s attempt=%d",
                        job_id,
                        claimed_attempts,
                    )
                    break
            except Exception:
                logger.exception("Transient BIM heartbeat failure for job_id=%s", job_id)

    async def process_job(self, job: BIMProcessingJob) -> str:
        start = time.perf_counter()
        claimed_attempts = job.attempts
        stop_hb = asyncio.Event()
        hb_task = asyncio.create_task(
            self._heartbeat_loop(
                job_id=job.id,
                claimed_attempts=claimed_attempts,
                stop_event=stop_hb,
            )
        )

        extracted = None
        staging_dir: Path | None = None
        try:
            async with self.session_factory() as session:
                version = await session.get(BIMModelVersion, job.bim_model_version_id)
                if version is None:
                    raise PermanentBIMJobError("MISSING_MODEL_VERSION", "BIMModelVersion not found.")
                project_file = await session.get(ProjectFile, version.project_file_id)
                if project_file is None:
                    raise PermanentBIMJobError("MISSING_IFC_FILE", "ProjectFile not found.")
                version_id = version.id
                storage_path = project_file.storage_path
                expected_sha256 = version.sha256

            ifc_path = validate_ifc_file_path(
                storage_path,
                self.upload_root,
                expected_sha256=expected_sha256,
                max_size_bytes=self.config.max_ifc_size_bytes,
            )

            staging_dir = (
                self.processed_root
                / ".staging"
                / f"{version_id}__{job.id}__attempt{claimed_attempts}"
            )
            staging_glb = staging_dir / "model.glb"
            final_dir = self.processed_root / str(version_id)
            final_glb = final_dir / "model.glb"

            def _extract_and_export():
                meta = extract_ifc_metadata(ifc_path)
                expected_gids = {el.global_id for el in meta.elements}
                glb = export_ifc_to_glb(
                    ifc_path,
                    staging_glb,
                    expected_global_ids=expected_gids,
                )
                return meta, glb

            # Shield parsing & GLB export thread so cancellation never abandons active C++/OCCT work.
            work_task = asyncio.create_task(asyncio.to_thread(_extract_and_export))
            try:
                extracted, glb_result = await asyncio.shield(work_task)
            except asyncio.CancelledError:
                logger.warning(
                    "Cancellation received while processing IFC/GLB for job_id=%s; waiting for thread completion",
                    job.id,
                )
                while not work_task.done():
                    try:
                        await asyncio.shield(work_task)
                    except asyncio.CancelledError:
                        continue
                raise

            stop_hb.set()
            await hb_task

            def _promote_glb() -> None:
                if glb_result.geometry_status in {"ready", "partial"} and staging_glb.is_file():
                    final_dir.mkdir(parents=True, exist_ok=True)
                    os.replace(str(staging_glb), str(final_glb))

            geometry_metadata = {
                "glb_relative_path": f"{version_id}/model.glb"
                if glb_result.geometry_status in {"ready", "partial"}
                else None,
                "glb_file_size": glb_result.file_size,
                "glb_sha256": glb_result.sha256 or None,
                "geometry_node_count": glb_result.node_count,
                "geometry_mesh_count": glb_result.mesh_count,
                "geometry_exported_shapes": glb_result.exported_shape_count,
                "geometry_unmapped_nodes": list(glb_result.unmapped_node_names),
                "geometry_warnings": list(glb_result.warnings),
                "geometry_export_duration_ms": glb_result.export_duration_ms,
            }

            async with self.session_factory() as session:
                finalized = await persist_and_finalize_bim_job(
                    session,
                    job_id=job.id,
                    worker_id=self.config.worker_id,
                    claimed_attempts=claimed_attempts,
                    extracted=extracted,
                    batch_size=self.config.element_batch_size,
                    geometry_status=glb_result.geometry_status,
                    geometry_metadata=geometry_metadata,
                    promote_artifacts_fn=_promote_glb,
                )
            if not finalized:
                return "OWNERSHIP_LOST"

            logger.info(
                "Completed BIM job_id=%s attempt=%d elements=%d storeys=%d glb_nodes=%d status=%s duration=%.2fs",
                job.id,
                claimed_attempts,
                extracted.element_count,
                extracted.storey_count,
                glb_result.node_count,
                glb_result.geometry_status,
                time.perf_counter() - start,
            )
            return "SUCCEEDED"

        except asyncio.CancelledError:
            stop_hb.set()
            if not hb_task.done():
                await hb_task
            raise
        except Exception as exc:
            stop_hb.set()
            if not hb_task.done():
                await hb_task
            error_code, retryable = classify_bim_exception(exc)
            logger.exception(
                "BIM job failed: job_id=%s attempt=%d error_code=%s retryable=%s",
                job.id,
                claimed_attempts,
                error_code,
                retryable,
            )
            async with self.session_factory() as session:
                await mark_bim_job_failed_or_retry(
                    session,
                    job_id=job.id,
                    worker_id=self.config.worker_id,
                    claimed_attempts=claimed_attempts,
                    error_code=error_code,
                    retryable=retryable,
                )
            return error_code
        finally:
            extracted = None
            if staging_dir is not None and staging_dir.exists() and not staging_dir.is_symlink():
                shutil.rmtree(staging_dir, ignore_errors=True)

    async def run_once(self) -> str | None:
        async with self.session_factory() as session:
            job = await claim_next_bim_job(
                session,
                worker_id=self.config.worker_id,
                lease_seconds=self.config.lease_seconds,
            )
        if job is None:
            return None
        return await self.process_job(job)

    async def run_forever(self) -> None:
        while not self.shutdown_event.is_set():
            outcome = await self.run_once()
            if outcome is None:
                try:
                    await asyncio.wait_for(
                        self.shutdown_event.wait(),
                        timeout=self.config.poll_interval_seconds,
                    )
                except asyncio.TimeoutError:
                    pass


async def _run_cli(once: bool) -> None:
    worker = BIMWorker()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.request_shutdown)
        except NotImplementedError:
            pass
    try:
        await worker.startup()
        if once:
            await worker.run_once()
        else:
            await worker.run_forever()
    finally:
        await close_database()


def main(argv: list[str] | None = None) -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    parser = argparse.ArgumentParser(description="Standalone SiteSyncAI BIM/IFC worker")
    parser.add_argument("--once", action="store_true", help="Process at most one job and exit.")
    args = parser.parse_args(argv)
    asyncio.run(_run_cli(once=args.once))


if __name__ == "__main__":
    main()
