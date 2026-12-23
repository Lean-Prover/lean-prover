"""The Lean tools of `prover chat`: those the MCP server offers for the files of a project."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True, slots=True)
class AgentTool:
    name: str
    description: str
    parameters: dict
    execute: Callable[[dict], Awaitable[dict]]


@dataclass
class ToolResult:
    content: str
    details: dict = field(default_factory=dict)
    is_error: bool = False
    added_tool_names: list[str] | None = None


AgentToolResult = ToolResult


def lean_tools(cwd: Path) -> list[AgentTool]:
    """Relative paths in the arguments start at ``cwd``."""
    from . import mcp, mcp_files
    from .coding_tools import truncate_for_read

    def tool(spec: dict) -> AgentTool:
        name, run = spec["name"], mcp_files.HANDLERS[spec["name"]]

        async def execute(args: dict) -> dict:
            args = dict(args)
            if error := mcp._validate_args(name, args):
                return {"is_error": True, "content": error}
            args.update({key: str(cwd / Path(args[key]).expanduser()) for key in ("path", "against") if key in args})
            stop = threading.Event()
            try:
                result = await asyncio.to_thread(run, args, lambda _message: None, stop.is_set)
            finally:
                stop.set()                # an interrupted call must not go on for minutes in its thread
            return {"content": truncate_for_read(json.dumps(result, ensure_ascii=False, indent=1))[0]}

        return AgentTool(name, spec["description"], spec["inputSchema"], execute)

    return [tool(spec) for spec in mcp_files.TOOLS]
