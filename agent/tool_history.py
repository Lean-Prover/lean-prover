from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ToolHistoryRepair:
    messages: tuple[Any, ...]
    changed: bool = False
    synthesized_results: int = 0


def repair_tool_history(messages) -> ToolHistoryRepair:  # type: ignore[no-untyped-def]
    """Ensure every assistant tool call has a matching tool result immediately following it.

    Supports both dict-form messages and typed Pydantic AgentMessage models.
    """
    items = list(messages)
    if not items:
        return ToolHistoryRepair(messages=(), changed=False, synthesized_results=0)

    returned_ids: set[str] = set()
    for m in items:
        if isinstance(m, dict):
            if m.get("role") == "tool" and m.get("tool_call_id"):
                returned_ids.add(str(m["tool_call_id"]))
        elif getattr(m, "role", None) == "toolResult" and getattr(m, "tool_call_id", None):
            returned_ids.add(str(m.tool_call_id))

    repaired: list[Any] = []
    synthesized = 0
    for m in items:
        repaired.append(m)
        if isinstance(m, dict):
            tool_calls = m.get("tool_calls")
            if m.get("role") == "assistant" and isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tid = str(tc.get("id") or "")
                    if tid and tid not in returned_ids:
                        returned_ids.add(tid)
                        repaired.append({
                            "role": "tool",
                            "tool_call_id": tid,
                            "content": "Tool call interrupted by user",
                            "is_error": True,
                        })
                        synthesized += 1
        elif getattr(m, "role", None) == "assistant":
            calls = getattr(m, "tool_calls", ()) or ()
            missing = [c for c in calls if getattr(c, "id", "") and str(c.id) not in returned_ids]
            if missing:
                from .messages import TextContent, ToolResultMessage

                for call in missing:
                    cid = str(call.id)
                    returned_ids.add(cid)
                    repaired.append(
                        ToolResultMessage(
                            tool_call_id=cid,
                            tool_name=getattr(call, "name", ""),
                            content=[TextContent(text="Tool call interrupted by user")],
                            is_error=True,
                        )
                    )
                    synthesized += 1

    changed = synthesized > 0
    return ToolHistoryRepair(messages=tuple(repaired), changed=changed, synthesized_results=synthesized)
