from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Protocol

# Key a provider puts into ``ToolCall.arguments`` when the model's arguments
# were not a JSON object (cut off by the output limit, or garbled). The tool
# must then report an error instead of running with missing arguments.
INVALID_ARGUMENTS = "_invalid_arguments"

# Reported when a reply ends without the provider saying that it is complete.
STREAM_CUT_OFF = "the connection closed before the reply was complete"


def parse_tool_arguments(raw: str) -> dict[str, Any]:
    """A finished tool call's JSON arguments, or ``{INVALID_ARGUMENTS: raw}``."""
    if not raw.strip():
        return {}  # tools without parameters
    try:
        arguments = json.loads(raw)
    except (ValueError, RecursionError):
        return {INVALID_ARGUMENTS: raw}
    if arguments is None:
        return {}
    return arguments if isinstance(arguments, dict) else {INVALID_ARGUMENTS: raw}


class CancellationToken(Protocol):
    def is_cancelled(self) -> bool: ...


class ModelProvider(Protocol):
    def stream_response(
        self,
        *,
        model: str,
        system: str,
        messages: list[Any],
        tools: list[Any],
        signal: CancellationToken | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator[Any]: ...
