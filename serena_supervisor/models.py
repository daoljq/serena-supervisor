from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class WorkerRecord:
    project_key: str
    project_name: str
    project_path: str
    canonical_root_path: str
    pid: int
    port: int
    base_url: str
    process: asyncio.subprocess.Process = field(repr=False)
    status: str = "starting"
    started_at: datetime = field(default_factory=utcnow)
    last_used_at: datetime = field(default_factory=utcnow)
    active_session_count: int = 0
    inflight_request_count: int = 0
    stdout_log_path: Path | None = None
    stderr_log_path: Path | None = None
    stdout_handle: Any = field(default=None, repr=False)
    stderr_handle: Any = field(default=None, repr=False)

    def touch(self) -> None:
        self.last_used_at = utcnow()

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "project_name": self.project_name,
            "project_path": self.project_path,
            "canonical_root_path": self.canonical_root_path,
            "pid": self.pid,
            "port": self.port,
            "base_url": self.base_url,
            "status": self.status,
            "started_at": self.started_at.isoformat() + "Z",
            "last_used_at": self.last_used_at.isoformat() + "Z",
            "active_session_count": self.active_session_count,
            "inflight_request_count": self.inflight_request_count,
            "stdout_log_path": str(self.stdout_log_path) if self.stdout_log_path else None,
            "stderr_log_path": str(self.stderr_log_path) if self.stderr_log_path else None,
        }


@dataclass(slots=True)
class SessionBinding:
    session_key: str
    status: str = "unbound"
    upstream_session_id: str | None = None
    bound_project_key: str | None = None
    bound_worker_id: str | None = None
    bound_project_path: str | None = None
    canonical_root_path: str | None = None
    project_name: str | None = None
    downstream_session_id: str | None = None
    last_activity_at: datetime = field(default_factory=utcnow)
    inflight_request_count: int = 0
    pending_rebind: bool = False
    connection: Any = field(default=None, repr=False)
    active_request_tasks: dict[str, asyncio.Task[Any]] = field(default_factory=dict, repr=False)

    def touch(self) -> None:
        self.last_activity_at = utcnow()

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_key": self.session_key,
            "status": self.status,
            "upstream_session_id": self.upstream_session_id,
            "bound_project_key": self.bound_project_key,
            "bound_worker_id": self.bound_worker_id,
            "bound_project_path": self.bound_project_path,
            "canonical_root_path": self.canonical_root_path,
            "project_name": self.project_name,
            "downstream_session_id": self.downstream_session_id,
            "last_activity_at": self.last_activity_at.isoformat() + "Z",
            "inflight_request_count": self.inflight_request_count,
            "pending_rebind": self.pending_rebind,
        }
