"""
DANGER ROOM SERVICE — core/engine/danger_room_service.py
=========================================================
Local HTTP validation service that replaces the GitHub Actions CI loop when
``DANGER_ROOM_MODE=local`` is set on ``DangerRoomWatchdog``.

OE-3 (Wave 9): When ``DANGER_ROOM_MODE=service`` is set, the service additionally
exposes async task-tracking endpoints that allow Core to enqueue CI runs and poll
for results without blocking:

  POST /ci/run        — Enqueue a CI task; returns task_id (fire-and-forget)
  GET  /ci/status/{task_id} — Poll task status and retrieve results

Legacy synchronous endpoint (still supported in both modes):
  POST /validate      — Synchronous run, blocks until pytest completes
  GET  /health        — Liveness probe

Authentication (DANGER_ROOM_MODE=service):
  When ``DANGER_ROOM_API_KEY`` env var is set, every request MUST supply
  ``Authorization: Bearer <key>`` or ``X-Danger-Room-Key: <key>``.
  Key validation is skipped in ``local`` mode (loopback trusted).

Environment variables:
  DANGER_ROOM_PORT     — TCP port (default: 7771)
  DANGER_ROOM_HOST     — Bind host (default: 127.0.0.1)
  DANGER_ROOM_PYTEST   — Space-separated pytest command (default: python -m pytest)
  DANGER_ROOM_ROOT     — Working directory for test runs (default: cwd)
  DANGER_ROOM_MODE     — "local" (default) | "service"
  DANGER_ROOM_API_KEY  — Shared secret for service-mode auth (optional)
  DANGER_ROOM_MAX_JOBS — Max concurrent background jobs in service mode (default: 4)
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
import uuid
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)

# ── Configuration from environment ────────────────────────────────────────────
_PYTEST_CMD: list[str] = os.environ.get("DANGER_ROOM_PYTEST", "python -m pytest").split()
_DANGER_ROOM_ROOT: str = os.environ.get("DANGER_ROOM_ROOT", ".")
_DANGER_ROOM_MODE: str = os.environ.get("DANGER_ROOM_MODE", "local")
_DANGER_ROOM_API_KEY: str | None = os.environ.get("DANGER_ROOM_API_KEY") or None
_MAX_JOBS: int = int(os.environ.get("DANGER_ROOM_MAX_JOBS", "4"))

# ── In-memory task registry (service mode) ────────────────────────────────────


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    TIMEOUT = "timeout"


class _CITask:
    """Mutable task record stored in the task registry."""

    def __init__(self, task_id: str, branch: str, test_path: str, env: dict[str, str]) -> None:
        self.task_id = task_id
        self.branch = branch
        self.test_path = test_path
        self.extra_env = env
        self.status: TaskStatus = TaskStatus.QUEUED
        self.logs: str = ""
        self.elapsed: float = 0.0
        self.created_at: float = time.time()
        self.started_at: float | None = None
        self.finished_at: float | None = None


_task_registry: dict[str, _CITask] = {}
_registry_lock = threading.Lock()
_job_semaphore = threading.Semaphore(_MAX_JOBS)


def _run_task_in_background(task: _CITask) -> None:
    """Worker executed in a daemon thread for async /ci/run tasks."""
    with _job_semaphore:
        with _registry_lock:
            task.status = TaskStatus.RUNNING
            task.started_at = time.time()

        t0 = time.monotonic()
        cmd = [*_PYTEST_CMD, task.test_path, "--tb=short", "-q"]
        run_env = {**os.environ, **task.extra_env}

        logger.info(
            "[DangerRoomService:service] task=%s branch=%s cmd=%s",
            task.task_id,
            task.branch,
            " ".join(cmd),
        )

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                cwd=_DANGER_ROOM_ROOT,
                env=run_env,
                timeout=300,
            )
            elapsed = time.monotonic() - t0
            raw = (proc.stdout + "\n" + proc.stderr).strip()
            logs = raw[-4000:] if len(raw) > 4000 else raw
            new_status = TaskStatus.PASSED if proc.returncode == 0 else TaskStatus.FAILED
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - t0
            logs = "ERROR: pytest subprocess timed out after 300 s."
            new_status = TaskStatus.TIMEOUT
            logger.error("[DangerRoomService] task=%s timed out", task.task_id)
        except Exception as exc:
            elapsed = time.monotonic() - t0
            logs = f"ERROR: subprocess launch failed — {exc}"
            new_status = TaskStatus.ERROR
            logger.error("[DangerRoomService] task=%s error: %s", task.task_id, exc)

        with _registry_lock:
            task.status = new_status
            task.logs = logs
            task.elapsed = elapsed
            task.finished_at = time.time()


# ── FastAPI app ───────────────────────────────────────────────────────────────
try:
    from fastapi import Depends, FastAPI, HTTPException, Security
    from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
    from pydantic import BaseModel

    app = FastAPI(
        title="TooLoo Danger Room Service",
        description=(
            "CI validation service (OE-3 Wave 9). "
            "Supports local synchronous mode and service async-task mode."
        ),
        version="2.0.0",
    )

    # ── Auth dependency (service mode only) ───────────────────────────────────

    _bearer_scheme = HTTPBearer(auto_error=False)

    async def _check_auth(
        creds: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
        x_key: str | None = None,
    ) -> None:
        """Validate API key when DANGER_ROOM_API_KEY is set."""
        if _DANGER_ROOM_MODE != "service" or _DANGER_ROOM_API_KEY is None:
            return  # Auth disabled in local mode / when no key configured
        provided = (creds.credentials if creds else None) or x_key
        if provided != _DANGER_ROOM_API_KEY:
            raise HTTPException(status_code=401, detail="Invalid or missing Danger Room API key.")

    # ── Pydantic schemas ──────────────────────────────────────────────────────

    class ValidateRequest(BaseModel):
        branch: str
        test_path: str | None = None
        env: dict[str, str] | None = None

    class ValidateResponse(BaseModel):
        passed: bool
        logs: str
        branch: str
        elapsed: float

    class CIRunRequest(BaseModel):
        """Payload for POST /ci/run (service mode — async)."""

        branch: str
        test_path: str | None = None
        env: dict[str, str] | None = None

    class CIRunResponse(BaseModel):
        """Immediate response from POST /ci/run."""

        task_id: str
        status: str
        message: str

    class CIStatusResponse(BaseModel):
        """Full task record returned by GET /ci/status/{task_id}."""

        task_id: str
        branch: str
        status: str
        passed: bool | None
        logs: str
        elapsed: float
        created_at: float
        started_at: float | None
        finished_at: float | None

    # ── Endpoints ─────────────────────────────────────────────────────────────

    @app.get("/health", summary="Liveness probe")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "mode": _DANGER_ROOM_MODE,
            "pytest_cmd": " ".join(_PYTEST_CMD),
            "root": os.path.abspath(_DANGER_ROOM_ROOT),
            "active_jobs": sum(
                1 for t in _task_registry.values() if t.status == TaskStatus.RUNNING
            ),
        }

    @app.post("/validate", response_model=ValidateResponse, summary="Run test suite (sync)")
    async def validate(req: ValidateRequest, _: None = Depends(_check_auth)) -> ValidateResponse:
        """
        Synchronous pytest run — blocks until completion.
        Supported in both local and service modes.
        """
        t0 = time.monotonic()
        test_path = req.test_path or "."
        cmd = [*_PYTEST_CMD, test_path, "--tb=short", "-q"]
        run_env = {**os.environ, **(req.env or {})}

        logger.info(
            "[DangerRoomService] branch=%s cmd=%s cwd=%s",
            req.branch,
            " ".join(cmd),
            _DANGER_ROOM_ROOT,
        )

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                cwd=_DANGER_ROOM_ROOT,
                env=run_env,
                timeout=300,
            )
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - t0
            return ValidateResponse(
                passed=False,
                logs="ERROR: timed out after 300 s.",
                branch=req.branch,
                elapsed=elapsed,
            )
        except Exception as exc:
            elapsed = time.monotonic() - t0
            return ValidateResponse(
                passed=False, logs=f"ERROR: {exc}", branch=req.branch, elapsed=elapsed
            )

        elapsed = time.monotonic() - t0
        raw = (proc.stdout + "\n" + proc.stderr).strip()
        logs = raw[-4000:] if len(raw) > 4000 else raw
        return ValidateResponse(
            passed=proc.returncode == 0, logs=logs, branch=req.branch, elapsed=elapsed
        )

    # OE-3 (Wave 9): Async service-mode endpoints ---------------------------------

    @app.post(
        "/ci/run",
        response_model=CIRunResponse,
        summary="Enqueue CI task (service mode — async)",
    )
    async def ci_run(req: CIRunRequest, _: None = Depends(_check_auth)) -> CIRunResponse:
        """
        Enqueue a CI run and return a ``task_id`` immediately.

        The actual pytest execution runs in a background daemon thread.
        Poll ``GET /ci/status/{task_id}`` to retrieve results.

        Raises HTTP 503 when the job queue is full (all semaphore slots taken).
        """
        # Reject if at capacity (non-blocking check)
        active = sum(1 for t in _task_registry.values() if t.status == TaskStatus.RUNNING)
        if active >= _MAX_JOBS:
            raise HTTPException(
                status_code=503,
                detail=f"Danger Room job queue full ({_MAX_JOBS} concurrent jobs max). Retry later.",
            )

        task_id = str(uuid.uuid4())
        task = _CITask(
            task_id=task_id,
            branch=req.branch,
            test_path=req.test_path or ".",
            env=req.env or {},
        )
        with _registry_lock:
            _task_registry[task_id] = task

        # Fire-and-forget — daemon thread so it doesn't block server shutdown
        t = threading.Thread(target=_run_task_in_background, args=(task,), daemon=True)
        t.start()

        logger.info("[DangerRoomService] Enqueued CI task=%s branch=%s", task_id, req.branch)
        return CIRunResponse(
            task_id=task_id,
            status=TaskStatus.QUEUED,
            message=f"CI task {task_id} queued. Poll /ci/status/{task_id} for results.",
        )

    @app.get(
        "/ci/status/{task_id}",
        response_model=CIStatusResponse,
        summary="Poll CI task status (service mode)",
    )
    async def ci_status(task_id: str, _: None = Depends(_check_auth)) -> CIStatusResponse:
        """
        Return the current status and (when complete) full logs for a CI task.

        ``passed`` is ``null`` while the task is still running.
        """
        with _registry_lock:
            task = _task_registry.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id!r} not found.")

        terminal_statuses = {
            TaskStatus.PASSED,
            TaskStatus.FAILED,
            TaskStatus.ERROR,
            TaskStatus.TIMEOUT,
        }
        passed: bool | None = (
            task.status == TaskStatus.PASSED if task.status in terminal_statuses else None
        )

        return CIStatusResponse(
            task_id=task.task_id,
            branch=task.branch,
            status=task.status,
            passed=passed,
            logs=task.logs,
            elapsed=task.elapsed,
            created_at=task.created_at,
            started_at=task.started_at,
            finished_at=task.finished_at,
        )

    @app.get("/ci/tasks", summary="List all CI tasks (service mode)")
    async def ci_tasks(_: None = Depends(_check_auth)) -> dict[str, Any]:
        """Return a summary of all known tasks (most recent 100)."""
        with _registry_lock:
            tasks = list(_task_registry.values())
        tasks.sort(key=lambda t: t.created_at, reverse=True)
        return {
            "total": len(tasks),
            "tasks": [
                {
                    "task_id": t.task_id,
                    "branch": t.branch,
                    "status": t.status,
                    "elapsed": t.elapsed,
                    "created_at": t.created_at,
                }
                for t in tasks[:100]
            ],
        }

except ImportError:
    app = None  # type: ignore[assignment]
    logger.warning("[DangerRoomService] FastAPI not installed. Run: pip install fastapi uvicorn")

# ── __main__ entry point ──────────────────────────────────────────────────────

if __name__ == "__main__":
    if app is None:
        raise SystemExit(
            "FastAPI is required to run the Danger Room service. "
            "Install it with: pip install fastapi uvicorn"
        )

    import uvicorn  # type: ignore[import]

    _port = int(os.environ.get("DANGER_ROOM_PORT", "7771"))
    _host = os.environ.get("DANGER_ROOM_HOST", "127.0.0.1")

    mode_label = (
        f"SERVICE (auth={'enabled' if _DANGER_ROOM_API_KEY else 'disabled'})"
        if _DANGER_ROOM_MODE == "service"
        else "LOCAL"
    )

    print(
        f"\n🏟️  TooLoo Danger Room Service starting\n"
        f"   Mode       : {mode_label}\n"
        f"   Listening  : http://{_host}:{_port}\n"
        f"   Test root  : {os.path.abspath(_DANGER_ROOM_ROOT)}\n"
        f"   Pytest cmd : {' '.join(_PYTEST_CMD)}\n"
        f"   Max jobs   : {_MAX_JOBS}\n"
    )

    uvicorn.run(app, host=_host, port=_port, log_level="info")
