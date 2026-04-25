from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import mcp.types as types
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from .models import SessionBinding
from .path_utils import project_key_for_root, project_name_for_root, resolve_project_root
from .runtime_manager import SerenaRuntimeManager
from .session_store import SessionStore
from .settings import SerenaSupervisorSettings
from .tool_catalog import ToolCatalog
from .worker_pool import WorkerPool, WorkerPoolError


logger = logging.getLogger(__name__)


class SupervisorService:
    def __init__(
        self,
        settings: SerenaSupervisorSettings,
        tool_catalog: ToolCatalog | None = None,
        worker_pool: WorkerPool | None = None,
        session_store: SessionStore | None = None,
        runtime_manager: SerenaRuntimeManager | None = None,
    ) -> None:
        self.settings = settings
        self.tool_catalog = tool_catalog or ToolCatalog()
        self.worker_pool = worker_pool or WorkerPool(settings)
        self.session_store = session_store or SessionStore()
        self.runtime_manager = runtime_manager or SerenaRuntimeManager(settings)
        self.project_aliases: dict[str, str] = {}
        self._cleanup_task: asyncio.Task[Any] | None = None
        self._shutdown_callback: Callable[[], None] | None = None
        self.server = self._build_mcp_server()

    def set_shutdown_callback(self, callback: Callable[[], None]) -> None:
        self._shutdown_callback = callback

    async def startup(self) -> None:
        self.settings.ensure_directories()
        await self.runtime_manager.ensure_runtime()
        self._write_runtime_file()
        serena_tools = await self.worker_pool.bootstrap_serena_tools()
        self.tool_catalog.refresh_serena_tools(serena_tools)
        self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name="serena-supervisor-cleanup")

    async def shutdown(self) -> None:
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._cleanup_task
            self._cleanup_task = None
        await self.session_store.close_all()
        await self.worker_pool.shutdown_all()
        self._remove_runtime_file()

    async def status_snapshot(self) -> dict[str, Any]:
        return {
            "service": "serena-supervisor",
            "host": self.settings.host,
            "port": self.settings.port,
            "runtime": self.runtime_manager.status(),
            "workers": await self.worker_pool.list_workers(),
            "sessions": await self.session_store.list_bindings(),
        }

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(max(5, min(self.settings.healthcheck_interval_sec, self.settings.worker_idle_timeout_sec)))
            await self.session_store.close_idle(self.settings.session_idle_timeout_sec)
            await self.worker_pool.reap_idle_workers()

    async def _binding_for_request(self) -> SessionBinding:
        session = self.server.request_context.session
        request = self.server.request_context.request
        return await self.session_store.get_or_create(session, request)

    def _build_mcp_server(self) -> Server[Any, Any]:
        server = Server("serena_supervisor", version="0.1.0", instructions="Route Serena tools per project.")

        @server.list_tools()
        async def list_tools(_: types.ListToolsRequest | None = None):
            return self.tool_catalog.all_tools()

        @server.call_tool()
        async def call_tool(tool_name: str, arguments: dict[str, Any]):
            if tool_name in self.tool_catalog.management_names:
                return await self._call_management_tool(tool_name, arguments)
            return await self._proxy_serena_tool(tool_name, arguments)

        async def handle_cancel(notification: types.CancelledNotification) -> None:
            binding = await self._binding_for_request()
            request_id = str(notification.params.requestId)
            await self.session_store.cancel_request(binding, request_id, notification.params.reason)

        server.notification_handlers[types.CancelledNotification] = handle_cancel
        return server

    async def _call_management_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any] | types.CallToolResult:
        binding = await self._binding_for_request()
        binding.touch()
        if tool_name == "activate_project":
            return await self.activate_project(binding, arguments)
        if tool_name == "current_project":
            return binding.as_dict()
        if tool_name == "list_active_projects":
            return {"workers": await self.worker_pool.list_workers()}
        if tool_name == "session_status":
            return binding.as_dict()
        if tool_name == "shutdown_project":
            return await self.shutdown_project(arguments)
        raise RuntimeError(f"Unsupported management tool: {tool_name}")

    async def _proxy_serena_tool(self, tool_name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        binding = await self._binding_for_request()
        request_id = str(self.server.request_context.request_id)
        if binding.bound_project_key is None or binding.connection is None:
            return self._error_result("No project is active for this session. Call activate_project first.")

        worker = self.worker_pool.get_worker(binding.bound_project_key)
        if worker is None or worker.status != "healthy":
            return self._error_result("The bound Serena worker is unavailable. Re-activate the project and retry.")

        current_task = asyncio.current_task()
        assert current_task is not None
        await self.session_store.register_request(binding, request_id, current_task)
        try:
            return await binding.connection.call_tool(tool_name, arguments or {}, upstream_request_id=request_id)
        except asyncio.CancelledError:
            return self._error_result(f"Request {request_id} was cancelled.")
        except Exception as exc:
            logger.exception("Failed to proxy tool %s", tool_name)
            await self.worker_pool.mark_unhealthy(binding.bound_project_key)
            return self._error_result(str(exc))
        finally:
            await self.session_store.finish_request(binding, request_id)

    async def activate_project(self, binding: SessionBinding, arguments: dict[str, Any]) -> dict[str, Any]:
        project_root = resolve_project_root(arguments["project_path"])
        project_key = project_key_for_root(project_root)
        project_name = arguments.get("project_name") or project_name_for_root(project_root)
        force_rebind = bool(arguments.get("force_rebind", False))

        if binding.bound_project_key == project_key and not force_rebind and binding.connection is not None:
            return {
                "status": "already-bound",
                "session": binding.as_dict(),
                "worker": self.worker_pool.get_worker(project_key).as_dict() if self.worker_pool.get_worker(project_key) else None,
            }

        if (
            binding.bound_project_key is not None
            and binding.bound_project_key != project_key
            and binding.inflight_request_count > 0
            and self.settings.rebind_policy == "reject_if_inflight"
        ):
            raise RuntimeError("This session still has in-flight requests. Wait for them to finish before switching projects.")

        if binding.connection is not None:
            await self.session_store.close_binding(binding, reason="rebind")

        worker = await self.worker_pool.ensure_worker(project_root)
        connection = await self.worker_pool.create_downstream_session(worker)
        try:
            await self._activate_downstream_project_session(connection, project_root, project_name)
        except Exception:
            with contextlib.suppress(Exception):
                await connection.close()
            raise
        self.project_aliases[project_name] = project_key
        await self.session_store.bind(binding, worker, connection, project_name=project_name)
        return {
            "status": "bound",
            "project_name": project_name,
            "project_key": project_key,
            "session": binding.as_dict(),
            "worker": worker.as_dict(),
        }

    async def shutdown_project(self, arguments: dict[str, Any]) -> dict[str, Any]:
        project_root = resolve_project_root(arguments["project_path"])
        project_key = project_key_for_root(project_root)
        force = bool(arguments.get("force", False))
        worker = self.worker_pool.get_worker(project_key)
        if worker is None:
            return {"status": "not-found", "project_key": project_key}

        if not force:
            active_bindings = [binding for binding in self.session_store.bindings_for_project(project_key) if binding.connection is not None]
            if active_bindings:
                raise RuntimeError("Project still has active bound sessions. Use force=true to close them first.")

        closed_sessions = await self.session_store.close_project_bindings(project_key, reason="shutdown-project")
        await self.worker_pool.stop_worker(project_key, force=True)
        return {
            "status": "stopped",
            "project_key": project_key,
            "closed_sessions": closed_sessions,
        }

    async def handle_upstream_session_terminated(self, upstream_session_id: str) -> bool:
        return await self.session_store.close_upstream_session(
            upstream_session_id,
            reason="upstream-session-terminated",
        )

    async def _activate_downstream_project_session(self, connection: Any, project_root: Path, project_name: str) -> None:
        result = await connection.call_tool(
            "activate_project",
            {"project": str(project_root)},
            upstream_request_id=f"bind-{uuid4().hex}",
        )
        if result.isError:
            raise WorkerPoolError(
                "Downstream Serena activate_project failed: "
                f"{self._extract_text_content(result) or str(project_root)}"
            )

    def _extract_text_content(self, result: types.CallToolResult) -> str:
        parts = [item.text for item in result.content if hasattr(item, "text")]
        return "\n".join(part for part in parts if part).strip()

    def _error_result(self, message: str) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=message)],
            isError=True,
        )

    def _write_runtime_file(self) -> None:
        runtime_path = self.settings.run_dir / "serena-supervisor.json"
        runtime_path.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "host": self.settings.host,
                    "port": self.settings.port,
                    "mcp_url": f"http://{self.settings.host}:{self.settings.port}/mcp/",
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def _remove_runtime_file(self) -> None:
        runtime_path = self.settings.run_dir / "serena-supervisor.json"
        with contextlib.suppress(FileNotFoundError):
            runtime_path.unlink()

    def request_shutdown(self) -> None:
        if self._shutdown_callback is not None:
            self._shutdown_callback()


def build_app(
    settings: SerenaSupervisorSettings | None = None,
    service: SupervisorService | None = None,
) -> Starlette:
    settings = settings or SerenaSupervisorSettings()
    service = service or SupervisorService(settings=settings)
    manager = StreamableHTTPSessionManager(
        service.server,
        session_idle_timeout=settings.session_idle_timeout_sec,
    )

    async def health_endpoint(_request):
        return JSONResponse({"status": "ok", "service": "serena-supervisor"})

    async def status_endpoint(_request):
        return JSONResponse(await service.status_snapshot())

    async def shutdown_endpoint(_request):
        service.request_shutdown()
        return JSONResponse({"status": "shutting-down"})

    def scope_header(scope, header_name: str) -> str | None:
        header_name_bytes = header_name.lower().encode("latin-1")
        for key, value in scope.get("headers", []):
            if key.lower() == header_name_bytes:
                return value.decode("latin-1")
        return None

    async def mcp_asgi(scope, receive, send):
        upstream_session_id = scope_header(scope, "mcp-session-id")
        await manager.handle_request(scope, receive, send)
        if not upstream_session_id:
            return
        transport = manager._server_instances.get(upstream_session_id)  # noqa: SLF001 - upstream SDK lacks a hook here
        if transport is None or not transport.is_terminated:
            return
        manager._server_instances.pop(upstream_session_id, None)  # noqa: SLF001 - remove terminated upstream transport
        await service.handle_upstream_session_terminated(upstream_session_id)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        await service.startup()
        async with manager.run():
            try:
                yield
            finally:
                await service.shutdown()

    app = Starlette(
        debug=False,
        routes=[
            Route("/health", health_endpoint, methods=["GET"]),
            Route("/__supervisor/status", status_endpoint, methods=["GET"]),
            Route("/__supervisor/shutdown", shutdown_endpoint, methods=["POST"]),
            Mount("/mcp", app=mcp_asgi),
        ],
        lifespan=lifespan,
    )
    app.state.supervisor_service = service
    app.state.mcp_session_manager = manager
    return app
