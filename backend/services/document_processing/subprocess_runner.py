"""Hardened subprocess execution with explicit interpreters and process-tree termination.

Uses ``subprocess.Popen`` (never ``shell=True``), puts every child into its own
process group/session, enforces wall-clock timeouts and optional cancellation events,
and terminates the **entire process tree** on Windows (``taskkill /T /F``) or POSIX
(``os.killpg(..., SIGKILL)``) before reaping the child handle.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_IS_WINDOWS = os.name == "nt"
_DRAIN_GRACE_SECONDS = 5.0
_STDIO_TAIL_CHARS = 2000


@dataclass(frozen=True)
class SubprocessOutcome:
    ok: bool
    payload: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    returncode: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    duration_seconds: float = 0.0
    stdout_tail: str = ""
    stderr_tail: str = ""


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Forcefully terminate ``proc`` and any descendant processes it spawned."""
    if proc.poll() is not None:
        return

    pid = proc.pid
    killed_via_psutil = False
    if _IS_WINDOWS:
        try:
            import psutil

            root = psutil.Process(pid)
            children = root.children(recursive=True)
            for child in children:
                try:
                    child.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            try:
                root.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
            psutil.wait_procs([*children, root], timeout=_DRAIN_GRACE_SECONDS)
            killed_via_psutil = True
        except Exception as exc:
            logger.debug("psutil process-tree kill unavailable for PID=%s (%s); trying taskkill.", pid, exc)

        if not killed_via_psutil:
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
            except Exception as exc:
                logger.warning("taskkill failed for PID=%s (%s); falling back to proc.kill().", pid, exc)
                try:
                    proc.kill()
                except OSError:
                    pass
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass

    try:
        proc.wait(timeout=_DRAIN_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except OSError:
            pass


def _build_popen_kwargs(
    *,
    env: dict[str, str] | None = None,
    cwd: Path | str | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "shell": False,
    }
    if env is not None:
        kwargs["env"] = env
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if _IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return kwargs


def run_json_subprocess(
    cmd: list[str],
    *,
    output_json_path: Path,
    timeout_seconds: float,
    cancel_event: threading.Event | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | str | None = None,
    poll_interval_seconds: float = 0.05,
) -> SubprocessOutcome:
    """Execute ``cmd`` via ``Popen``, validate ``output_json_path`` is a JSON object."""
    if not cmd or not isinstance(cmd, list) or not all(isinstance(a, str) for a in cmd):
        raise ValueError("cmd must be a non-empty list of strings.")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be > 0.")

    t0 = time.perf_counter()
    try:
        proc = subprocess.Popen(cmd, **_build_popen_kwargs(env=env, cwd=cwd))
    except OSError as exc:
        return SubprocessOutcome(
            ok=False,
            error_code="SUBPROCESS_LAUNCH_FAILED",
            error_message=f"{type(exc).__name__}: {exc}",
            duration_seconds=round(time.perf_counter() - t0, 3),
        )

    stdout_buf: list[str] = []
    stderr_buf: list[str] = []

    def _drain(stream, bucket: list[str]) -> None:
        try:
            data = stream.read()
            if data:
                bucket.append(data)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_buf), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_buf), daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    cancelled = False
    deadline = t0 + timeout_seconds

    try:
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                terminate_process_tree(proc)
                break
            if time.perf_counter() >= deadline:
                timed_out = True
                terminate_process_tree(proc)
                break
            time.sleep(poll_interval_seconds)
    finally:
        if proc.poll() is None:
            terminate_process_tree(proc)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

    duration = round(time.perf_counter() - t0, 3)
    stdout_tail = "".join(stdout_buf)[-_STDIO_TAIL_CHARS:]
    stderr_tail = "".join(stderr_buf)[-_STDIO_TAIL_CHARS:]
    rc = proc.returncode

    if cancelled:
        return SubprocessOutcome(
            ok=False,
            error_code="SUBPROCESS_CANCELLED",
            error_message="Subprocess cancelled and process tree terminated.",
            returncode=rc,
            cancelled=True,
            duration_seconds=duration,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
        )

    if timed_out:
        return SubprocessOutcome(
            ok=False,
            error_code="SUBPROCESS_TIMEOUT",
            error_message=f"Timed out after {timeout_seconds}s; process tree terminated.",
            returncode=rc,
            timed_out=True,
            duration_seconds=duration,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
        )

    if rc != 0:
        return SubprocessOutcome(
            ok=False,
            error_code="SUBPROCESS_FAILED",
            error_message=stderr_tail or stdout_tail or f"Exited with return code {rc}.",
            returncode=rc,
            duration_seconds=duration,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
        )

    if not output_json_path.is_file():
        return SubprocessOutcome(
            ok=False,
            error_code="MISSING_OUTPUT_JSON",
            error_message="Subprocess exited 0 without writing output JSON.",
            returncode=rc,
            duration_seconds=duration,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
        )

    try:
        payload = json.loads(output_json_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Output JSON root must be an object.")
    except Exception as exc:
        return SubprocessOutcome(
            ok=False,
            error_code="INVALID_JSON",
            error_message=f"{type(exc).__name__}: {exc}",
            returncode=rc,
            duration_seconds=duration,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
        )

    return SubprocessOutcome(
        ok=True,
        payload=payload,
        returncode=rc,
        duration_seconds=duration,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
    )
