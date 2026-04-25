from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from .port_guard import (
    can_bind_tcp,
    find_listening_pids,
    kill_process_tree,
    pid_exists,
    reclaim_tcp_port,
    wait_until_port_available,
)
from .runtime_manager import SerenaRuntimeManager
from .server import build_app
from .settings import SerenaSupervisorSettings


logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="serena-supervisor")
    subparsers = parser.add_subparsers(dest="command")

    start = subparsers.add_parser("start", aliases=["serve"], help="Run the supervisor service in the foreground.")
    _add_common_connection_args(start)
    _add_runtime_dir_arg(start)
    start.add_argument("--session-idle-timeout-sec", type=int, default=None)
    start.add_argument("--worker-idle-timeout-sec", type=int, default=None)
    start.add_argument("--healthcheck-interval-sec", type=int, default=None)
    start.add_argument("--startup-timeout-sec", type=int, default=None)
    start.add_argument("--request-timeout-sec", type=int, default=None)
    start.add_argument("--max-workers", type=int, default=None)
    start.add_argument("--max-sessions-per-worker", type=int, default=None)
    start.add_argument("--worker-log-output", choices=["console", "file"], default=None)

    stop = subparsers.add_parser("stop", help="Stop the running supervisor service.")
    _add_common_connection_args(stop)
    _add_runtime_dir_arg(stop)
    stop.add_argument("--timeout-sec", type=float, default=20.0)

    status = subparsers.add_parser("status", help="Show supervisor service status.")
    _add_common_connection_args(status)
    _add_runtime_dir_arg(status)

    ensure = subparsers.add_parser(
        "ensure-serena-runtime",
        aliases=["ensure-serena"],
        help="Download or repair the local Serena runtime if missing.",
    )
    _add_runtime_dir_arg(ensure)

    update = subparsers.add_parser(
        "update-serena-runtime",
        aliases=["update-serena"],
        help="Update the local Serena source checkout and runtime to the latest configured ref.",
    )
    _add_runtime_dir_arg(update)
    update.add_argument("--stop-if-running", action=argparse.BooleanOptionalAction, default=True)

    runtime_status = subparsers.add_parser("runtime-status", help="Print local Serena runtime status.")
    _add_runtime_dir_arg(runtime_status)

    return parser


def _add_common_connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--log-level", choices=["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"], default=None)


def _add_runtime_dir_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", default=None, help="Override the supervisor data directory.")


def _apply_data_dir(settings: SerenaSupervisorSettings, data_dir: str | None) -> None:
    if data_dir is None:
        return
    root_dir = Path(data_dir).expanduser().resolve()
    settings.root_dir = root_dir
    settings.log_dir = root_dir / "logs"
    settings.run_dir = root_dir / "run"
    settings.serena_source_dir = root_dir / "vendor" / "serena"
    settings.serena_runtime_dir = root_dir / ".serena-runtime"


def _apply_common_overrides(settings: SerenaSupervisorSettings, args: argparse.Namespace) -> None:
    if hasattr(args, "data_dir"):
        _apply_data_dir(settings, args.data_dir)
    if hasattr(args, "host") and args.host is not None:
        settings.host = args.host
    if hasattr(args, "port") and args.port is not None:
        settings.port = args.port
    if hasattr(args, "log_level") and args.log_level is not None:
        settings.log_level = args.log_level


def _apply_start_overrides(settings: SerenaSupervisorSettings, args: argparse.Namespace) -> None:
    _apply_common_overrides(settings, args)
    if getattr(args, "session_idle_timeout_sec", None) is not None:
        settings.session_idle_timeout_sec = args.session_idle_timeout_sec
    if getattr(args, "worker_idle_timeout_sec", None) is not None:
        settings.worker_idle_timeout_sec = args.worker_idle_timeout_sec
    if getattr(args, "healthcheck_interval_sec", None) is not None:
        settings.healthcheck_interval_sec = args.healthcheck_interval_sec
    if getattr(args, "startup_timeout_sec", None) is not None:
        settings.startup_timeout_sec = args.startup_timeout_sec
    if getattr(args, "request_timeout_sec", None) is not None:
        settings.request_timeout_sec = args.request_timeout_sec
    if getattr(args, "max_workers", None) is not None:
        settings.max_workers = args.max_workers
    if getattr(args, "max_sessions_per_worker", None) is not None:
        settings.max_sessions_per_worker = args.max_sessions_per_worker
    if getattr(args, "worker_log_output", None) is not None:
        settings.worker_log_output = args.worker_log_output


def _runtime_path(settings: SerenaSupervisorSettings) -> Path:
    return settings.run_dir / "serena-supervisor.json"


def _load_runtime_file(settings: SerenaSupervisorSettings) -> dict[str, Any] | None:
    runtime_path = _runtime_path(settings)
    if not runtime_path.is_file():
        return None
    try:
        return json.loads(runtime_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _resolve_control_target(settings: SerenaSupervisorSettings, args: argparse.Namespace) -> tuple[str, int, dict[str, Any] | None]:
    runtime = _load_runtime_file(settings)
    host = getattr(args, "host", None) or (runtime or {}).get("host") or settings.host
    port_value = getattr(args, "port", None)
    if port_value is None:
        port_value = (runtime or {}).get("port", settings.port)
    return str(host), int(port_value), runtime


def _fetch_service_status(host: str, port: int, timeout_sec: float = 5.0) -> dict[str, Any]:
    with httpx.Client(timeout=timeout_sec) as client:
        response = client.get(f"http://{host}:{port}/__supervisor/status")
        response.raise_for_status()
        return response.json()


def _request_shutdown(host: str, port: int, timeout_sec: float = 5.0) -> None:
    with httpx.Client(timeout=timeout_sec) as client:
        response = client.post(f"http://{host}:{port}/__supervisor/shutdown")
        response.raise_for_status()


def _command_status(settings: SerenaSupervisorSettings, args: argparse.Namespace) -> int:
    host, port, runtime = _resolve_control_target(settings, args)
    payload: dict[str, Any]
    try:
        payload = _fetch_service_status(host, port)
        payload["running"] = True
    except Exception as exc:
        payload = {
            "running": False,
            "host": host,
            "port": port,
            "runtime_file": str(_runtime_path(settings)),
            "runtime_file_present": _runtime_path(settings).is_file(),
            "runtime_pid": runtime.get("pid") if runtime else None,
            "error": str(exc),
        }
    print(json.dumps(payload, indent=2))
    return 0


def _command_stop(settings: SerenaSupervisorSettings, args: argparse.Namespace, quiet_if_not_running: bool = False) -> int:
    host, port, runtime = _resolve_control_target(settings, args)
    timeout_sec = float(getattr(args, "timeout_sec", 20.0))
    runtime_path = _runtime_path(settings)
    supervisor_pid = None
    if runtime is not None and runtime.get("pid") is not None:
        try:
            supervisor_pid = int(runtime["pid"])
        except (TypeError, ValueError):
            supervisor_pid = None

    worker_pids: list[int] = []
    try:
        status = _fetch_service_status(host, port)
        for worker in status.get("workers", []):
            pid = worker.get("pid")
            if isinstance(pid, int):
                worker_pids.append(pid)
            elif isinstance(pid, str) and pid.isdigit():
                worker_pids.append(int(pid))
    except Exception:
        status = None

    shutdown_requested = False
    try:
        _request_shutdown(host, port)
        shutdown_requested = True
    except Exception:
        if not quiet_if_not_running:
            logger.warning("Supervisor shutdown endpoint failed for %s:%s; continuing with local cleanup.", host, port)

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        pid_gone = supervisor_pid is None or not pid_exists(supervisor_pid)
        if pid_gone and can_bind_tcp(host, port):
            break
        time.sleep(0.25)

    forced_pids: list[int] = []
    if supervisor_pid is not None and pid_exists(supervisor_pid):
        kill_process_tree(supervisor_pid)
        forced_pids.append(supervisor_pid)

    if not can_bind_tcp(host, port):
        for pid in sorted(find_listening_pids(host, port)):
            kill_process_tree(pid)
            forced_pids.append(pid)
        wait_until_port_available(host, port, timeout_sec=timeout_sec)

    for worker_pid in sorted(set(worker_pids)):
        if pid_exists(worker_pid):
            kill_process_tree(worker_pid)
            forced_pids.append(worker_pid)

    if runtime_path.is_file():
        runtime_path.unlink(missing_ok=True)

    if not shutdown_requested and supervisor_pid is None and status is None and quiet_if_not_running:
        return 0

    result = {
        "status": "stopped" if can_bind_tcp(host, port) else "cleanup-required",
        "host": host,
        "port": port,
        "shutdown_requested": shutdown_requested,
        "forced_pids": sorted(set(forced_pids)),
        "runtime_file": str(runtime_path),
        "runtime_file_present": runtime_path.is_file(),
    }
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "stopped" else 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command or "start"

    settings = SerenaSupervisorSettings()
    _apply_common_overrides(settings, args)

    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    runtime_manager = SerenaRuntimeManager(settings)

    if command in {"ensure-serena-runtime", "ensure-serena"}:
        print(json.dumps(asyncio.run(runtime_manager.ensure_runtime(update=False)), indent=2))
        return 0

    if command in {"update-serena-runtime", "update-serena"}:
        if args.stop_if_running:
            _command_stop(settings, argparse.Namespace(host=None, port=None, timeout_sec=20.0), quiet_if_not_running=True)
        print(json.dumps(asyncio.run(runtime_manager.ensure_runtime(update=True)), indent=2))
        return 0

    if command == "runtime-status":
        print(json.dumps(runtime_manager.status(), indent=2))
        return 0

    if command == "status":
        return _command_status(settings, args)

    if command == "stop":
        return _command_stop(settings, args)

    if command not in {"start", "serve"}:
        parser.error(f"Unsupported command: {command}")

    _apply_start_overrides(settings, args)
    logging.getLogger().setLevel(settings.log_level.upper())

    runtime_path = _runtime_path(settings)
    reclaimed_pids = reclaim_tcp_port(settings.host, settings.port, runtime_path=runtime_path)
    if reclaimed_pids:
        logger.warning(
            "Reclaimed %s:%s by terminating PIDs %s before supervisor startup",
            settings.host,
            settings.port,
            reclaimed_pids,
        )

    app = build_app(settings=settings)
    config = uvicorn.Config(app, host=settings.host, port=settings.port, log_level=settings.log_level.lower())
    server = uvicorn.Server(config)
    app.state.supervisor_service.set_shutdown_callback(lambda: setattr(server, "should_exit", True))
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
