from __future__ import annotations

from typing import Iterable

import mcp.types as types


def _annotations(read_only: bool, destructive: bool, idempotent: bool) -> types.ToolAnnotations:
    return types.ToolAnnotations(
        readOnlyHint=read_only,
        destructiveHint=destructive,
        idempotentHint=idempotent,
        openWorldHint=False,
    )


def build_management_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="activate_project",
            title="Activate Project",
            description="Activate a project for the current MCP session, creating or reusing a Serena worker.",
            inputSchema={
                "type": "object",
                "properties": {
                    "project_path": {"type": "string", "minLength": 1, "description": "Path to the project or a nested file/directory inside it."},
                    "project_name": {"type": "string", "minLength": 1, "description": "Optional alias to remember for this project."},
                    "force_rebind": {"type": "boolean", "default": False, "description": "When true, allows replacing an existing same-project binding. Cross-project rebinding with in-flight requests is still rejected."},
                },
                "required": ["project_path"],
                "additionalProperties": False,
            },
            annotations=_annotations(read_only=False, destructive=False, idempotent=True),
        ),
        types.Tool(
            name="current_project",
            title="Current Project",
            description="Show the project currently bound to this MCP session.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
            annotations=_annotations(read_only=True, destructive=False, idempotent=True),
        ),
        types.Tool(
            name="list_active_projects",
            title="List Active Projects",
            description="List all active Serena workers managed by the supervisor.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
            annotations=_annotations(read_only=True, destructive=False, idempotent=True),
        ),
        types.Tool(
            name="session_status",
            title="Session Status",
            description="Show the current session binding, downstream session id and in-flight state.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
            annotations=_annotations(read_only=True, destructive=False, idempotent=True),
        ),
        types.Tool(
            name="shutdown_project",
            title="Shutdown Project",
            description="Shutdown a managed worker for a project. Force mode also closes bound sessions.",
            inputSchema={
                "type": "object",
                "properties": {
                    "project_path": {"type": "string", "minLength": 1, "description": "Path to the project root or any nested file/directory inside it."},
                    "force": {"type": "boolean", "default": False, "description": "Force close bound sessions before shutting down the worker."},
                },
                "required": ["project_path"],
                "additionalProperties": False,
            },
            annotations=_annotations(read_only=False, destructive=True, idempotent=False),
        ),
    ]


class ToolCatalog:
    def __init__(self) -> None:
        self._management_tools = build_management_tools()
        self._management_names = {tool.name for tool in self._management_tools}
        self._serena_tools: list[types.Tool] = []

    @property
    def management_names(self) -> set[str]:
        return set(self._management_names)

    def refresh_serena_tools(self, tools: Iterable[types.Tool]) -> None:
        self._serena_tools = [tool for tool in tools if tool.name not in self._management_names]

    def all_tools(self) -> list[types.Tool]:
        return [*self._management_tools, *self._serena_tools]

    def has_tool(self, name: str) -> bool:
        return name in self._management_names or any(tool.name == name for tool in self._serena_tools)
