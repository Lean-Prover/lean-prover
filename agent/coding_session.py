"""Coding session substrate — Tau tau_coding/session.py port (Tau 37a9e43 src/tau_coding/session.py), lean-adapted.

``CodingSession.load(config)`` replicates Tau's load ordering:

    read_all(entries) -> repair (detach missing parents) -> trust ->
    discover resources (skills/templates/context) -> compose tools ->
    build system prompt -> AgentHarness(...)

Lean adappts: durable prove-loop sessions stay in the flat JSONL stream
(``agent/session/``); this class powers the generic Tau-style agent path
and the ``loop.run_agent_loop`` harness used by ``AgentHarness``.

``prove()`` is NOT replaced — the legacy repair loop stays authoritative for
theorem proving (``agent/prover_loop.py``); this facade is additive.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from .context_window import (
    ContextUsageEstimate,
    auto_compaction_threshold_for_context_window,
    estimate_context_usage,
)
from .folding import Room
from .harness import AgentHarness, AgentHarnessConfig
from .llm import context_window_tokens
from .messages import AgentMessage
from .models import provider_for_model
from .project_trust import project_inputs_trusted
from .provider import INVALID_ARGUMENTS, ModelProvider
from .provider_config import require_provider
from .providers import make_provider
from .resources import TauResourcePaths, discover_resources


@dataclass(slots=True)
class CodingSessionConfig:
    provider: ModelProvider | None = None
    model: str = "gpt-4o"
    provider_name: str = ""
    system: str | None = None
    cwd: Path = field(default_factory=Path.cwd)
    session_id: str | None = None
    resource_paths: TauResourcePaths | None = None
    tool_definitions: list[dict] | None = None
    max_turns: int | None = None
    trust_override: str | None = None  # "approve" | "decline"; None = saved decision
    extension_paths: tuple[Path, ...] = ()
    custom_prompt: str | None = None
    thinking_level: str = "off"
    before_tool_call: Callable | None = None
    messages: Sequence[AgentMessage] = ()  # of a conversation that goes on

    resolved_tools: list[dict] | None = None
    context_files: list[dict[str, str]] | None = None
    project_trusted: bool = True


@dataclass(frozen=True, slots=True)
class ModelChoice:
    """Model + provider binding selected at session start (tau ModelChoice)."""

    model: str
    provider: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"model": self.model, "provider": self.provider}


class CodingSession:
    def __init__(self, config: CodingSessionConfig, harness: AgentHarness) -> None:
        self.config = config
        self.harness = harness
        self.session_id = config.session_id
        self._model_choice = ModelChoice(model=config.model, provider=config.provider_name)
        self._pending_entries: list[Any] = []

    @classmethod
    async def load(cls, config: CodingSessionConfig) -> CodingSession:
        """Load-or-create a session, mirroring Tau session.py load ordering."""
        if os.environ.get("PROVER_NO_MODEL", "").strip().lower() in ("1", "true", "yes", "on"):
            raise ValueError("coding requires a model, disabled by PROVER_NO_MODEL")
        if config.session_id is None:
            config.session_id = uuid4().hex

        # 1. provider resolution (persisted configs > built-in defaults)
        provider = config.provider or _resolve_provider(config.provider_name, config.model)

        # 2. resource discovery (skills/templates/context) — lean additions.
        # An untrusted project contributes nothing to the prompt.
        config.project_trusted = (
            config.trust_override == "approve" if config.trust_override
            else project_inputs_trusted(config.cwd))
        resources = config.resource_paths or discover_resources(config.cwd)
        config.resource_paths = resources
        from .context import discover_project_context_with_diagnostics
        from .skills import load_skills_with_diagnostics

        context_files: list[dict[str, str]] = []
        skill_dirs: list[Path] = [d for d in resources.skills_dirs if d.exists()]
        if config.project_trusted:
            context_files, _ = discover_project_context_with_diagnostics(config.cwd)
            context_files = [item for item in context_files
                             if Path(item["path"]).resolve().is_relative_to(config.cwd.resolve())]
        else:
            skill_dirs = [d for d in skill_dirs if not d.is_relative_to(config.cwd / ".prover")]
        config.context_files = context_files
        skills, _ = load_skills_with_diagnostics(tuple(skill_dirs))
        skills = [s for s in skills if s.path is None or
                  any(s.path.resolve().is_relative_to(d.absolute()) for d in skill_dirs)]

        # 3. tool composition (tau create_coding_tools + lean prover tools)
        from .coding_tools import create_coding_tools
        from .tools import lean_tools, review_tools

        coding_tools = config.tool_definitions or create_coding_tools(config.cwd)
        config.resolved_tools = coding_tools + [
            {"name": t.name, "description": t.description, "parameters": t.parameters, "execute": t.execute}
            for t in [*lean_tools(config.cwd), *review_tools(config.cwd)]
        ]

        # 4. system prompt build (custom > builtin)
        from .system_prompt import build_system_prompt

        system = config.system or build_system_prompt(
            tools=config.resolved_tools,
            skills=skills,
            custom_prompt=config.custom_prompt,
            context_files=context_files,
        )
        config.system = system

        # 5. harness binding (tau: AgentHarness + attach_harness_listener)
        harness = AgentHarness(
            AgentHarnessConfig(
                provider=provider,
                model=config.model,
                system=system,
                tools=_harness_tools(config.resolved_tools),
                max_turns=config.max_turns,
                session_id=config.session_id,
                before_tool_call=_workspace_gate(config.cwd, config.before_tool_call or _acl_hook(config.cwd)),
                after_tool_call=_after_tool_call,
                room=_room_for(config.model),
            ),
            messages=config.messages,
        )
        return cls(config, harness)

    @property
    def model_choice(self) -> ModelChoice:
        return self._model_choice

    def set_model(self, model: str, provider: str = "") -> None:
        """Switch model, and provider if given. Raises ValueError for an unknown one."""
        name = provider or self.config.provider_name
        if provider or self.config.provider is None:
            self.harness.config.provider = _resolve_provider(name, model)
        self._model_choice = ModelChoice(model=model, provider=name)
        self.harness.config.model = model
        self.harness.config.room = _room_for(model)
        # Keep the session config in sync so the two never diverge.
        self.config.model = model
        self.config.provider_name = name

    def set_thinking_level(self, level: str) -> None:
        from .thinking import set_thinking_level as _set_global

        self.config.thinking_level = level
        # The provider path resolves thinking from the process override /
        # env, not from CodingSessionConfig.thinking_level, so mirror the
        # change into the global override or it would be a silent no-op.
        _set_global(level)

    @property
    def context_usage(self) -> ContextUsageEstimate | None:
        # Recompute on every read: harness.messages grows as the loop runs,
        # so a cached estimate would go stale and mislead compaction/usage.
        return estimate_context_usage(
            self.harness.config.system, list(self.harness.messages)
        )

    def append_custom_entry(self, kind: str, payload: dict[str, Any] | None = None) -> None:
        self._pending_entries.append({"type": "custom", "kind": kind, "payload": payload or {}})

    def drain_pending_entries(self) -> list[Any]:
        entries = self._pending_entries
        self._pending_entries = []
        return entries

    async def prompt(self, text: str):
        # Closed at once when the caller stops listening, so that the next prompt can start.
        async with contextlib.aclosing(self.harness.prompt(text)) as events:
            async for event in events:
                yield event

    def __getattr__(self, name: str) -> Any:
        # Delegate unknown attribute access to the harness (tau facade parity).
        return getattr(self.harness, name)


async def _after_tool_call(call, result, is_error):
    """Propagate tool-reported errors into the loop's is_error flag."""
    if result is not None and getattr(result, "is_error", False):
        return result, True
    return result, is_error


def _acl_hook(cwd: Path):
    """Resolve the coding loop's per-tool ACL gate (default before_tool_call)."""
    from .permissions import acl_before_tool_call

    return acl_before_tool_call(cwd=cwd)


def _workspace_gate(cwd: Path, authorize):
    """Keep file arguments, including secondary Lean files, in the project."""
    from .coding_tools import _resolve_workspace_path

    async def check(call):
        if INVALID_ARGUMENTS in call.arguments:
            # Incomplete JSON: let the tool report that, not the ACL gate.
            return False, ""
        for key in ("path", "against"):
            raw = call.arguments.get(key)
            if isinstance(raw, str):
                try:
                    _, error = _resolve_workspace_path(Path(raw).expanduser(), cwd)
                except (OSError, ValueError, RuntimeError) as exc:
                    return True, f"invalid {key}: {exc}"
                if error:
                    return True, error
        return await authorize(call)

    return check


def _room_for(model: str) -> Room:
    return Room(auto_compaction_threshold_for_context_window(context_window_tokens(model)))


def _resolve_provider(name: str, model: str):
    """The provider called ``name``, or the one ``prove`` would use for ``model``."""
    if not name:
        return make_provider(provider_for_model(model))
    return make_provider(require_provider(name))


class _HarnessTool:
    """Tool adapter matching run_agent_loop's contract.

    Wraps functions from a dict of arguments to a dict into Tau's async
    ``execute(call_id, arguments,
    signal, on_update)`` shape returning a result object whose ``.content``
    is a ``[TextContent]`` list and which carries ``details`` +
    ``added_tool_names`` for ``ToolResultMessage``.
    """

    def __init__(self, name: str, description: str, parameters: dict, fn) -> None:
        self.name = name
        self.description = description
        self.parameters = parameters
        self._fn = fn
        self._is_async = asyncio.iscoroutinefunction(fn)

    async def execute(self, call_id: str, arguments: dict, signal, on_update=None):
        import json

        from .messages import ImageContent, TextContent
        from .tools import ToolResult

        if INVALID_ARGUMENTS in arguments:
            text = ("The tool did not run: its arguments were not a complete JSON object. "
                    "They may have been cut off by the output limit; send them again, "
                    "long content in smaller parts.")
            return ToolResult(content=[TextContent(text=text)], details={}, is_error=True)  # type: ignore[arg-type]
        if self._is_async:
            result = await self._fn(arguments)
        else:
            result = await asyncio.to_thread(self._fn, arguments)
        if isinstance(result, dict):
            blocks: list = []
            if "content" in result or "output" in result:
                raw_text = result.get("content", result.get("output", ""))
                text = str(raw_text) if raw_text is not None else ""
            else:
                payload = {k: v for k, v in result.items() if k not in ("is_error", "image")}
                text = json.dumps(payload, ensure_ascii=False, default=str) if payload else ""
            if text or "image" not in result:
                blocks.append(TextContent(text=text))
            img = result.get("image")
            if isinstance(img, dict) and img.get("data") and img.get("mime"):
                blocks.append(ImageContent(data=str(img["data"]), mime_type=str(img["mime"])))
            details = {k: v for k, v in result.items() if k not in ("content", "output", "is_error")}
            is_error = bool(result.get("is_error", False))
            return ToolResult(content=blocks, details=details, is_error=is_error)  # type: ignore[arg-type]
        return ToolResult(content=[TextContent(text=str(result))], details={}, is_error=False)  # type: ignore[arg-type]


def _harness_tools(definitions: list[dict] | None) -> list:
    tools: list[_HarnessTool] = []
    for d in definitions or []:
        execute = d.get("execute")
        if execute is None:
            continue
        tools.append(
            _HarnessTool(
                name=str(d.get("name", "")),
                description=str(d.get("description", "")),
                parameters=dict(d.get("parameters") or {}),
                fn=execute,
            )
        )
    return tools
