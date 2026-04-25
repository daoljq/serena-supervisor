from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def _default_root_dir() -> Path:
    if (PACKAGE_ROOT / "pyproject.toml").is_file() and (PACKAGE_ROOT / "scripts").is_dir():
        return PACKAGE_ROOT

    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            return Path(local_appdata) / "serena-supervisor"
        return Path.home() / "AppData" / "Local" / "serena-supervisor"

    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    if xdg_data_home:
        return Path(xdg_data_home) / "serena-supervisor"
    return Path.home() / ".local" / "share" / "serena-supervisor"


class SerenaSupervisorSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SERENA_SUPERVISOR_",
        env_file=".env",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 9120
    log_level: str = "INFO"

    session_idle_timeout_sec: int = 7200
    worker_idle_timeout_sec: int = 7200
    healthcheck_interval_sec: int = 30
    startup_timeout_sec: int = 120
    request_timeout_sec: int = 300
    shutdown_grace_period_sec: int = 15

    max_workers: int = 8
    max_sessions_per_worker: int = 32
    max_inflight_per_session: int = 4
    max_queue_per_worker: int = 64

    rebind_policy: str = "reject_if_inflight"
    path_resolution_mode: str = "canonical-root"

    serena_source: str = "https://github.com/oraios/serena"
    serena_source_ref: str = "main"
    serena_context: str = "desktop-app"
    worker_host: str = "127.0.0.1"
    worker_base_path: str = "/mcp"
    worker_log_output: str = "console"

    root_dir: Path = Field(default_factory=_default_root_dir)
    log_dir: Path = Field(default_factory=lambda: _default_root_dir() / "logs")
    run_dir: Path = Field(default_factory=lambda: _default_root_dir() / "run")
    serena_source_dir: Path = Field(default_factory=lambda: _default_root_dir() / "vendor" / "serena")
    serena_runtime_dir: Path = Field(default_factory=lambda: _default_root_dir() / ".serena-runtime")

    @property
    def is_windows(self) -> bool:
        return os.name == "nt"

    @property
    def serena_runtime_scripts_dir(self) -> Path:
        return self.serena_runtime_dir / ("Scripts" if self.is_windows else "bin")

    @property
    def serena_runtime_python(self) -> Path:
        return self.serena_runtime_scripts_dir / ("python.exe" if self.is_windows else "python")

    @property
    def serena_executable_path(self) -> Path:
        return self.serena_runtime_scripts_dir / ("serena.exe" if self.is_windows else "serena")

    @property
    def serena_runtime_metadata_path(self) -> Path:
        return self.run_dir / "serena-runtime.json"

    def ensure_directories(self) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.serena_source_dir.parent.mkdir(parents=True, exist_ok=True)

    def worker_url(self, port: int) -> str:
        return f"http://{self.worker_host}:{port}{self.worker_base_path}"

    def build_serena_command(self, port: int, project_path: Path | None = None) -> list[str]:
        cmd = [
            str(self.serena_executable_path),
            "start-mcp-server",
            "--transport",
            "streamable-http",
            "--host",
            self.worker_host,
            "--port",
            str(port),
            "--context",
            self.serena_context,
            "--log-level",
            self.log_level.upper(),
        ]
        if project_path is not None:
            cmd.extend(["--project", str(project_path)])
        return cmd
