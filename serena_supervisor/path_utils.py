from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path


PROJECT_NAME_RE = re.compile(r'^\s*project_name:\s*["\']?(?P<name>[^"\']+)["\']?\s*$')


def canonicalize_path(path: str | Path) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.exists():
        raise FileNotFoundError(f"Path does not exist: {candidate}")
    return candidate.resolve(strict=True)


def resolve_project_root(path: str | Path) -> Path:
    resolved = canonicalize_path(path)
    current = resolved.parent if resolved.is_file() else resolved

    for candidate in [current, *current.parents]:
        if (candidate / ".serena" / "project.yml").is_file():
            return candidate
        if (candidate / ".git").exists():
            return candidate
    return current


def canonical_root_string(path: Path) -> str:
    text = str(path)
    return os.path.normcase(text)


def project_key_for_root(path: Path) -> str:
    normalized = canonical_root_string(path).encode("utf-8")
    return hashlib.sha1(normalized).hexdigest()


def project_name_for_root(path: Path) -> str:
    config_path = path / ".serena" / "project.yml"
    if config_path.is_file():
        for line in config_path.read_text(encoding="utf-8").splitlines():
            match = PROJECT_NAME_RE.match(line)
            if match:
                return match.group("name").strip()
    return path.name
