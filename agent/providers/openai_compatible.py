"""OpenAI-compatible provider — real streaming, tool forwarding, cancellation.

Drives the sync SDK's streaming API from a worker thread and bridges chunks
to the async generator via a queue, so consumers get incremental text and
tool-call events (Pi-style provider contract) instead of one blocking blob.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator

from openai import OpenAI, Timeout

from .. import settings
from ..messages import (
    AssistantMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
)
from ..provider import STREAM_CUT_OFF, CancellationToken, parse_tool_arguments
from ..provider_config import NO_KEY, vendor_env_key
from ..provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantStartEvent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)

_TIMEOUT = Timeout(connect=15.0, read=900.0, write=15.0, pool=15.0)


def _convert_message(m: object) -> dict | None:
    """Map a transcript message to its OpenAI chat wire shape."""
    if isinstance(m, dict):
        return m
    role = getattr(m, "role", None)
    if role == "assistant":
        text_parts: list[str] = []
        tool_calls = []
        for block in getattr(m, "content", []) or []:
            if isinstance(block, TextContent):
                text_parts.append(block.text)
            elif isinstance(block, ThinkingContent):
                continue  # not replayable on OpenAI-compatible endpoints
            elif isinstance(block, ToolCall):
                tool_calls.append({
                    "id": block.id,
                    "type": "function",
                    "function": {
                        "name": block.name,
                        "arguments": json.dumps(block.arguments),
                    },
                })
        msg: dict = {"role": "assistant", "content": "".join(text_parts)}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        return msg
    if role == "toolResult" and isinstance(m, ToolResultMessage):
        return {
            "role": "tool",
            "tool_call_id": m.tool_call_id,
            "content": m.text or "",
        }
    # user and anything else with .text/.content
    text = getattr(m, "text", None)
    if text is None:
        text = str(getattr(m, "content", ""))
    return {"role": "user", "content": text}


def _convert_tools(tools: list) -> list[dict]:
    """Map AgentTool definitions to OpenAI function-tool schemas."""
    out = []
    for t in tools:
        name = getattr(t, "name", None)
        if not name:
            continue
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": getattr(t, "description", ""),
                "parameters": getattr(t, "parameters", {"type": "object"}),
            },
        })
    return out


_FINISH_REASONS = {"tool_calls": "toolUse", "length": "length", "stop": "stop"}


class _PendingToolCall:
    __slots__ = ("arguments", "block", "content_index", "id", "name")

    def __init__(self) -> None:
        self.id = ""
        self.name = ""
        self.arguments = ""
        self.block: ToolCall | None = None
        self.content_index = -1


class OpenAICompatibleProvider:
    def __init__(self, base_url: str | None = None, api_key: str | None = None,
                 *, compat: object | None = None,
                 headers: dict | None = None,
                 provider_name: str = "openai-compatible") -> None:
        self.base_url = base_url or os.getenv("OPENAI_BASE_URL")
        self.api_key = api_key or vendor_env_key("openai", self.base_url) or NO_KEY
        self._explicit_key = self.api_key != NO_KEY
        self._compat = compat
        self._headers = dict(headers or {})
        self._provider_name = provider_name
        self._client = OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=_TIMEOUT,
            max_retries=2,
            default_headers=self._headers or None,
        )
        self._oauth_clients: dict[tuple[str | None, str], OpenAI] = {}

    def _client_for(self, model: str) -> OpenAI:
        """Client honoring a stored OAuth credential when no API key is set.

        Uses the *exchanged* inference key (``api_key_for_model``): GitHub
        Copilot must send its short-lived ``copilot_internal/v2`` key, not the
        raw GitHub OAuth token.  Non-Copilot providers fall through to the
        OAuth bearer token as-is.
        """
        if self._explicit_key:
            return self._client
        try:
            from ..oauth.access import api_key_for_model

            token = api_key_for_model(model, str(self._client.base_url))
        except Exception:  # noqa: BLE001 — auth fallback must never break calls
            token = None
        if not token:
            return self._client
        key = (self.base_url, token)
        cached = self._oauth_clients.get(key)
        if cached is None:
            cached = OpenAI(api_key=token, base_url=self.base_url,
                            timeout=_TIMEOUT, max_retries=2,
                            default_headers=self._headers or None)
            self._oauth_clients[key] = cached
        return cached

    def _request_kwargs(self, model: str, ov_messages: list, ov_tools: list) -> dict:
        """Build the chat-completions request, applying compat flags.

        ``thinking_format``/``reasoning_effort`` translate the resolved
        thinking level (agent/thinking.py) per backend dialect; the remaining
        flags toggle endpoint-specific request extras.
        """
        kwargs: dict = {
            "model": model,
            "messages": ov_messages,
            "tools": ov_tools or None,
            "temperature": 0.2,
            "max_tokens": settings.max_output_tokens(),
            "stream": True,
        }
        compat = self._compat
        if compat is None:
            return kwargs
        from ..thinking import reasoning_effort_for_level, thinking_level_from_env

        level = thinking_level_from_env()
        if compat.thinking_format == "qwen":
            # vLLM/HF Qwen3 chat templates need an explicit enable_thinking
            # switch; otherwise output lands in a `reasoning` field.
            kwargs["extra_body"] = {
                "chat_template_kwargs": {"enable_thinking": level != "off"}}
        elif compat.reasoning_effort and level != "off":
            kwargs["reasoning_effort"] = reasoning_effort_for_level(level)
        if compat.zai_tool_stream:
            # z.ai-class endpoints emit tool-call deltas only when usage is
            # requested in the stream options.
            kwargs["stream_options"] = {"include_usage": True}
        if compat.content_response_format:
            kwargs["response_format"] = {"type": "text"}
        if compat.response_provider_header or compat.provider_key:
            provider = compat.provider_key or self._provider_name
            kwargs["extra_headers"] = {"x-provider": provider}
        return kwargs

    async def stream_response(
        self,
        *,
        model: str,
        system: str,
        messages: list,
        tools: list,
        signal: CancellationToken | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator:
        if signal and signal.is_cancelled():
            yield AssistantErrorEvent(reason="aborted", error=AssistantMessage(
                content=[], model=model, stop_reason="aborted",
                error_message="cancelled before request"))
            return

        ov_messages: list[dict] = [{"role": "system", "content": system}]
        for m in messages:
            converted = _convert_message(m)
            if converted is not None:
                ov_messages.append(converted)
        ov_tools = _convert_tools(tools)

        from ._bridge import StreamBridge

        bridge = StreamBridge()

        def _run() -> None:
            stream = None
            try:
                stream = self._client_for(model).chat.completions.create(
                    **self._request_kwargs(model, ov_messages, ov_tools))
                for chunk in stream:
                    if bridge.cancel_flag.is_set():
                        break
                    bridge.put("chunk", chunk)
                bridge.put("end", None)
            except Exception as e:  # noqa: BLE001 — surfaced as AssistantErrorEvent
                bridge.put("error", e)
            finally:
                if stream is not None and hasattr(stream, "close"):
                    try:
                        stream.close()
                    except Exception:  # noqa: BLE001, S110
                        pass

        bridge.start(_run)

        partial = AssistantMessage(content=[], model=model,
                                   api="openai-compatible")
        started = False
        active_text_idx: int | None = None
        finish_reason: str | None = None
        slots: list[_PendingToolCall] = []
        # The call each stream index currently belongs to.
        current: dict[int | None, _PendingToolCall] = {}

        def _error(reason: str, message: str) -> AssistantErrorEvent:
            stop = "aborted" if reason == "aborted" else "error"
            return AssistantErrorEvent(reason=reason, error=AssistantMessage(
                content=list(partial.content), model=model, stop_reason=stop,
                error_message=message))

        try:
            while True:
                kind, payload = await bridge.next(signal)
                if kind == "aborted":
                    yield _error("aborted", "cancelled during stream")
                    return
                if kind == "error":
                    yield _error("error", str(payload))
                    return
                if kind == "end":
                    break

                chunk = payload
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                choice = choices[0]
                if getattr(choice, "finish_reason", None):
                    finish_reason = choice.finish_reason
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue

                content_delta = getattr(delta, "content", None)
                if content_delta:
                    if not started:
                        started = True
                        yield AssistantStartEvent(partial=partial)
                    if active_text_idx is None:
                        partial.content.append(TextContent(text=""))
                        active_text_idx = len(partial.content) - 1
                        yield TextStartEvent(content_index=active_text_idx,
                                             partial=partial)
                    text_block = partial.content[active_text_idx]
                    if not isinstance(text_block, TextContent):
                        # The index said a text block was open but it is not
                        # one (corrupt stream): drop the delta, not the run.
                        continue
                    text_block.text += content_delta
                    yield TextDeltaEvent(content_index=active_text_idx,
                                         delta=content_delta, partial=partial)

                for tcd in getattr(delta, "tool_calls", None) or []:
                    if active_text_idx is not None:
                        tb = partial.content[active_text_idx]
                        if isinstance(tb, TextContent):
                            yield TextEndEvent(content_index=active_text_idx,
                                               content=tb.text, partial=partial)
                        active_text_idx = None
                    index = getattr(tcd, "index", None)
                    call_id = getattr(tcd, "id", None)
                    fn = getattr(tcd, "function", None)
                    name = getattr(fn, "name", None)
                    slot = current.get(index)
                    # Some servers send parallel calls without an index, or all
                    # with 0: there a new id and name start the next call.
                    if slot is None or (name and call_id and slot.id and call_id != slot.id):
                        slot = current[index] = _PendingToolCall()
                        slots.append(slot)
                    if call_id:
                        slot.id = call_id
                    if fn is None:
                        continue
                    if name and not slot.name:
                        slot.name = name
                    if slot.name and slot.block is None:
                        if not started:
                            started = True
                            yield AssistantStartEvent(partial=partial)
                        slot.block = ToolCall(
                            id=slot.id or f"call_{len(slots) - 1}_{slot.name}",
                            name=slot.name, arguments={})
                        partial.content.append(slot.block)
                        slot.content_index = len(partial.content) - 1
                        yield ToolCallStartEvent(content_index=slot.content_index,
                                                 partial=partial)
                    arg_delta = getattr(fn, "arguments", None)
                    if arg_delta:
                        slot.arguments += arg_delta
                        if slot.block is not None:
                            yield ToolCallDeltaEvent(delta=arg_delta,
                                                     content_index=slot.content_index,
                                                     partial=partial)

            if finish_reason is None:
                yield _error("error", STREAM_CUT_OFF)
                return

            # Finalize: close any open text block, then emit tool-call end events.
            if active_text_idx is not None:
                tb = partial.content[active_text_idx]
                if isinstance(tb, TextContent):
                    yield TextEndEvent(content_index=active_text_idx,
                                       content=tb.text, partial=partial)
                active_text_idx = None
            for slot in slots:
                if slot.block is None:
                    continue  # never named: nothing that could be run
                slot.block.arguments = parse_tool_arguments(slot.arguments)
                yield ToolCallEndEvent(content_index=slot.content_index,
                                       tool_call=slot.block, partial=partial)

            if not started:
                yield AssistantStartEvent(partial=partial)
            reason = _FINISH_REASONS.get(finish_reason or "", "stop")
            partial.stop_reason = reason
            yield AssistantDoneEvent(reason=reason, message=partial)  # type: ignore[arg-type]
        finally:
            bridge.cancel_flag.set()
