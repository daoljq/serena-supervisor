from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from .models import SessionBinding, WorkerRecord, utcnow


logger = logging.getLogger(__name__)


class SessionStore:
    def __init__(self) -> None:
        self._bindings: dict[str, SessionBinding] = {}
        self._lock = asyncio.Lock()

    def _extract_upstream_session_id(self, request_obj: Any | None) -> str | None:
        if request_obj is None:
            return None
        headers = getattr(request_obj, "headers", None)
        if headers is None:
            return None
        upstream_session_id = headers.get("mcp-session-id")
        return str(upstream_session_id) if upstream_session_id else None

    def _session_key(self, session_obj: Any, request_obj: Any | None = None) -> str:
        upstream_session_id = self._extract_upstream_session_id(request_obj)
        if upstream_session_id is not None:
            return f"session-{upstream_session_id}"
        return f"session-{id(session_obj)}"

    async def get_or_create(self, session_obj: Any, request_obj: Any | None = None) -> SessionBinding:
        session_key = self._session_key(session_obj, request_obj)
        upstream_session_id = self._extract_upstream_session_id(request_obj)
        async with self._lock:
            binding = self._bindings.get(session_key)
            if binding is None:
                binding = SessionBinding(session_key=session_key, upstream_session_id=upstream_session_id)
                self._bindings[session_key] = binding
            elif upstream_session_id is not None:
                binding.upstream_session_id = upstream_session_id
            binding.touch()
            return binding

    async def bind(self, binding: SessionBinding, worker: WorkerRecord, connection: Any, project_name: str) -> SessionBinding:
        async with self._lock:
            binding.connection = connection
            binding.status = "bound"
            binding.bound_project_key = worker.project_key
            binding.bound_worker_id = worker.project_key
            binding.bound_project_path = worker.project_path
            binding.canonical_root_path = worker.canonical_root_path
            binding.project_name = project_name
            binding.downstream_session_id = connection.downstream_session_id
            binding.pending_rebind = False
            binding.touch()
            return binding

    async def clear_binding(self, binding: SessionBinding, reason: str) -> None:
        logger.info("Clearing session binding %s: %s", binding.session_key, reason)
        async with self._lock:
            binding.status = "unbound"
            binding.upstream_session_id = None
            binding.bound_project_key = None
            binding.bound_worker_id = None
            binding.bound_project_path = None
            binding.canonical_root_path = None
            binding.project_name = None
            binding.downstream_session_id = None
            binding.pending_rebind = False
            binding.connection = None
            binding.touch()

    async def close_binding(self, binding: SessionBinding, reason: str) -> None:
        connection = binding.connection
        if connection is not None:
            try:
                await connection.close()
            except Exception:
                logger.exception("Failed to close downstream session for %s", binding.session_key)
        await self.clear_binding(binding, reason)

    async def register_request(self, binding: SessionBinding, request_id: str, task: asyncio.Task[Any]) -> None:
        async with self._lock:
            binding.active_request_tasks[request_id] = task
            binding.inflight_request_count += 1
            binding.touch()

    async def finish_request(self, binding: SessionBinding, request_id: str) -> None:
        async with self._lock:
            binding.active_request_tasks.pop(request_id, None)
            if binding.inflight_request_count > 0:
                binding.inflight_request_count -= 1
            binding.touch()

    async def cancel_request(self, binding: SessionBinding, request_id: str, reason: str | None = None) -> None:
        task = binding.active_request_tasks.get(request_id)
        if binding.connection is not None:
            try:
                await binding.connection.cancel_request(request_id, reason=reason)
            except Exception:
                logger.exception("Failed to forward cancellation for %s", request_id)
        if task is not None:
            task.cancel()

    async def close_idle(self, idle_timeout_sec: int) -> list[str]:
        cutoff = utcnow() - timedelta(seconds=idle_timeout_sec)
        stale = [
            (session_key, binding)
            for session_key, binding in self._bindings.items()
            if binding.last_activity_at < cutoff and binding.inflight_request_count == 0
        ]
        closed: list[str] = []
        for session_key, binding in stale:
            await self.close_binding(binding, reason="idle-timeout")
            async with self._lock:
                self._bindings.pop(session_key, None)
            closed.append(binding.session_key)
        return closed

    async def close_all(self) -> None:
        for binding in list(self._bindings.values()):
            await self.close_binding(binding, reason="supervisor-shutdown")
        async with self._lock:
            self._bindings.clear()

    async def close_project_bindings(self, project_key: str, reason: str) -> list[str]:
        matches = [binding for binding in self._bindings.values() if binding.bound_project_key == project_key]
        closed: list[str] = []
        for binding in matches:
            await self.close_binding(binding, reason=reason)
            closed.append(binding.session_key)
        return closed

    async def close_upstream_session(self, upstream_session_id: str, reason: str) -> bool:
        session_key = f"session-{upstream_session_id}"
        async with self._lock:
            binding = self._bindings.get(session_key)
        if binding is None:
            return False
        await self.close_binding(binding, reason=reason)
        async with self._lock:
            self._bindings.pop(session_key, None)
        return True

    async def list_bindings(self) -> list[dict[str, Any]]:
        async with self._lock:
            return [binding.as_dict() for binding in self._bindings.values()]

    def bindings_for_project(self, project_key: str) -> list[SessionBinding]:
        return [binding for binding in self._bindings.values() if binding.bound_project_key == project_key]

    def iter_bindings(self) -> Iterable[SessionBinding]:
        return list(self._bindings.values())
