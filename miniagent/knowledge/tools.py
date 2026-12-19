"""Bind the knowledge tools to one chat's service and a Toolbox."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..agent.tools import Tool, Toolbox, ToolError
from ..config import DEFAULT_TOOLS_PATH, ConfigError, load_tool_schemas


def bind_knowledge_tools(toolbox: Toolbox, service: Any,
                         schemas_path: str | Path | None = None, *,
                         allowed: frozenset[str] | None = None) -> None:
    """Register (or replace) `knowledge_write` and `search_knowledge`.

    The core toolbox skips these schemas when no implementation is supplied
    (the CLI and sub-agents have no user knowledge store). The server calls
    this per chat once the user and chat identity are known. `allowed` is the
    agent profile's tool list; None means it allows every tool.
    """
    path = Path(schemas_path) if schemas_path is not None else DEFAULT_TOOLS_PATH
    specs = {spec["name"]: spec for spec in load_tool_schemas(path)}

    def knowledge_write(kind: str, topic: str, text: str,
                        key: str | None = None, value: Any = None,
                        unit: str | None = None, as_of: str | None = None,
                        group: str | None = None) -> str:
        try:
            return service.write_command(
                kind, topic, text, key=key, value=value, unit=unit,
                as_of=as_of, group=group)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    def search_knowledge(query: str, topic: str | None = None,
                         kind: str | None = None, limit: int = 10) -> str:
        try:
            return service.search_command(query, topic=topic, kind=kind,
                                          limit=limit)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    implementations = {
        "knowledge_write": knowledge_write,
        "search_knowledge": search_knowledge,
    }
    for name, fn in implementations.items():
        if allowed is not None and name not in allowed:
            continue
        spec = specs.get(name)
        if spec is None:
            raise ConfigError(f"tool {name!r} is missing from {path}")
        tool = Tool(
            name=name,
            description=spec["description"],
            parameters=spec["parameters"],
            fn=fn,
        )
        if toolbox.get(name) is None:
            toolbox.register(tool)
        else:
            toolbox.replace(tool)


__all__ = ["bind_knowledge_tools"]
