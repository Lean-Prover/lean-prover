"""Keeps a conversation small enough for the model that has to read it.

Before a request that would be too long, the older part becomes a summary: what
was said stays, and of every tool call one line. That happens seldom and takes
away a lot at a time. Every change of what was sent before costs the provider's
cache, and Claude takes its own thinking back only behind the very messages it
was written for, so none of it is kept.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from .context_window import (
    estimate_context_usage,
    estimate_message_tokens,
    estimate_text_tokens,
)
from .messages import (
    AgentMessage,
    AssistantMessage,
    CompactionSummaryMessage,
    TextContent,
    ToolResultMessage,
    UserMessage,
)

INTRO = ("[The earlier part of this conversation was folded to save space. Here is what was said, with one line for every "
         "tool call. Files may have changed since then: read again what you need.]")
_ENTRY = re.compile(r"<(user|you|call)>\n(.*?)\n</\1>", re.DOTALL)
_TOO_LONG = re.compile(r"context.{0,10}[ _](?:length|size|window|limit)|prompt is too long|too many (?:input )?tokens|"
                       r"exceeds the maximum number of tokens", re.IGNORECASE)
_SMALLEST = 1_000


@dataclass(slots=True)
class Room:
    """How many tokens a request may have. It shrinks when the provider finds one too long."""

    limit: int | None

    def make(self, system: str, tools: Sequence, messages: list[AgentMessage]) -> bool:
        """Fold the messages, in place, if they need it."""
        if not self.limit or len(messages) < 2:
            return False
        fixed, size = _size(system, tools, messages)
        if fixed + size <= self.limit:
            return False
        folded = fold(messages, max(self.limit - fixed, _SMALLEST))
        if folded:
            messages[:] = folded
        return bool(folded)

    def was_too_small(self, reply: AssistantMessage, system: str, tools: Sequence, messages: list[AgentMessage]) -> bool:
        """Did the provider refuse the request for its length? Then the next one has to be half as long."""
        if reply.stop_reason != "error" or reply.content or not _TOO_LONG.search(reply.error_message or ""):
            return False
        half = sum(_size(system, tools, messages)) // 2
        if half < _SMALLEST or len(messages) < 2:
            return False
        self.limit = half
        return True


def _size(system: str, tools: Sequence, messages: Sequence[AgentMessage]) -> tuple[int, int]:
    described = "".join(f"{t.name}{t.description}{json.dumps(t.parameters)}" for t in tools)
    return estimate_text_tokens(system + described), estimate_context_usage("", list(messages)).total_tokens


def fold(messages: Sequence[AgentMessage], room: int) -> list[AgentMessage]:
    """The same conversation in about three quarters of `room` tokens: a summary, then the
    latest messages. Nothing, if there is nothing to sum up."""
    start, used = len(messages), 0
    for i in range(len(messages) - 1, -1, -1):
        used += estimate_message_tokens(messages[i])
        if used > room // 2 and start < len(messages):
            break
        if not isinstance(messages[i], ToolResultMessage):         # it stays with the call that it answers
            start = i
    if not start:
        return []
    latest = [without_thinking(m) for m in messages[start:]]
    if sum(map(estimate_message_tokens, latest)) > room // 2:
        latest = [_shorter(m, max(2 * room // len(latest), 400)) for m in latest]
    before = estimate_context_usage("", list(messages)).total_tokens
    return [CompactionSummaryMessage(summary=_summary(messages[:start], room // 4), tokens_before=before), *latest]


def without_thinking(message: AgentMessage) -> AgentMessage:
    if not isinstance(message, AssistantMessage):
        return message
    return message.model_copy(update={"content": [part for part in message.content if part.type != "thinking"]})


def readable(messages: Sequence[AgentMessage]) -> list[AgentMessage]:
    """As providers take them: a summary is something the user says, and nobody speaks twice in a row."""
    found: list[AgentMessage] = []
    for message in messages:
        if isinstance(message, CompactionSummaryMessage):
            message = UserMessage(content=f"{INTRO}\n\n{message.summary}", timestamp=message.timestamp)
        if isinstance(message, UserMessage) and found and isinstance(found[-1], UserMessage):
            last = found.pop()
            message = last.model_copy(update={"content": _joined(last.content, message.content)})
        found.append(message)
    return found


def _joined(first: str | list, second: str | list) -> str | list:
    if isinstance(first, str) and isinstance(second, str):
        return f"{first}\n\n{second}"
    return [part for content in (first, second) for part in ([TextContent(text=content)] if isinstance(content, str) else content)]


def _summary(messages: Sequence[AgentMessage], room: int) -> str:
    """Of what does not fit, the task stays, then the latest words of the user, of the model, and the latest calls."""
    entries: list[tuple[str, str]] = []
    calls: dict[str, int] = {}
    for message in messages:
        if isinstance(message, CompactionSummaryMessage):
            entries += _ENTRY.findall(message.summary)
        elif isinstance(message, UserMessage):
            entries.append(("user", _cut(message.text.strip(), 2_000)))
        elif isinstance(message, AssistantMessage):
            if said := message.text.strip():
                entries.append(("you", _cut(said, 1_000)))
            for call in message.tool_calls:
                calls[call.id] = len(entries)
                entries.append(("call", _line(f"{call.name} {json.dumps(call.arguments, ensure_ascii=False)}")))
        elif isinstance(message, ToolResultMessage) and message.tool_call_id in calls:
            i = calls[message.tool_call_id]
            entries[i] = ("call", f"{entries[i][1]}\n{'failed: ' if message.is_error else ''}{_line(message.text)}")
    order = ("user", "you", "call")
    chosen = set()
    for i in sorted(range(len(entries)), key=lambda i: (order.index(entries[i][0]) if i else -1, -i)):
        cost = estimate_text_tokens(entries[i][1]) + 6
        if cost <= room:
            room -= cost
            chosen.add(i)
    return "\n".join(f"<{kind}>\n{text}\n</{kind}>" for i, (kind, text) in enumerate(entries) if i in chosen)


def _line(text: str) -> str:
    return _cut(" ".join(text.split()), 150)


def _cut(text: str, length: int) -> str:
    return text if len(text) <= length else f"{text[:length * 2 // 3]} [...] {text[-(length // 3):]}"


def _shorter(message: AgentMessage, length: int) -> AgentMessage:
    """With long texts cut in the middle. The arguments of tool calls stay as they are."""
    if not isinstance(message, UserMessage | AssistantMessage | ToolResultMessage):
        return message
    if isinstance(message.content, str):
        return message.model_copy(update={"content": _cut(message.content, length)})
    return message.model_copy(update={"content": [
        part.model_copy(update={"text": _cut(part.text, length)}) if isinstance(part, TextContent) else part for part in message.content]})
