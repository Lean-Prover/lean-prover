"""OpenAI Responses adapter. Replay transcript items without server-side storage."""

from __future__ import annotations

from types import SimpleNamespace

from .. import settings
from ..thinking import reasoning_effort_for_level, thinking_level_from_env
from .openai_compatible import OpenAICompatibleProvider


def response_kwargs(model: str, system: str, messages: list[dict], tools: list[dict]) -> dict:
    items = []
    for turn in messages:
        if turn["role"] == "tool":
            items.append({"type": "function_call_output", "call_id": turn["tool_call_id"],
                          "output": turn["content"]})
            continue
        if turn.get("content"):
            items.append({"role": turn["role"], "content": turn["content"]})
        for call in turn.get("tool_calls") or ():
            items.append({"type": "function_call", "call_id": call["id"], **call["function"]})
    body = {"model": model, "instructions": system, "input": items,
            "max_output_tokens": settings.max_output_tokens(), "store": False}
    if tools:
        body["tools"] = [{"type": "function", **tool["function"], "strict": False} for tool in tools]
    level = thinking_level_from_env()
    if level != "off":
        body["reasoning"] = {"effort": reasoning_effort_for_level(level)}
    return body


def _chunk(*, text=None, calls=None, finish=None, response=None):
    """Map Responses events onto the shared stream assembler's delta contract."""
    usage = getattr(response, "usage", None)
    delta = SimpleNamespace(content=text, tool_calls=calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish)],
        id=getattr(response, "id", None),
        model=getattr(response, "model", None),
        usage=SimpleNamespace(prompt_tokens=usage.input_tokens, completion_tokens=usage.output_tokens)
        if usage else None,
    )


class ResponsesProvider(OpenAICompatibleProvider):
    api = "openai-responses"

    def _stream(self, model, messages, tools):
        kwargs = response_kwargs(model, messages[0]["content"], messages[1:], tools)
        return self._client_for(model).responses.create(stream=True, **kwargs)

    def _chunks(self, stream):
        # A partial function call must never be executed. Release arguments only
        # once the provider supplies its completed list of output items.
        text_seen = False
        for event in stream:
            if event.type == "response.output_text.delta":
                text_seen = True
                yield _chunk(text=event.delta)
            elif event.type in ("error", "response.failed", "response.incomplete"):
                raise RuntimeError(f"Responses request ended with {event.type}")
            elif event.type == "response.refusal.delta":
                raise RuntimeError("The model declined this request")
            elif event.type == "response.completed":
                response = event.response
                if not text_seen and response.output_text:
                    yield _chunk(text=response.output_text)
                    text_seen = True
                calls = [SimpleNamespace(index=i, id=item.call_id, function=item)
                         for i, item in enumerate(response.output) if item.type == "function_call"]
                if not calls and not text_seen:
                    raise RuntimeError("The model sent an empty reply")
                yield _chunk(calls=calls, finish="tool_calls" if calls else "stop", response=response)
                return
