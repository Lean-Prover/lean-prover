"""Event protocol for the proof loop.

Every state change in `loop.prove()` flows through a single `emit()` path as
a self-describing record:

    {"t": 1730000000.123, "event": "build", "step": 3, "diagnostics": 2, ...}

Three consumers, one stream:
- `trace`   — kept in memory, embedded in Result and report JSON
- session   — JSONL under ~/.prover/sessions/ (agent/session.py)
- `on_event` — live callback (TUI), see agent/tui.py

The CLI renders records with `format()`; the TUI renders the same records in
its own way. The loop itself prints nothing.
"""

from __future__ import annotations

import time


def record(event: str, **payload) -> dict:
    """Build a self-describing event record."""
    return {"t": time.time(), "event": event, **payload}


def counterexample(refutation: dict) -> str:
    """The values that make a statement false, in words."""
    values = ", ".join(f"{name} = {value}" for name, value in refutation.get("values", []))
    return f"counterexample {values}" if values else "it contradicts itself"


def findings(result: dict) -> list[tuple[str, str]]:
    """What a finished run leaves behind, as (title, text) pairs: the proof, or
    why the statement is false, or how far the best attempt got."""
    if result.get("proved"):
        shown = [("Proof", result.get("proof"))]
    elif refutation := result.get("refutation"):
        shown = [("Refutation", refutation.get("lean") or counterexample(refutation))]
    else:
        shown = [("Problem", result.get("error")), ("Best attempt", result.get("best_attempt")),
                 ("Still open", result.get("open_goals"))]
    return [(title, str(text).strip("\n")) for title, text in shown if text]


def one_line(tactic: object, limit: int = 100) -> str:
    """A tactic block on one line."""
    text = "; ".join(line.strip() for line in str(tactic).splitlines() if line.strip())
    return text if len(text) <= limit else f"{text[:limit]}..."


def result_summary(rec: dict) -> str:
    """Plain-text summary line for a ``result`` record.

    Single source of truth for the PROVED/FAILED/stopped wording, shared by
    the CLI ``format`` path and any other consumer (avoids drift).
    """
    secs = rec.get("seconds", 0.0)
    steps = rec.get("steps", 0)
    if rec.get("stopped"):
        return f"stopped by user ({secs:.1f}s)"
    if rec.get("proved"):
        return f"PROVED ∎ ({steps} step{'' if steps == 1 else 's'}, {secs:.1f}s)"
    if rec.get("refutation"):
        return f"FALSE: {counterexample(rec['refutation'])} ({secs:.1f}s)"
    if rec.get("error"):
        return f"STOPPED: {rec['error'].splitlines()[0]} ({secs:.1f}s)"
    return f"FAILED after {steps} steps ({secs:.1f}s)"


def format(rec: dict) -> str | None:
    """Human-readable line for a record, or None if it shouldn't be printed."""
    ev = rec.get("event")
    if ev == "start":
        name = f"{rec['problem_id']}: " if rec.get("problem_id") else ""
        return f"start: {name}{' '.join(str(rec.get('statement', '')).split())[:70]} (up to {rec.get('max_steps')} steps)"
    if ev == "hammer":
        if rec.get("tactic") == "automation":            # every tactic at once, and none was enough
            return "  Lean's automation alone does not prove it"
        mark = "✓" if rec.get("ok") else "✗"
        return f"  [hammer {rec['i']}/{rec['total']}] `{one_line(rec['tactic'])}` {mark}"
    if ev == "resume_warning":
        changed = rec.get("changed") or []
        labels = [key for key in ("statement", "project", "toolchain") if key in changed]
        subject = " and ".join(filter(None, [", ".join(labels[:-1]), *labels[-1:]]))
        return (f"  Resume warning — the {subject or 'inputs'} changed since the last attempt. "
                "Review the earlier diagnostics and tactics.")
    if ev == "resume":
        branch = f" at turn {rec['branch_at']}" if rec.get("branch_at") is not None else ""
        return (f"  resumed session {rec.get('session_id')} "
                f"({rec.get('seed_turns')} turns seeded){branch}")
    if ev == "llm_start":
        return "  asking the model"
    if ev == "build":
        if rec.get("ok"):
            return None  # the proved record carries the good news
        summary = str(rec.get("summary", ""))[:70]
        return f"  [step {rec['step']}] {rec['diagnostics']} diagnostics — {summary}"
    if ev == "goals":
        first = str(rec.get("goals", "")).strip().splitlines()
        return f"  [step {rec['step']}] goal: {first[0] if first else ''}"
    if ev == "llm_request":
        return None
    if ev == "refuted":
        return f"  this statement is false: {counterexample(rec)}"
    if ev == "plan_lemmas":
        return f"  {len(rec.get('proven') or [])} helper lemmas proved"
    if ev == "extend":
        return f"  still making progress: {rec.get('to_steps', 0) - rec.get('from_steps', 0)} more steps"
    if ev == "replan":
        return f"  [step {rec['step']}] no progress, asking for a different idea"
    if ev == "compaction":
        return "  [compaction] folded old turns into a failed-attempts summary"
    if ev == "llm_response":
        return f"  [step {rec['step']}] LLM replied ({rec.get('tokens', '?')} tokens)"
    if ev == "llm_error":
        return f"  [step {rec['step']}] {str(rec.get('error', ''))[:100]}"
    if ev == "result":
        return f"  {result_summary(rec)}"
    return None


try:
    from typing import Annotated, Literal, TypeAlias

    from pydantic import Field

    from .messages import AgentMessage, ToolResultMessage, WireModel
    from .provider_events import AssistantMessageEvent
    from .tools import AgentToolResult
    from .types import JSONValue

    class AgentStartEvent(WireModel):
        type: Literal["agent_start"] = "agent_start"

    class AgentEndEvent(WireModel):
        type: Literal["agent_end"] = "agent_end"
        messages: list[AgentMessage] = Field(default_factory=list)  # type: ignore

    class TurnStartEvent(WireModel):
        type: Literal["turn_start"] = "turn_start"

    class TurnEndEvent(WireModel):
        type: Literal["turn_end"] = "turn_end"
        message: AgentMessage  # type: ignore
        tool_results: list[ToolResultMessage] = Field(default_factory=list)  # type: ignore

    class MessageStartEvent(WireModel):
        type: Literal["message_start"] = "message_start"
        message: AgentMessage  # type: ignore

    class MessageUpdateEvent(WireModel):
        type: Literal["message_update"] = "message_update"
        message: AgentMessage  # type: ignore
        assistant_message_event: AssistantMessageEvent = Field(serialization_alias="assistantMessageEvent")  # type: ignore

    class MessageEndEvent(WireModel):
        type: Literal["message_end"] = "message_end"
        message: AgentMessage  # type: ignore

    class ToolExecutionStartEvent(WireModel):
        type: Literal["tool_execution_start"] = "tool_execution_start"
        tool_call_id: str
        tool_name: str
        args: dict[str, JSONValue] = Field(default_factory=dict)  # type: ignore

    class ToolExecutionUpdateEvent(WireModel):
        type: Literal["tool_execution_update"] = "tool_execution_update"
        tool_call_id: str
        tool_name: str
        args: dict[str, JSONValue] = Field(default_factory=dict)  # type: ignore
        partial_result: AgentToolResult  # type: ignore

    class ToolExecutionEndEvent(WireModel):
        type: Literal["tool_execution_end"] = "tool_execution_end"
        tool_call_id: str
        tool_name: str
        result: AgentToolResult  # type: ignore
        is_error: bool

    AgentEvent: TypeAlias = Annotated[  # type: ignore
        AgentStartEvent
        | AgentEndEvent
        | TurnStartEvent
        | TurnEndEvent
        | MessageStartEvent
        | MessageUpdateEvent
        | MessageEndEvent
        | ToolExecutionStartEvent
        | ToolExecutionUpdateEvent
        | ToolExecutionEndEvent,
        Field(discriminator="type"),
    ]
except Exception as exc:  # noqa: BLE001 — typed-event layer is optional
    # The flat dict event stream still works everywhere; only the typed
    # pydantic AgentEvent union is unavailable. Surface it instead of silently
    # degrading the type layer.
    import warnings

    warnings.warn(
        f"agent.events typed-event layer unavailable ({exc!r}); "
        "flat event records still work as plain dicts",
        RuntimeWarning,
        stacklevel=1,
    )
