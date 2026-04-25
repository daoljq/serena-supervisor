from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import subprocess
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import mcp.types as types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .models import WorkerRecord, utcnow
from .path_utils import canonical_root_string, project_key_for_root, project_name_for_root
from .settings import SerenaSupervisorSettings


logger = logging.getLogger(__name__)


try:  # pragma: no cover - Windows-only branch
    import win32api
    import win32con
    import win32job
except ImportError:  # pragma: no cover
    win32api = None
    win32con = None
    win32job = None


class WorkerPoolError(RuntimeError):
    pass


class DownstreamSessionConnection:
    def __init__(self, worker: WorkerRecord, settings: SerenaSupervisorSettings) -> None:
        self.worker = worker
        self.settings = settings
        self.downstream_session_id: str | None = None
        self._session: ClientSession | None = None
        self._owner_task: asyncio.Task[None] | None = None
        self._ready_event = asyncio.Event()
        self._closed_event = asyncio.Event()
        self._startup_error: Exception | None = None
        self._pending_request_map: dict[str, int] = {}
        self._pending_lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(settings.max_inflight_per_session)

    @property
    def session(self) -> ClientSession:
        if self._session is None:
            raise RuntimeError("Downstream session is not initialized")
        return self._session

    async def open(self) -> None:
        try:
            self._owner_task = asyncio.create_task(self._run(), name=f"serena-downstream-{self.worker.project_key}")
            await self._ready_event.wait()
        except BaseException:
            self._closed_event.set()
            if self._owner_task is not None:
                self._owner_task.cancel()
                with contextlib.suppress(Exception):
                    await self._owner_task
            raise
        if self._startup_error is not None:
            with contextlib.suppress(Exception):
                if self._owner_task is not None:
                    await self._owner_task
            raise self._startup_error

    async def _run(self) -> None:
        exit_stack = AsyncExitStack()
        opened = False
        try:
            read_stream, write_stream, get_session_id = await exit_stack.enter_async_context(
                streamable_http_client(self.worker.base_url)
            )
            self._session = await exit_stack.enter_async_context(ClientSession(read_stream, write_stream))
            await self._session.initialize()
            self.downstream_session_id = get_session_id()
            self.worker.active_session_count += 1
            self.worker.touch()
            opened = True
            logger.info(
                "Opened downstream session %s for worker %s",
                self.downstream_session_id,
                self.worker.project_key,
            )
        except Exception as exc:
            self._startup_error = exc
        finally:
            self._ready_event.set()

        if self._startup_error is None:
            await self._closed_event.wait()

        with contextlib.suppress(Exception):
            await exit_stack.aclose()

        if opened and self.worker.active_session_count > 0:
            self.worker.active_session_count -= 1
        self.worker.touch()
        self._pending_request_map.clear()
        self._session = None
        self._owner_task = None

    async def close(self) -> None:
        self._closed_event.set()
        if self._owner_task is not None:
            with contextlib.suppress(Exception):
                await self._owner_task

    async def cancel_request(self, upstream_request_id: str, reason: str | None = None) -> None:
        async with self._pending_lock:
            downstream_request_id = self._pending_request_map.get(upstream_request_id)
        if downstream_request_id is None:
            return
        notification = types.CancelledNotification(
            params=types.CancelledNotificationParams(requestId=downstream_request_id, reason=reason)
        )
        self.session.send_notification(notification)

    async def call_tool(self, tool_name: str, arguments: dict[str, Any], upstream_request_id: str) -> types.CallToolResult:
        await self._semaphore.acquire()
        downstream_request_id = self.session._request_id  # noqa: SLF001 - SDK does not expose this publicly.
        async with self._pending_lock:
            self._pending_request_map[upstream_request_id] = downstream_request_id
        self.worker.inflight_request_count += 1
        self.worker.touch()
        try:
            request = types.CallToolRequest(
                params=types.CallToolRequestParams(name=tool_name, arguments=arguments)
            )
            return await self.session.send_request(
                request,
                types.CallToolResult,
                request_read_timeout_seconds=timedelta(seconds=self.settings.request_timeout_sec),
            )
        finally:
            async with self._pending_lock:
                self._pending_request_map.pop(upstream_request_id, None)
            if self.worker.inflight_request_count > 0:
                self.worker.inflight_request_count -= 1
            self.worker.touch()
            self._semaphore.release()


class WorkerPool:
    def __init__(self, settings: SerenaSupervisorSettings) -> None:
        self.settings = settings
        self._workers: dict[str, WorkerRecord] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._job = self._create_job_object()

    def _create_job_object(self):  # pragma: no cover - exercised indirectly on Windows
        if not self.settings.is_windows or win32job is None:
            return None
        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        return job

    def _assign_to_job(self, pid: int) -> None:  # pragma: no cover - Windows-only
        if self._job is None or win32api is None or win32con is None or win32job is None:
            return
        try:
            handle = win32api.OpenProcess(win32con.PROCESS_ALL_ACCESS, False, pid)
            win32job.AssignProcessToJobObject(self._job, handle)
        except Exception:
            logger.exception("Failed to assign process %s to Windows job object", pid)

    def _allocate_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((self.settings.worker_host, 0))
            sock.listen(1)
            return int(sock.getsockname()[1])

    def _log_paths(self, project_key: str) -> tuple[Path, Path]:
        stdout_path = self.settings.log_dir / f"{project_key}.stdout.log"
        stderr_path = self.settings.log_dir / f"{project_key}.stderr.log"
        return stdout_path, stderr_path

    async def _spawn_worker(self, project_root: Path | None) -> WorkerRecord:
        port = self._allocate_port()
        project_name = "catalog-bootstrap" if project_root is None else project_name_for_root(project_root)
        project_key = project_key_for_root(project_root) if project_root is not None else f"bootstrap-{port}"
        stdout_path: Path | None = None
        stderr_path: Path | None = None
        stdout_handle = None
        stderr_handle = None
        stdout_target = None
        stderr_target = None
        if self.settings.worker_log_output == "file":
            stdout_path, stderr_path = self._log_paths(project_key)
            stdout_handle = stdout_path.open("ab")
            stderr_handle = stderr_path.open("ab")
            stdout_target = stdout_handle
            stderr_target = stderr_handle
        cmd = self.settings.build_serena_command(port=port, project_path=project_root)
        creationflags = 0
        if self.settings.is_windows and self.settings.worker_log_output == "file":
            creationflags = subprocess.CREATE_NO_WINDOW
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=stdout_target,
            stderr=stderr_target,
            creationflags=creationflags,
        )
        self._assign_to_job(process.pid)
        worker = WorkerRecord(
            project_key=project_key,
            project_name=project_name,
            project_path=str(project_root) if project_root is not None else "",
            canonical_root_path=canonical_root_string(project_root) if project_root is not None else "",
            pid=process.pid,
            port=port,
            base_url=self.settings.worker_url(port),
            process=process,
            stdout_log_path=stdout_path,
            stderr_log_path=stderr_path,
            stdout_handle=stdout_handle,
            stderr_handle=stderr_handle,
        )
        logger.info(
            "Starting Serena worker for project_key=%s project_root=%s pid=%s port=%s",
            project_key,
            project_root,
            process.pid,
            port,
        )
        try:
            await self._wait_until_ready(worker)
        except Exception:
            logger.exception("Worker %s failed during startup readiness", project_key)
            with contextlib.suppress(Exception):
                await self._stop_worker_record(worker, force=True)
            raise
        worker.status = "healthy"
        worker.touch()
        return worker

    async def _wait_until_ready(self, worker: WorkerRecord) -> None:
        started_at = anyio.current_time()
        deadline = anyio.current_time() + self.settings.startup_timeout_sec
        last_error: str | None = None
        client = httpx.AsyncClient(timeout=2.0)
        while anyio.current_time() < deadline:
            if worker.process.returncode is not None:
                await client.aclose()
                raise WorkerPoolError(f"Serena worker exited early with code {worker.process.returncode}")
            try:
                response = await client.options(worker.base_url)
                if response.status_code in {200, 400, 404, 405, 406}:
                    elapsed = anyio.current_time() - started_at
                    logger.info(
                        "Worker %s is HTTP-ready on %s after %.1fs",
                        worker.project_key,
                        worker.base_url,
                        elapsed,
                    )
                    await client.aclose()
                    return
                last_error = f"unexpected readiness status {response.status_code}"
                await asyncio.sleep(0.5)
            except BaseException as exc:  # pragma: no cover - exercised in integration flow
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    await client.aclose()
                    raise
                last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(0.5)
        await client.aclose()
        raise WorkerPoolError(
            f"Timed out waiting for worker readiness after {self.settings.startup_timeout_sec}s: {last_error or 'no probe response'}"
        )

    async def bootstrap_serena_tools(self) -> list[types.Tool]:
        logger.info("Bootstrapping Serena tool catalog from temporary worker")
        worker = await self._spawn_worker(project_root=None)
        try:
            connection = DownstreamSessionConnection(worker, self.settings)
            await connection.open()
            tools = await connection.session.list_tools()
            await connection.close()
            return list(tools.tools)
        finally:
            await self._stop_worker_record(worker, force=True)

    async def ensure_worker(self, project_root: Path) -> WorkerRecord:
        project_key = project_key_for_root(project_root)
        lock = self._locks.setdefault(project_key, asyncio.Lock())
        async with lock:
            worker = self._workers.get(project_key)
            if worker is not None and worker.process.returncode is None and worker.status == "healthy":
                worker.touch()
                return worker
            if worker is not None:
                await self._stop_worker_record(worker, force=True)
            if len(self._workers) >= self.settings.max_workers:
                await self.reap_idle_workers()
            if len(self._workers) >= self.settings.max_workers:
                raise WorkerPoolError("Worker limit reached and no idle worker could be reaped")
            worker = await self._spawn_worker(project_root=project_root)
            self._workers[project_key] = worker
            logger.info("Started worker %s for %s", worker.pid, project_root)
            return worker

    async def create_downstream_session(self, worker: WorkerRecord) -> DownstreamSessionConnection:
        if worker.active_session_count >= self.settings.max_sessions_per_worker:
            raise WorkerPoolError("Worker session limit reached")
        deadline = anyio.current_time() + min(15, self.settings.startup_timeout_sec)
        last_error: str | None = None
        while anyio.current_time() < deadline:
            if worker.process.returncode is not None:
                raise WorkerPoolError(f"Serena worker exited before session creation with code {worker.process.returncode}")
            connection = DownstreamSessionConnection(worker, self.settings)
            try:
                await connection.open()
                return connection
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(0.5)
        raise WorkerPoolError(f"Timed out creating downstream session for {worker.project_key}: {last_error or 'unknown error'}")

    async def mark_unhealthy(self, project_key: str) -> None:
        worker = self._workers.get(project_key)
        if worker is not None:
            worker.status = "unhealthy"
            worker.touch()

    async def stop_worker(self, project_key: str, force: bool = False) -> None:
        worker = self._workers.get(project_key)
        if worker is None:
            return
        await self._stop_worker_record(worker, force=force)
        self._workers.pop(project_key, None)

    async def _stop_worker_record(self, worker: WorkerRecord, force: bool) -> None:
        logger.info("Stopping worker %s for project %s", worker.pid, worker.project_key)
        worker.status = "stopping"
        if worker.process.returncode is None:
            if self.settings.is_windows:
                cmd = ["taskkill", "/PID", str(worker.pid), "/T", "/F" if force else ""]
                cmd = [arg for arg in cmd if arg]
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
            else:  # pragma: no cover
                worker.process.terminate()
                try:
                    await asyncio.wait_for(worker.process.wait(), timeout=self.settings.shutdown_grace_period_sec)
                except TimeoutError:
                    worker.process.kill()
                    await worker.process.wait()
        worker.status = "stopped"
        worker.touch()
        if worker.stdout_handle is not None:
            with contextlib.suppress(Exception):
                worker.stdout_handle.close()
        if worker.stderr_handle is not None:
            with contextlib.suppress(Exception):
                worker.stderr_handle.close()

    async def list_workers(self) -> list[dict[str, Any]]:
        return [worker.as_dict() for worker in self._workers.values()]

    async def reap_idle_workers(self) -> list[str]:
        cutoff = utcnow().timestamp() - self.settings.worker_idle_timeout_sec
        closed: list[str] = []
        for worker in list(self._workers.values()):
            last_used = worker.last_used_at.timestamp()
            if worker.active_session_count == 0 and worker.inflight_request_count == 0 and last_used < cutoff:
                await self.stop_worker(worker.project_key, force=True)
                closed.append(worker.project_key)
        return closed

    async def shutdown_all(self) -> None:
        for worker in list(self._workers.values()):
            await self._stop_worker_record(worker, force=True)
        self._workers.clear()

    def get_worker(self, project_key: str) -> WorkerRecord | None:
        return self._workers.get(project_key)
