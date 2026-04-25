from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import time
from pathlib import Path


logger = logging.getLogger(__name__)


class PortGuardError(RuntimeError):
    pass


def parse_windows_netstat_listeners(netstat_output: str, port: int) -> set[int]:
    pids: set[int] = set()
    port_suffix = f":{port}"
    for line in netstat_output.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] != "TCP":
            continue
        local_address = parts[1]
        state = parts[3]
        pid_text = parts[4]
        if state != "LISTENING":
            continue
        if not local_address.endswith(port_suffix) and f"]:{port}" not in local_address:
            continue
        try:
            pids.add(int(pid_text))
        except ValueError:
            continue
    return pids


def can_bind_tcp(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def find_listening_pids(host: str, port: int) -> set[int]:
    if os.name != "nt":
        return set()
    result = subprocess.run(
        ["netstat", "-ano", "-p", "tcp"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise PortGuardError(result.stderr.strip() or "Failed to query listening TCP ports with netstat")
    return parse_windows_netstat_listeners(result.stdout, port)


def pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/FI", f"PID eq {pid}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        return len(lines) > 1 and f'"{pid}"' in result.stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _runtime_pid_for_port(runtime_path: Path, host: str, port: int) -> int | None:
    if not runtime_path.is_file():
        return None
    try:
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if runtime.get("host") != host or int(runtime.get("port", -1)) != port:
        return None
    pid = runtime.get("pid")
    return int(pid) if isinstance(pid, int) or (isinstance(pid, str) and pid.isdigit()) else None


def kill_process_tree(pid: int) -> None:
    if pid <= 0 or not pid_exists(pid):
        return
    if os.name == "nt":
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.returncode != 0 and pid_exists(pid):
            raise PortGuardError(result.stderr.strip() or f"Failed to kill process tree for PID {pid}")
        return
    try:
        os.kill(pid, 9)
    except OSError as exc:  # pragma: no cover
        raise PortGuardError(f"Failed to kill PID {pid}: {exc}") from exc


def wait_until_port_available(host: str, port: int, timeout_sec: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if can_bind_tcp(host, port):
            return True
        time.sleep(0.25)
    return can_bind_tcp(host, port)


def reclaim_tcp_port(host: str, port: int, runtime_path: Path | None = None) -> list[int]:
    if can_bind_tcp(host, port):
        return []

    pids = find_listening_pids(host, port)
    if runtime_path is not None:
        runtime_pid = _runtime_pid_for_port(runtime_path, host, port)
        if runtime_pid is not None:
            pids.add(runtime_pid)

    if not pids:
        raise PortGuardError(f"Port {host}:{port} is occupied, but no listening PID could be identified")

    killed: list[int] = []
    for pid in sorted(pids):
        logger.warning("Port %s:%s is occupied by PID %s. Force terminating it before startup.", host, port, pid)
        kill_process_tree(pid)
        killed.append(pid)

    if not wait_until_port_available(host, port, timeout_sec=20):
        raise PortGuardError(f"Port {host}:{port} remained occupied after terminating PIDs {killed}")

    if runtime_path is not None and runtime_path.is_file():
        runtime_path.unlink(missing_ok=True)

    return killed
