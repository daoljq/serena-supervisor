from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

from .models import utcnow
from .settings import SerenaSupervisorSettings


logger = logging.getLogger(__name__)


class SerenaRuntimeError(RuntimeError):
    pass


class SerenaRuntimeManager:
    def __init__(self, settings: SerenaSupervisorSettings) -> None:
        self.settings = settings

    def status(self) -> dict[str, Any]:
        status = {
            "source_url": self.settings.serena_source,
            "source_ref": self.settings.serena_source_ref,
            "source_dir": str(self.settings.serena_source_dir),
            "runtime_dir": str(self.settings.serena_runtime_dir),
            "runtime_python": str(self.settings.serena_runtime_python),
            "serena_executable": str(self.settings.serena_executable_path),
            "source_present": self.settings.serena_source_dir.exists(),
            "runtime_present": self.settings.serena_runtime_dir.exists(),
            "installed": self.settings.serena_executable_path.exists(),
        }
        metadata_path = self.settings.serena_runtime_metadata_path
        if metadata_path.is_file():
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                metadata = {"metadata_error": f"Invalid JSON in {metadata_path}"}
            status.update(metadata)
        return status

    async def ensure_runtime(self, update: bool = False) -> dict[str, Any]:
        self.settings.ensure_directories()
        await self._ensure_source_checkout(update=update)
        if not self.settings.serena_runtime_python.exists():
            await self._run_command(
                [sys.executable, "-m", "venv", str(self.settings.serena_runtime_dir)],
                "Create local Serena runtime virtual environment",
            )

        if update or not self.settings.serena_executable_path.exists():
            await self._run_command(
                [str(self.settings.serena_runtime_python), "-m", "pip", "install", "--upgrade", "pip", "setuptools", "wheel"],
                "Upgrade Serena runtime packaging tools",
            )
            install_command = [str(self.settings.serena_runtime_python), "-m", "pip", "install"]
            if update:
                install_command.extend(["--upgrade", "--force-reinstall"])
            install_command.append(str(self.settings.serena_source_dir))
            await self._run_command(install_command, "Install Serena into local runtime")

        if not self.settings.serena_executable_path.exists():
            raise SerenaRuntimeError(f"Local Serena executable was not created: {self.settings.serena_executable_path}")

        metadata = await self._build_metadata()
        self.settings.serena_runtime_metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        logger.info("Local Serena runtime is ready: %s", self.settings.serena_executable_path)
        return metadata

    async def _ensure_source_checkout(self, update: bool) -> None:
        source_dir = self.settings.serena_source_dir
        if not source_dir.exists():
            await self._run_command(
                [
                    "git",
                    "clone",
                    "--depth",
                    "1",
                    "--branch",
                    self.settings.serena_source_ref,
                    self.settings.serena_source,
                    str(source_dir),
                ],
                "Clone Serena source repository",
            )
            return

        if not (source_dir / ".git").exists():
            raise SerenaRuntimeError(f"Serena source directory exists but is not a git checkout: {source_dir}")

        if update:
            await self._run_command(
                ["git", "-C", str(source_dir), "fetch", "--depth", "1", "origin", self.settings.serena_source_ref],
                "Fetch latest Serena source",
            )
            await self._run_command(
                ["git", "-C", str(source_dir), "checkout", self.settings.serena_source_ref],
                "Checkout Serena source ref",
            )
            await self._run_command(
                ["git", "-C", str(source_dir), "pull", "--ff-only", "origin", self.settings.serena_source_ref],
                "Update Serena source checkout",
            )

    async def _build_metadata(self) -> dict[str, Any]:
        source_commit = await self._capture_command(
            ["git", "-C", str(self.settings.serena_source_dir), "rev-parse", "HEAD"],
            "Read Serena source commit",
        )
        source_ref = await self._capture_command(
            ["git", "-C", str(self.settings.serena_source_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            "Read Serena source ref",
        )
        return {
            "source_url": self.settings.serena_source,
            "source_ref": source_ref,
            "source_commit": source_commit,
            "source_dir": str(self.settings.serena_source_dir),
            "runtime_dir": str(self.settings.serena_runtime_dir),
            "runtime_python": str(self.settings.serena_runtime_python),
            "serena_executable": str(self.settings.serena_executable_path),
            "installed": True,
            "updated_at": utcnow().isoformat() + "Z",
        }

    async def _capture_command(self, command: list[str], description: str, cwd: Path | None = None) -> str:
        output = await self._run_command(command, description, cwd=cwd)
        return output.strip()

    async def _run_command(self, command: list[str], description: str, cwd: Path | None = None) -> str:
        logger.info("%s: %s", description, command)
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(cwd) if cwd is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        stdout_text = stdout.decode("utf-8", errors="replace")
        stderr_text = stderr.decode("utf-8", errors="replace")
        if process.returncode != 0:
            detail = stderr_text.strip() or stdout_text.strip() or f"exit code {process.returncode}"
            raise SerenaRuntimeError(f"{description} failed: {detail}")
        return stdout_text
