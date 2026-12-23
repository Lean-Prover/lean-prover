"""Plain-text conversation renderer — Tau rendering/plain.py port (Tau 37a9e43 src/tau_coding/rendering/plain.py).

No colors, no Rich: just ``role: text`` lines with optional tool-call
annotation. Used for piped output and the ``--output text`` CLI path.
"""

from __future__ import annotations

from typing import Any

from .base import RenderOptions


def _attr(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def render_conversation_plain(messages: list[Any], options: RenderOptions | None = None) -> str:
    options = options or RenderOptions()
    out: list[str] = []
    for message in messages:
        role = _attr(message, "role") or "message"
        text = _text_of(message)
        if role == "toolResult":
            if not options.show_tool_results:
                continue
            tool_name = _attr(message, "tool_name")
            if options.max_result_lines is not None:
                text = _limit_lines(text, options.max_result_lines)
            out.append(f"[tool:{tool_name or '?'}] {text}")
            continue
        tool_calls = _attr(message, "tool_calls") or ()
        if not text and not tool_calls:
            continue
        if text:
            out.append(f"{role}: {text}")
        if options.show_tool_calls and tool_calls:
            for tc in tool_calls:
                tc_name = _attr(tc, "name") or "?"
                out.append(f"  -> tool call: {tc_name}")
    return "\n".join(out) + ("\n" if out else "")


def _text_of(message: Any) -> str:
    if isinstance(message, dict):
        val = message.get("content")
        if val is None:
            val = message.get("text", message.get("output", message.get("summary", "")))
        return str(val or "")
    for attr in ("text", "output", "summary", "content"):
        val = getattr(message, attr, None)
        if val is not None:
            return str(val)
    return ""


def _limit_lines(text: str, limit: int) -> str:
    lines = text.splitlines()
    if len(lines) <= limit:
        return text
    return "\n".join(lines[:limit]) + f"\n[... {len(lines) - limit} more lines]"
