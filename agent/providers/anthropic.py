"""Anthropic provider — native Messages API streaming with thinking blocks.

Drives Anthropic's ``/v1/messages`` SSE stream from a worker thread and
bridges parsed events to the async generator, translating Anthropic's
``system`` + ``messages`` body shape and ``text``/``thinking``/``tool_use``
content blocks into the Pi-style provider contract (matching
OpenAICompatibleProvider's event ordering).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator, Iterator
from urllib.parse import urlsplit

from .. import settings
from ..messages import (
    AssistantMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
)
from ..provider import STREAM_CUT_OFF, CancellationToken, parse_tool_arguments
from ..provider_config import (
    check_endpoint,
    host_is_under,
    is_loopback,
    redact_error,
    vendor_env_key,
)
from ..provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantStartEvent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)

# The openai SDK brings one of the two along: httpx, or httpx2 in new releases.
try:
    import httpx
except ImportError:
    try:
        import httpx2 as httpx
    except ImportError:  # pragma: no cover
        httpx = None  # type: ignore[assignment]

_ANTHROPIC_VERSION = "2023-06-01"
_MAX_RETRIES = 2  # bounded transient-failure retries

_STOP_REASONS = {"end_turn": "stop", "max_tokens": "length", "model_context_window_exceeded": "length",
                 "stop_sequence": "stop", "tool_use": "toolUse"}

# Thinking counts towards max_tokens: a model that decides itself how long to
# think needs a high limit, or it uses all of it before it answers.
_THINKING_ROOM = 64_000

# "claude-opus-4-6", "claude-3-7-sonnet-20250219", "claude-sonnet-5"
_CLAUDE_VERSION = re.compile(r"claude-(?:[a-z]+-)?(\d+)(?:[-.](\d{1,2}))?(?!\d)")


def _claude_version(model: str) -> tuple[int, int]:
    """(5, 6) for "claude-opus-5-6"; (0, 0) for other vendors' models behind this API."""
    if "claude-" not in model:
        return 0, 0
    found = _CLAUDE_VERSION.search(model)
    return (int(found[1]), int(found[2] or 0)) if found else (4, 6)


def _usage(counts: dict) -> Usage:
    """Token counts as the API reports them: cached input is not part of input_tokens."""
    def count(name: str) -> int:
        value = counts.get(name)
        return value if type(value) is int and value >= 0 else 0

    used = Usage(input=count("input_tokens"), output=count("output_tokens"),
                 cache_read=count("cache_read_input_tokens"), cache_write=count("cache_creation_input_tokens"))
    used.total_tokens = used.input + used.output + used.cache_read + used.cache_write
    return used


def _parse_sse_data(line: str) -> dict | None:
    """Parse one Anthropic SSE ``data:`` line into its event dict (or None)."""
    if not line or not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        event = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def _response_events(lines: Iterator[str]) -> Iterator[dict]:
    """Some gateways return one JSON Message even when asked to stream."""
    for line in lines:
        if line.lstrip().startswith("{"):
            message = json.loads("\n".join([line, *lines]))
            if "error" in message:
                yield {"type": "error", "error": message["error"]}
                return
            if not isinstance(message.get("content"), list):
                raise ValueError("Expected an Anthropic Messages response")
            yield {"type": "message_start", "message": message, "_buffered": True}
            for index, block in enumerate(message["content"]):
                yield {"type": "content_block_start", "index": index, "content_block": block}
                yield {"type": "content_block_stop", "index": index}
            yield {"type": "message_delta", "delta": message}
            return
        if event := _parse_sse_data(line):
            yield event


def _convert_message(m: object) -> dict | None:
    """Map a transcript message to the Anthropic Messages wire shape."""
    if isinstance(m, dict):
        return m
    role = getattr(m, "role", None)
    if role == "assistant":
        blocks: list[dict] = []
        for block in getattr(m, "content", []) or []:
            if isinstance(block, TextContent):
                if block.text:  # the API rejects empty text blocks
                    blocks.append({"type": "text", "text": block.text})
            elif isinstance(block, ThinkingContent):
                if getattr(block, "redacted", False) and block.thinking_signature:
                    blocks.append({
                        "type": "redacted_thinking",
                        "data": block.thinking_signature,
                    })
                elif block.thinking_signature:
                    blocks.append({
                        "type": "thinking",
                        "thinking": block.thinking,
                        "signature": block.thinking_signature,
                    })
            elif isinstance(block, ToolCall):
                blocks.append({
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name,
                    "input": block.arguments,
                })
        return {"role": "assistant", "content": blocks} if blocks else None
    if role == "toolResult" and isinstance(m, ToolResultMessage):
        block: dict = {
            "type": "tool_result",
            "tool_use_id": m.tool_call_id,
            "content": m.text or "",
        }
        if m.is_error:
            block["is_error"] = True
        return {
            "role": "user",
            "content": [block],
        }
    text = getattr(m, "text", None)
    if text is None:
        text = str(getattr(m, "content", ""))
    return {"role": "user", "content": text}


def _convert_messages(messages: list) -> list[dict]:
    """Convert transcript messages and merge consecutive tool_result user turns."""
    out: list[dict] = []
    for m in messages:
        converted = _convert_message(m)
        if converted is None:
            continue
        if (
            out
            and converted.get("role") == "user"
            and out[-1].get("role") == "user"
            and isinstance(converted.get("content"), list)
            and isinstance(out[-1].get("content"), list)
        ):
            out[-1]["content"].extend(converted["content"])
        else:
            out.append(converted)
    return out


def _convert_tools(tools: list) -> list[dict]:
    """Map AgentTool definitions to Anthropic tool schemas."""
    out = []
    for t in tools:
        name = getattr(t, "name", None)
        if not name:
            continue
        out.append({
            "name": name,
            "description": getattr(t, "description", ""),
            "input_schema": getattr(t, "parameters", {"type": "object"}),
        })
    return out


class AnthropicProvider:
    def __init__(self, base_url: str | None = None,
                 api_key: str | None = None,
                 *, headers: dict | None = None,
                 provider_name: str = "anthropic") -> None:
        self.base_url = (base_url or os.getenv("ANTHROPIC_BASE_URL")
                         or "https://api.anthropic.com")
        self.api_key = api_key or vendor_env_key("anthropic", self.base_url)
        self._headers = {name.lower(): value for name, value in (headers or {}).items()}
        self._provider_name = provider_name
        self.max_retries = _MAX_RETRIES
        self.streamed = False
        self.usage_known = False

    def _api_key_for(self, model: str) -> tuple[str | None, bool]:
        """Return (token, is_oauth). Explicit key > env key > OAuth token."""
        if self.api_key:
            return self.api_key, False
        try:
            from ..oauth.access import api_key_for_model

            check_endpoint(self.base_url)
            tok = api_key_for_model("claude", self.base_url)
            return tok, bool(tok)
        except Exception:  # noqa: BLE001 — auth fallback must never break calls
            return None, False

    def has_key(self, model: str) -> bool:
        headers = self._headers_for(model)
        return bool(headers.get("x-api-key") or headers.get("authorization"))

    def _url(self, resource: str) -> str:
        """Accept a gateway root, its v1 base, or the entire Messages URL."""
        parts = urlsplit(self.base_url)
        path = re.sub(r"/v1(?:/messages)?$", "", parts.path.rstrip("/"))
        return parts._replace(path=f"{path}/v1/{resource}", fragment="").geturl()

    def list_models(self, timeout: float) -> list[str]:
        """Best-effort discovery with the same credentials as a Messages request."""
        if httpx is None:
            return []
        try:
            check_endpoint(self.base_url)
        except ValueError:
            return []
        headers = self._headers_for("claude")
        if host_is_under(self.base_url, "anthropic.com") and not (
            headers.get("x-api-key") or headers.get("authorization")
        ):
            return []
        try:
            response = httpx.get(self._url("models"), headers=headers, timeout=timeout,
                                 trust_env=not is_loopback(self.base_url))
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError, RecursionError, OSError):
            return []
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            return []
        return [row["id"] for row in data["data"]
                if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]]

    def _request_body(self, model: str, system: str, messages: list,
                      tools: list) -> dict:
        from ..thinking import (
            anthropic_thinking_budget_for_level,
            configured_thinking_level,
        )

        max_tokens = settings.max_output_tokens()
        body: dict = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": messages,
            "stream": True,
        }
        converted_tools = _convert_tools(tools)
        if converted_tools:
            body["tools"] = converted_tools
        level = configured_thinking_level()
        version = _claude_version(model)
        budget = anthropic_thinking_budget_for_level(level)
        if version >= (5, 0) or (budget and version >= (4, 6)):
            # These decide themselves how long to think, and Claude 5 cannot be
            # relied on not to: "off" asks for as little as possible, and without
            # a level the model's own default applies.
            body["thinking"] = {"type": "adaptive"}
            if level:
                effort = {"off": "low", "minimal": "low"}.get(level, level)
                if effort == "xhigh" and version == (4, 6):
                    effort = "max"  # 4.6 has no xhigh
                body["output_config"] = {"effort": effort}
            if not settings.configured("max_tokens"):
                body["max_tokens"] = _THINKING_ROOM
        elif budget:
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            if max_tokens <= budget:  # it must exceed the budget
                body["max_tokens"] = budget + max_tokens
        body["max_tokens"] = settings.cap_output_tokens(body["max_tokens"])
        if body.get("thinking", {}).get("budget_tokens", 0) >= body["max_tokens"]:
            # A caller's output cap takes precedence over optional manual thinking.
            del body["thinking"]
        if host_is_under(self.base_url, "anthropic.com"):
            # Every turn repeats the conversation so far; from the cache that costs a tenth or less.
            body["cache_control"] = {"type": "ephemeral"}
        return body

    def _headers_for(self, model: str) -> dict:
        headers = {
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
            **self._headers,
        }
        if "authorization" in headers or "x-api-key" in headers:
            return headers
        key, is_oauth = self._api_key_for(model)
        if key:
            if is_oauth:
                headers["authorization"] = f"Bearer {key}"
            else:
                headers["x-api-key"] = key
        return headers

    def _emit_events(self, model: str, body: dict, bridge) -> None:
        """Stream Anthropic SSE and enqueue parsed (kind, payload) tuples.

        Bounded retry on transient failures (connection / 5xx) with the
        shared backoff+jitter, so a flaky endpoint degrades instead of
        failing the whole turn (matching the OpenAI provider's resilience).
        """
        from ..provider_retry import is_transient_error, retry_delay_seconds

        if httpx is None:
            bridge.put("error", RuntimeError("httpx is required for Anthropic"))
            return
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            if bridge.cancel_flag.is_set():
                return
            emitted_any = False  # content only: a retry must not repeat any
            try:
                check_endpoint(self.base_url)
                with (
                    httpx.Client(trust_env=not is_loopback(self.base_url), timeout=httpx.Timeout(connect=15.0, read=900.0,
                                                       write=15.0, pool=15.0)) as client,
                    client.stream("POST", self._url("messages"), json=body,
                                  headers=self._headers_for(model)) as resp,
                ):
                    if resp.status_code >= 400:
                        if hasattr(resp, "read"):
                            resp.read()
                        err_text = getattr(resp, "text", "")[:500]
                        err = RuntimeError(
                            f"Anthropic HTTP {resp.status_code}: {err_text}")
                        if is_transient_error(f"{resp.status_code}") and attempt < self.max_retries:
                            last_error = err
                            delay = retry_delay_seconds(attempt, max_delay_seconds=30.0)
                            if bridge.cancel_flag.wait(delay):
                                return
                            continue
                        bridge.put("error", err)
                        return
                    for event in _response_events(resp.iter_lines()):
                        if bridge.cancel_flag.is_set():
                            return
                        etype = str(event.get("type"))
                        if etype == "error" and not emitted_any:
                            # An overload can also arrive as an event after a 200.
                            err = event.get("error") or {}
                            raise RuntimeError(f"{err.get('type')}: {err.get('message')}")
                        emitted_any = emitted_any or etype.startswith("content_block")
                        bridge.put("event", event)
                bridge.put("end", None)
                return
            except Exception as e:  # noqa: BLE001 — surfaced as error event
                if not emitted_any and is_transient_error(str(e)) and attempt < self.max_retries:
                    last_error = e
                    delay = retry_delay_seconds(attempt, max_delay_seconds=30.0)
                    if bridge.cancel_flag.wait(delay):
                        return
                    continue
                bridge.put("error", e)
                return
        bridge.put("error", last_error or RuntimeError("anthropic retries exhausted"))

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

        ov_messages = _convert_messages(messages)
        body = self._request_body(model, system, ov_messages, tools)

        from ._bridge import StreamBridge

        bridge = StreamBridge()
        bridge.start(self._emit_events, (model, body, bridge))

        self.streamed = True
        partial = AssistantMessage(content=[], model=model, api="anthropic", provider=self._provider_name)
        started = False
        stop_reason: str | None = None
        declined = ""
        counts: dict = {}
        # Per content-block index: dict with type/state accumulated across
        # start/delta/stop SSE events.
        blocks: dict[int, dict] = {}

        def _error(reason: str, message: str) -> AssistantErrorEvent:
            message = redact_error(message, self.base_url, self.api_key, self._headers)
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

                event = payload
                etype = event.get("type")
                if etype == "error":
                    msg = (event.get("error") or {}).get("message", "unknown error")
                    yield _error("error", msg)
                    return
                if etype == "message_start":
                    self.streamed = not event.get("_buffered")
                    counts.update((event.get("message") or {}).get("usage") or {})
                    continue
                if etype == "message_delta":
                    delta = event.get("delta") or {}
                    stop_reason = delta.get("stop_reason") or stop_reason
                    details = delta.get("stop_details") or {}
                    declined = str(details.get("explanation") or details.get("category") or "")
                    counts.update(event.get("usage") or {})
                    continue
                if etype not in ("content_block_start", "content_block_delta",
                                 "content_block_stop"):
                    continue

                index = event.get("index", 0)
                block = blocks.setdefault(index, {"type": None, "state": {}})
                if etype == "content_block_start":
                    cb = event.get("content_block") or {}
                    btype = cb.get("type")
                    block["type"] = btype
                    if not started:
                        started = True
                        yield AssistantStartEvent(partial=partial)
                    if btype == "text":
                        text = cb.get("text") or ""
                        partial.content.append(TextContent(text=text))
                        block["index"] = len(partial.content) - 1
                        yield TextStartEvent(content_index=block["index"],
                                             partial=partial)
                        if text:
                            yield TextDeltaEvent(content_index=block["index"], delta=text, partial=partial)
                    elif btype == "thinking":
                        thinking = cb.get("thinking") or ""
                        partial.content.append(ThinkingContent(
                            thinking=thinking, thinking_signature=cb.get("signature")))
                        block["index"] = len(partial.content) - 1
                        yield ThinkingStartEvent(content_index=block["index"],
                                                 partial=partial)
                        if thinking:
                            yield ThinkingDeltaEvent(content_index=block["index"], delta=thinking, partial=partial)
                    elif btype == "redacted_thinking":
                        partial.content.append(ThinkingContent(
                            thinking="", thinking_signature=cb.get("data"),
                            redacted=True))
                        block["index"] = len(partial.content) - 1
                    elif btype == "tool_use":
                        tool = ToolCall(id=cb.get("id", ""), name=cb.get("name", ""),
                                        arguments={})
                        partial.content.append(tool)
                        block["tool"] = tool
                        block["index"] = len(partial.content) - 1
                        yield ToolCallStartEvent(content_index=block["index"],
                                                 partial=partial)
                        if cb.get("input"):
                            block["json"] = json.dumps(cb["input"])
                            yield ToolCallDeltaEvent(content_index=block["index"],
                                                     delta=block["json"], partial=partial)
                elif etype == "content_block_delta":
                    delta = event.get("delta") or {}
                    dtype = delta.get("type")
                    ci = block.get("index")
                    if ci is None:
                        continue
                    if dtype == "text_delta" and isinstance(partial.content[ci], TextContent):
                        partial.content[ci].text += delta.get("text", "")
                        yield TextDeltaEvent(content_index=ci,
                                             delta=delta.get("text", ""),
                                             partial=partial)
                    elif dtype == "thinking_delta" and isinstance(partial.content[ci], ThinkingContent):
                        partial.content[ci].thinking += delta.get("thinking", "")
                        yield ThinkingDeltaEvent(content_index=ci,
                                                 delta=delta.get("thinking", ""),
                                                 partial=partial)
                    elif dtype == "signature_delta" and isinstance(partial.content[ci], ThinkingContent):
                        sig_piece = delta.get("signature") or ""
                        prev_sig = partial.content[ci].thinking_signature or ""
                        partial.content[ci].thinking_signature = prev_sig + sig_piece
                    elif dtype == "input_json_delta":
                        tool = block.get("tool")
                        if tool is not None:
                            block["json"] = block.get("json", "") + delta.get("partial_json", "")
                            yield ToolCallDeltaEvent(delta=delta.get("partial_json", ""),
                                                     content_index=ci, partial=partial)
                elif etype == "content_block_stop":
                    ci = block.get("index")
                    if ci is None:
                        continue
                    if block["type"] == "text" and isinstance(partial.content[ci], TextContent):
                        yield TextEndEvent(content_index=ci,
                                           content=partial.content[ci].text,
                                           partial=partial)
                    elif block["type"] == "thinking" and isinstance(partial.content[ci], ThinkingContent):
                        yield ThinkingEndEvent(content_index=ci,
                                               content=partial.content[ci].thinking,
                                               partial=partial)
                    elif block["type"] == "tool_use":
                        tool = block.get("tool")
                        if tool is not None:
                            tool.arguments = parse_tool_arguments(block.get("json", ""))
                            yield ToolCallEndEvent(content_index=ci,
                                                   tool_call=tool, partial=partial)

            if stop_reason is None:
                yield _error("error", STREAM_CUT_OFF)
                return
            partial.usage = _usage(counts)
            self.usage_known = all(type(counts.get(k)) is int and counts[k] >= 0
                                   for k in ("input_tokens", "output_tokens"))
            if stop_reason == "refusal":
                yield _error("error", "Claude declined this request" + (f": {declined}" if declined else ""))
                return
            if not started:
                yield AssistantStartEvent(partial=partial)
            reason = _STOP_REASONS.get(stop_reason, "stop")
            partial.stop_reason = reason  # type: ignore[assignment]
            yield AssistantDoneEvent(reason=reason, message=partial)  # type: ignore[arg-type]
        finally:
            bridge.cancel_flag.set()

    def complete(self, model: str, system: str, messages: list) -> AssistantMessage:
        """One whole reply, for callers that do not stream."""
        async def last_event():
            async for event in self.stream_response(model=model, system=system, messages=messages, tools=[]):
                last = event
            return last

        event = asyncio.run(last_event())
        if event.type == "error":
            raise RuntimeError(event.error.error_message)
        reply = event.message
        if not reply.text.strip():
            raise RuntimeError("the output limit was reached before the answer: raise `max_tokens`"
                               if reply.stop_reason == "length" else "the model sent an empty reply")
        return reply
