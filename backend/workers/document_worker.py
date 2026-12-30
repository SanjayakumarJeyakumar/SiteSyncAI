"""Standalone CPU document/OCR processing worker backed by `document_processing_jobs`.

Completely independent of GPU/PyTorch/GroundingDINO/SAM2. Never imports Docling,
PaddleOCR, PaddlePaddle, or OpenCV directly — delegates extraction strictly to
``backend.services.document_processing.extract_document()`` which invokes isolated
engine CLI runners via ``subprocess.Popen`` with process-tree cleanup.

Run continuously:
    python -m backend.workers.document_worker

Single-job execution:
    python -m backend.workers.document_worker --once
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import signal
import socket
import sys
import threading
import time
from uuid import UUID, uuid4

from sqlalchemy import text

from backend.database.connection import AsyncSessionLocal, close_database
from backend.models.document import (
    DocumentProcessingJob,
    DocumentProcessingJobStatus,
    DocumentVersion,
)
from backend.models.project_file import ProjectFile
from backend.services.document_classification_service import (
    classify_and_persist_version_pages,
)
from backend.services.document_job_service import (
    claim_next_document_job,
    mark_document_job_failed_or_retry,
    persist_and_finalize_document_job,
    recover_stale_document_jobs,
    renew_document_job_lease,
)
from backend.services.document_processing import (
    ExtractionConfig,
    extract_document,
)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_UPLOAD_DIR = PROJECT_ROOT / "storage" / "uploads"
DEFAULT_MAX_PDF_BYTES = 100 * 1024 * 1024  # 100 MB
_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MB


class PermanentDocumentJobError(RuntimeError):
    """Non-retryable document job error carrying a stable machine-readable code."""

    def __init__(self, error_code: str, message: str = "") -> None:
        super().__init__(message or error_code)
        self.error_code = error_code


@dataclass(frozen=True)
class DocumentWorkerConfig:
    worker_id: str
    lease_seconds: int = 600
    heartbeat_interval_seconds: float = 30.0
    poll_interval_seconds: float = 5.0
    recovery_interval_seconds: float = 30.0
    max_pdf_bytes: int = DEFAULT_MAX_PDF_BYTES
    extraction_config: ExtractionConfig = ExtractionConfig()
    project_id: UUID | None = None

    def __post_init__(self) -> None:
        if not self.worker_id or not self.worker_id.strip():
            raise ValueError("worker_id must be non-empty.")
        if self.lease_seconds < 10:
            raise ValueError("lease_seconds must be >= 10.")
        if self.heartbeat_interval_seconds <= 0 or self.heartbeat_interval_seconds >= self.lease_seconds:
            raise ValueError("heartbeat_interval_seconds must be > 0 and < lease_seconds.")
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0.")
        if self.recovery_interval_seconds <= 0:
            raise ValueError("recovery_interval_seconds must be > 0.")
        if self.max_pdf_bytes < 1:
            raise ValueError("max_pdf_bytes must be >= 1.")


def build_default_worker_id() -> str:
    host = socket.gethostname().replace(" ", "-")[:40]
    return f"doc-{host}-{os.getpid()}-{uuid4().hex[:8]}"


def _compute_sha256_streaming(file_path: Path) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def validate_pdf_file_path(
    storage_path: str,
    upload_root: Path,
    *,
    expected_sha256: str,
    max_size_bytes: int = DEFAULT_MAX_PDF_BYTES,
) -> Path:
    """Validate a PDF path from DB records before passing it to extractors."""
    if not storage_path or not isinstance(storage_path, str):
        raise PermanentDocumentJobError("INVALID_STORAGE_PATH", "Empty storage_path.")

    root_resolved = upload_root.resolve()
    raw_path = Path(storage_path)
    if raw_path.is_symlink():
        raise PermanentDocumentJobError("INVALID_STORAGE_PATH", "Symlink PDF paths are rejected.")

    resolved = raw_path.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise PermanentDocumentJobError(
            "INVALID_STORAGE_PATH",
            "PDF storage path escapes configured upload root.",
        ) from exc

    if not resolved.exists():
        raise PermanentDocumentJobError("MISSING_PDF_FILE", "PDF file does not exist.")
    if not resolved.is_file():
        raise PermanentDocumentJobError("INVALID_STORAGE_PATH", "PDF path is not a regular file.")

    size_bytes = resolved.stat().st_size
    if size_bytes <= 0:
        raise PermanentDocumentJobError("EMPTY_FILE", "PDF file is empty.")
    if size_bytes > max_size_bytes:
        raise PermanentDocumentJobError(
            "PDF_TOO_LARGE",
            f"PDF size {size_bytes} exceeds limit {max_size_bytes}.",
        )

    actual_sha256 = _compute_sha256_streaming(resolved)
    expected = (expected_sha256 or "").strip().lower()
    if expected and actual_sha256 != expected:
        raise PermanentDocumentJobError("SHA256_MISMATCH", "PDF file checksum mismatch.")

    return resolved


_NON_RETRYABLE_ERROR_CODES = frozenset(
    {
        "INVALID_STORAGE_PATH",
        "MISSING_PDF_FILE",
        "SHA256_MISMATCH",
        "EMPTY_FILE",
        "PDF_TOO_LARGE",
        "PDF_ENCRYPTED",
        "TOO_MANY_PAGES",
        "CORRUPT_PDF",
        "UNSUPPORTED_MIXED_DOCUMENT",
        "EMPTY_DOCUMENT",
        "FILE_NOT_FOUND",
        "INVALID_IMAGE",
    }
)


def classify_document_exception(error: Exception) -> tuple[str, bool]:
    if isinstance(error, PermanentDocumentJobError):
        return error.error_code, False
    if isinstance(error, FileNotFoundError):
        return "MISSING_PDF_FILE", False
    return "DOCUMENT_PROCESSING_ERROR", True


def classify_extraction_error_retryable(error_code: str | None) -> bool:
    if not error_code:
        return True
    return error_code not in _NON_RETRYABLE_ERROR_CODES


class DocumentWorker:
    """Sequential CPU document extraction worker (1 job, max 1 OCR subprocess at a time)."""

    def __init__(
        self,
        *,
        session_factory=AsyncSessionLocal,
        config: DocumentWorkerConfig | None = None,
        upload_root: Path | None = None,
        extractor_fn=extract_document,
    ) -> None:
        self.session_factory = session_factory
        self.config = config or DocumentWorkerConfig(worker_id=build_default_worker_id())
        self.upload_root = (upload_root or DEFAULT_UPLOAD_DIR).resolve()
        self.extractor_fn = extractor_fn
        self.shutdown_event = asyncio.Event()
        self._active_cancel_event: threading.Event | None = None
        self._last_recovery_monotonic: float | None = None

    def request_shutdown(self) -> None:
        if not self.shutdown_event.is_set():
            logger.info("Shutdown requested for document worker_id=%s", self.config.worker_id)
            self.shutdown_event.set()
        if self._active_cancel_event is not None:
            self._active_cancel_event.set()

    async def startup(self) -> None:
        logger.info("Starting document worker_id=%s", self.config.worker_id)
        async with self.session_factory() as session:
            await session.execute(text("SELECT 1"))
        await self.run_recovery()
        logger.info("Document worker_id=%s ready.", self.config.worker_id)

    async def run_recovery(self) -> dict[str, int]:
        try:
            async with self.session_factory() as session:
                return await recover_stale_document_jobs(session, project_id=self.config.project_id)
        finally:
            self._last_recovery_monotonic = time.monotonic()

    async def _run_isolated_page_classification(
        self,
        *,
        project_id: UUID,
        document_version_id: UUID,
        generation: int,
    ) -> dict | None:
        """Execute deterministic page classification without risking persisted extraction data."""
        try:
            async with self.session_factory() as session:
                result = await classify_and_persist_version_pages(
                    session,
                    project_id=project_id,
                    document_version_id=document_version_id,
                    classifier_generation=generation,
                )
            logger.info(
                "Page classification completed version_id=%s generation=%d status=%s pages=%s sections=%s",
                document_version_id,
                generation,
                result.get("status"),
                result.get("page_count"),
                result.get("section_count"),
            )
            return result
        except Exception as exc:
            logger.exception(
                "Page classification failed (extraction preserved) project_id=%s version_id=%s generation=%d",
                project_id,
                document_version_id,
                generation,
            )
            try:
                from sqlalchemy import select as sa_select

                async with self.session_factory() as meta_session:
                    ver = (
                        await meta_session.execute(
                            sa_select(DocumentVersion)
                            .where(
                                DocumentVersion.id == document_version_id,
                                DocumentVersion.project_id == project_id,
                            )
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if ver is not None and generation >= int(ver.published_generation or 0):
                        meta = dict(ver.metadata_json or {})
                        meta["page_classification"] = {
                            "status": "failed",
                            "classifier_generation": generation,
                            "error_type": type(exc).__name__,
                        }
                        ver.metadata_json = meta
                        await meta_session.commit()
            except Exception:
                logger.exception(
                    "Could not record classification failure metadata version_id=%s generation=%d",
                    document_version_id,
                    generation,
                )
            return None

    async def maybe_run_recovery(self) -> dict[str, int] | None:
        """Run stale-job recovery when ``recovery_interval_seconds`` has elapsed.

        Logs transient database errors without terminating the worker loop so recovery
        is safely retried on the next scheduled interval.
        """
        now = time.monotonic()
        if (
            self._last_recovery_monotonic is not None
            and (now - self._last_recovery_monotonic) < self.config.recovery_interval_seconds
        ):
            return None
        try:
            return await self.run_recovery()
        except Exception:
            logger.exception(
                "Periodic stale document job recovery failed; will retry after %.1fs",
                self.config.recovery_interval_seconds,
            )
            return None

    async def _heartbeat_loop(
        self,
        *,
        job_id,
        claimed_attempts: int,
        stop_event: asyncio.Event,
        cancel_event: threading.Event,
        lease_lost_event: asyncio.Event,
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
                    new_lease = await renew_document_job_lease(
                        hb_session,
                        job_id=job_id,
                        worker_id=self.config.worker_id,
                        claimed_attempts=claimed_attempts,
                        lease_seconds=self.config.lease_seconds,
                    )
                if new_lease is None:
                    logger.warning(
                        "Document heartbeat rejected (ownership/lease lost) job_id=%s attempt=%d; cancelling subprocess",
                        job_id,
                        claimed_attempts,
                    )
                    lease_lost_event.set()
                    cancel_event.set()
                    break
            except Exception:
                logger.exception("Transient document heartbeat failure for job_id=%s", job_id)

    async def process_job(self, job: DocumentProcessingJob) -> str:
        t0 = time.perf_counter()
        claimed_attempts = job.attempts
        stop_hb = asyncio.Event()
        lease_lost = asyncio.Event()
        cancel_event = threading.Event()
        if self.shutdown_event.is_set():
            cancel_event.set()
        self._active_cancel_event = cancel_event

        hb_task = asyncio.create_task(
            self._heartbeat_loop(
                job_id=job.id,
                claimed_attempts=claimed_attempts,
                stop_event=stop_hb,
                cancel_event=cancel_event,
                lease_lost_event=lease_lost,
            )
        )

        try:
            async with self.session_factory() as session:
                version = await session.get(DocumentVersion, job.document_version_id)
                if version is None:
                    raise PermanentDocumentJobError("MISSING_DOCUMENT_VERSION", "DocumentVersion not found.")
                project_file = await session.get(ProjectFile, version.project_file_id)
                if project_file is None:
                    raise PermanentDocumentJobError("MISSING_PDF_FILE", "ProjectFile not found.")
                storage_path = project_file.storage_path
                expected_sha256 = version.sha256
                version_id = version.id

            pdf_path = validate_pdf_file_path(
                storage_path,
                self.upload_root,
                expected_sha256=expected_sha256,
                max_size_bytes=self.config.max_pdf_bytes,
            )

            logger.info(
                "Extracting document job_id=%s version_id=%s generation=%d attempt=%d",
                job.id,
                version_id,
                job.generation,
                claimed_attempts,
            )

            extraction_result = await asyncio.to_thread(
                self.extractor_fn,
                pdf_path,
                document_id=str(version_id),
                config=self.config.extraction_config,
                cancel_event=cancel_event,
            )

            stop_hb.set()
            await hb_task

            if lease_lost.is_set():
                logger.warning("Aborting publish for job_id=%s because lease was lost.", job.id)
                return "OWNERSHIP_LOST"

            err_obj = extraction_result.get("error") or {}
            ext_status = (extraction_result.get("document") or {}).get("extraction_status")
            err_code = err_obj.get("code")

            if self.shutdown_event.is_set() and err_code == "SUBPROCESS_CANCELLED":
                async with self.session_factory() as session:
                    await mark_document_job_failed_or_retry(
                        session,
                        job_id=job.id,
                        worker_id=self.config.worker_id,
                        claimed_attempts=claimed_attempts,
                        error_code="WORKER_SHUTDOWN",
                        retryable=True,
                    )
                return "REQUEUED_SHUTDOWN"

            # Retryable runner/timeout failures requeue instead of publishing FAILED prematurely.
            if (
                ext_status == "FAILED"
                and err_code
                and classify_extraction_error_retryable(err_code)
                and claimed_attempts < job.max_attempts
            ):
                async with self.session_factory() as session:
                    target = await mark_document_job_failed_or_retry(
                        session,
                        job_id=job.id,
                        worker_id=self.config.worker_id,
                        claimed_attempts=claimed_attempts,
                        error_code=err_code,
                        retryable=True,
                    )
                logger.warning(
                    "Retryable extraction error job_id=%s code=%s target=%s",
                    job.id,
                    err_code,
                    target,
                )
                return "REQUEUED"

            async with self.session_factory() as session:
                outcome = await persist_and_finalize_document_job(
                    session,
                    job_id=job.id,
                    worker_id=self.config.worker_id,
                    claimed_attempts=claimed_attempts,
                    extraction_result=extraction_result,
                )

            if not outcome.published:
                logger.warning(
                    "Publish skipped for job_id=%s reason=%s",
                    job.id,
                    outcome.reason,
                )
                return outcome.reason.upper()

            logger.info(
                "Finalized document job_id=%s generation=%d status=%s version_status=%s outcome=%s pages=%d duration=%.2fs",
                job.id,
                job.generation,
                outcome.job_status.value if outcome.job_status else None,
                outcome.version_status.value if outcome.version_status else None,
                (extraction_result.get("document") or {}).get("outcome_code"),
                outcome.page_count,
                time.perf_counter() - t0,
            )

            # Stage 2 (isolated): deterministic rules-v2.1.0 page classification (VLM disabled).
            # Failures are logged and recorded in metadata_json without affecting extraction status.
            if outcome.job_status is DocumentProcessingJobStatus.SUCCEEDED and outcome.page_count > 0:
                await self._run_isolated_page_classification(
                    project_id=job.project_id,
                    document_version_id=version_id,
                    generation=job.generation,
                )

            return outcome.job_status.value.upper() if outcome.job_status else "SUCCEEDED"

        except asyncio.CancelledError:
            cancel_event.set()
            stop_hb.set()
            if not hb_task.done():
                await hb_task
            raise
        except Exception as exc:
            stop_hb.set()
            if not hb_task.done():
                await hb_task
            error_code, retryable = classify_document_exception(exc)
            logger.exception(
                "Document job failed: job_id=%s attempt=%d error_code=%s retryable=%s",
                job.id,
                claimed_attempts,
                error_code,
                retryable,
            )
            try:
                async with self.session_factory() as session:
                    await mark_document_job_failed_or_retry(
                        session,
                        job_id=job.id,
                        worker_id=self.config.worker_id,
                        claimed_attempts=claimed_attempts,
                        error_code=error_code,
                        retryable=retryable,
                    )
            except Exception:
                logger.exception("Could not record failure state for job_id=%s", job.id)
            return "FAILED"
        finally:
            self._active_cancel_event = None

    async def run_once(self) -> str | None:
        async with self.session_factory() as session:
            job = await claim_next_document_job(
                session,
                worker_id=self.config.worker_id,
                lease_seconds=self.config.lease_seconds,
                project_id=self.config.project_id,
            )
        if job is None:
            return None
        return await self.process_job(job)

    async def run_forever(self) -> None:
        await self.startup()
        while not self.shutdown_event.is_set():
            await self.maybe_run_recovery()
            try:
                outcome = await self.run_once()
            except Exception:
                logger.exception("Unexpected error during document worker poll cycle.")
                outcome = None

            if outcome is None:
                try:
                    await asyncio.wait_for(
                        self.shutdown_event.wait(),
                        timeout=self.config.poll_interval_seconds,
                    )
                except asyncio.TimeoutError:
                    pass
        logger.info("Document worker_id=%s stopped cleanly.", self.config.worker_id)


def _install_signal_handlers(worker: DocumentWorker) -> None:
    def _handle(_signum, _frame) -> None:
        worker.request_shutdown()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass


async def _main_async(args: argparse.Namespace) -> int:
    cfg = DocumentWorkerConfig(
        worker_id=args.worker_id or build_default_worker_id(),
        lease_seconds=args.lease_seconds,
        heartbeat_interval_seconds=args.heartbeat_interval,
        poll_interval_seconds=args.poll_interval,
        recovery_interval_seconds=args.recovery_interval,
    )
    worker = DocumentWorker(config=cfg)
    _install_signal_handlers(worker)
    try:
        if args.once:
            await worker.startup()
            outcome = await worker.run_once()
            logger.info("Single-job run outcome: %s", outcome)
        else:
            await worker.run_forever()
    finally:
        await close_database()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="Standalone SiteSyncAI Document/OCR worker.")
    parser.add_argument("--once", action="store_true", help="Claim and process at most one job.")
    parser.add_argument("--worker-id", default=None, help="Explicit worker identifier.")
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--recovery-interval", type=float, default=30.0)
    parser.add_argument("--lease-seconds", type=int, default=600)
    parser.add_argument("--heartbeat-interval", type=float, default=30.0)
    args = parser.parse_args(argv)

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    sys.exit(main())

