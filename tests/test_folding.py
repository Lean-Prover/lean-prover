"""Long conversations: what is folded into a summary, and what the model gets to read then."""

from __future__ import annotations

import asyncio

from agent.context_window import estimate_context_usage
from agent.folding import INTRO, Room, fold, readable
from agent.harness import AgentHarness, AgentHarnessConfig
from agent.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from agent.provider_events import AssistantDoneEvent, AssistantErrorEvent
from agent.tools import AgentTool, ToolResult


def step(i: int, result: str = "x" * 4_000, *, said: str = "", failed: bool = False) -> list:
    call = ToolCall(id=f"c{i}", name="read", arguments={"path": f"F{i}.lean"})
    return [AssistantMessage(content=[ThinkingContent(thinking="hm", thinking_signature="s"), TextContent(text=said or f"Reading {i}."), call]),
            ToolResultMessage(tool_call_id=f"c{i}", tool_name="read", content=result, is_error=failed)]


def size(messages: list) -> int:
    return estimate_context_usage("", messages).total_tokens


def test_what_was_said_stays_and_old_results_go() -> None:
    messages = [UserMessage(content="Prove the theorem in Work.lean"), *step(1, "no such file", failed=True)]
    messages += [m for i in range(2, 12) for m in step(i)]
    messages += [UserMessage(content="Now the other one"), *step(12), *step(13)]
    folded = fold(messages, 8_000)
    first, latest = folded[0], folded[1:]
    assert isinstance(first, CompactionSummaryMessage) and first.tokens_before == size(messages) > 12_000
    assert size(readable(folded)) < 6_500
    assert first.summary.startswith("<user>\nProve the theorem in Work.lean\n</user>\n<you>\nReading 1.\n</you>\n<call>\n"
                                    'read {"path": "F1.lean"}\nfailed: no such file\n</call>')
    assert "x" * 200 not in first.summary
    # Whole steps from the end, as they were, without thinking.
    assert [m.role for m in latest] == ["assistant", "toolResult", "user", *["assistant", "toolResult"] * 2]
    assert latest[-2].tool_calls[0].id == "c13" and latest[-1] == messages[-1]
    assert not any(part.type == "thinking" for m in latest if m.role == "assistant" for part in m.content)


def test_folding_again_keeps_the_task_and_the_order() -> None:
    messages = [UserMessage(content="The task <with> \n\n two paragraphs")]
    for round_ in range(6):
        messages += [m for i in range(10) for m in step(100 * round_ + i, said=f"Step {round_}.{i}" + " because" * 60)]
        messages.append(UserMessage(content=f"Next {round_}"))
        messages = fold(messages, 6_000)
        assert size(messages) < 5_000
    summary = messages[0].summary
    assert summary.count("<user>") >= 6 and summary.startswith("<user>\nThe task <with> \n\n two paragraphs\n</user>")
    assert summary.index("Next 0") < summary.index("Next 1") < summary.index("Next 4")
    assert "Step 5." in summary and "Step 0." not in summary       # the latest words of the model are worth more
    assert messages[-1].text == "Next 5"


def test_one_long_message_is_cut() -> None:
    log = "start " + "error " * 20_000 + " end"
    folded = fold([UserMessage(content="What is this?"), AssistantMessage(content="Show me."), UserMessage(content=log)], 4_000)
    assert size(folded) < 3_500 and folded[-1].text.startswith("start ") and folded[-1].text.endswith(" end")
    assert "What is this?" in folded[0].summary and "Show me." in folded[0].summary
    assert fold([UserMessage(content="short"), AssistantMessage(content="yes")], 4_000) == []


def test_nobody_speaks_twice_in_a_row() -> None:
    """The chat templates of some local models refuse that."""
    read = readable([CompactionSummaryMessage(summary="<user>\nA\n</user>", tokens_before=9), UserMessage(content="B"),
                     UserMessage(content=[TextContent(text="C")]), AssistantMessage(content="D"), UserMessage(content="E")])
    assert [m.role for m in read] == ["user", "assistant", "user"]
    assert read[0].text.startswith(INTRO) and read[0].text.endswith("BC")


class Scripted:
    """A provider whose context holds `window` tokens. It asks for a file until it is told `done`."""

    def __init__(self, window: int, steps: int, refuse: str = "This model's maximum context length is {} tokens") -> None:
        self.window, self.steps, self.refuse, self.seen = window, steps, refuse, []

    async def stream_response(self, *, system, messages, **_rest):
        used = estimate_context_usage(system, messages).total_tokens
        self.seen.append(messages)
        if used > self.window:
            yield AssistantErrorEvent(reason="error", error=AssistantMessage(stop_reason="error", error_message=self.refuse.format(self.window)))
            return
        self.steps -= 1
        reply = step(self.steps)[0] if self.steps >= 0 else AssistantMessage(content="All read.")
        yield AssistantDoneEvent(reason="toolUse" if self.steps >= 0 else "stop", message=reply)


def answer(harness: AgentHarness, text: str) -> list:
    async def collect() -> list:
        return [event async for event in harness.prompt(text)]

    return [e.message for e in asyncio.run(collect()) if e.type == "message_end"]


def harness_for(provider: Scripted, limit: int | None) -> AgentHarness:
    async def read(_id, _args, _signal, _on_update=None):
        return ToolResult(content=[TextContent(text="y" * 3_000)], details={})

    tool = AgentTool(name="read", description="Read a file", parameters={"type": "object"}, execute=read)
    return AgentHarness(AgentHarnessConfig(provider=provider, model="m", system="Be brief.", tools=[tool], room=Room(limit)))


def test_a_long_answer_folds_seldom_and_only_adds_in_between() -> None:
    provider = Scripted(window=8_000, steps=40)
    ends = answer(harness := harness_for(provider, 7_000), "Read everything")
    assert ends[-1].text == "All read." and not any(getattr(m, "error_message", None) for m in ends)
    folds = sum(m.role == "compactionSummary" for m in ends)
    assert 3 <= folds <= 12
    # Between two folds every request begins with the one before, which keeps the provider's cache.
    grown = sum(later[:len(earlier)] == earlier for earlier, later in zip(provider.seen, provider.seen[1:], strict=False))
    assert grown == len(provider.seen) - 1 - folds
    for request in provider.seen:
        calls = [c.id for m in request if m.role == "assistant" for c in m.tool_calls]
        assert calls == [m.tool_call_id for m in request if m.role == "toolResult"]
        assert "Read everything" in request[0].text
    assert harness.messages[0].role == "compactionSummary"


def test_a_smaller_window_than_expected_is_learned() -> None:
    provider = Scripted(window=6_000, steps=12)
    harness = harness_for(provider, 100_000)
    ends = answer(harness, "Read everything")
    refused = [m for m in ends if getattr(m, "error_message", None)]
    assert ends[-1].text == "All read." and len(refused) == 1
    assert harness.config.room.limit < 6_000
    provider.steps = 12
    assert not any(getattr(m, "error_message", None) for m in answer(harness, "Once more"))


def test_other_errors_end_the_answer() -> None:
    provider = Scripted(window=1, steps=3, refuse="invalid api key")
    assert [m.role for m in answer(harness_for(provider, 7_000), "Hi")] == ["user", "assistant"] and len(provider.seen) == 1
    provider = Scripted(window=1, steps=3)                     # not even the first words fit
    assert len(answer(harness_for(provider, 7_000), "Hi")) == 2 and len(provider.seen) == 1
