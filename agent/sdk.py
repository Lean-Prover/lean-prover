"""Public Python interface to the same tools as MCP, with cooperative cancellation."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from .operations import Inspection

VERSION = "1"


def capabilities() -> dict:
    """Return a private copy of the catalog, without reading any credentials."""
    from .mcp import SERVER_INFO, TOOLS

    return deepcopy({"schema_version": VERSION, "server": SERVER_INFO, "tools": [
        {**spec, "effects": spec["_meta"]["effects"]} for spec in TOOLS
    ]})


def _server_capabilities() -> dict:
    """Describe the permission ceiling of this running server, preserving the static SDK catalog."""
    from .provider_config import models_disabled
    from .session.flat import recording_disabled

    info = capabilities()
    disabled = models_disabled()
    hidden = {"session"} if recording_disabled() else set()
    for tool in info["tools"]:
        properties = tool["inputSchema"]["properties"]
        denied = hidden
        if disabled and "use_model" in properties:
            properties["use_model"].update(default=False, enum=[False])
            denied = hidden | {"model", "optional_model"}
        effects = [effect for effect in tool["effects"] if effect not in denied]
        tool["_meta"]["effects"] = tool["effects"] = effects
    return info


def definitions(dialect: str) -> list[dict]:
    """Function definitions for model clients that implement their own tool loop."""
    if dialect not in ("anthropic", "openai", "responses"):
        raise ValueError("expected anthropic, openai or responses")
    tools = []
    for tool in capabilities()["tools"]:
        metadata = {"name": tool["name"], "description": tool["description"]}
        if dialect == "anthropic":
            tools.append({**metadata, "input_schema": tool["inputSchema"]})
        else:
            function = {**metadata, "parameters": tool["inputSchema"], "strict": False}
            tools.append({"type": "function", **(function if dialect == "responses" else {"function": function})})
    return tools


def call(name: str, arguments: dict | None = None, *, workspace: Path | None = None,
         cancelled: Callable[[], bool] = lambda: False,
         progress: Callable[[str], None] = lambda _: None, request_id: str | None = None) -> dict:
    """Run one operation. ok describes tool execution. Check result for the proof outcome."""
    from .mcp import _call_tool

    started = time.monotonic()
    data = {"id": request_id or uuid4().hex, "schema_version": VERSION, "tool": name}
    if arguments is None:
        arguments = {}
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return {**data, "ok": False, "error": "expected a tool name and a JSON object"}
    result, failed = _call_tool(name, dict(arguments), progress, cancelled, workspace=workspace)
    try:
        json.dumps(result, allow_nan=False)
    except (TypeError, RecursionError, ValueError):
        result, failed = {"error": "invalid tool result"}, True
    data.update(ok=not failed, elapsed_ms=round(1000 * (time.monotonic() - started)), result=result)
    if failed:
        data["error"] = result.get("error") or result.get("reason") or "tool failed"
    return data


def prove(statement: str, *, max_steps: int = 20, use_model: bool = False, hint: str = "",
          seconds: int | None = None, token_budget: int | None = None, statement_sha256: str | None = None,
          max_model_calls: int | None = None, cost_budget_usd: float | None = None,
          reserve_input: bool | None = None, **options) -> dict:
    args = {"statement": statement, "max_steps": max_steps, "use_model": use_model, "hint": hint,
            "seconds": seconds, "token_budget": token_budget, "statement_sha256": statement_sha256,
            "max_model_calls": max_model_calls, "cost_budget_usd": cost_budget_usd, "reserve_input": reserve_input}
    return call("prove_theorem", {k: v for k, v in args.items() if v is not None}, **options)


def check(path: str, *, against: str | None = None, **options) -> dict:
    return call("check_file", {"path": path, **({"against": against} if against else {})}, **options)


def matches_theorem_reply(check: dict, source_sha256: str, spec_sha256: str) -> bool:
    """Check a fresh local response under the standard axiom policy. Never import a verdict."""
    from .proofkit.report import matches_theorem_reply as matches

    return matches(check, source_sha256, spec_sha256)


def matches_portable_reply(report: dict, source_sha256: str, spec_sha256: str, revision: str, *,
                           expected_targets: tuple[str, ...] | None = None) -> bool:
    """Check consistency of a fresh portable report. Stored results always need replay."""
    from .proofkit.report import matches_portable_reply as matches

    return matches(report, source_sha256, spec_sha256, revision, expected_targets=expected_targets)


def fill(path: str, *, write: bool = False, use_model: bool = False, hint: str | None = None,
         max_steps: int | None = None, seconds: int | None = None, token_budget: int | None = None,
         max_model_calls: int | None = None, cost_budget_usd: float | None = None,
         reserve_input: bool | None = None, **options) -> dict:
    args = {"path": path, "write": write, "use_model": use_model, "hint": hint, "max_steps": max_steps,
            "seconds": seconds, "token_budget": token_budget, "max_model_calls": max_model_calls,
            "cost_budget_usd": cost_budget_usd, "reserve_input": reserve_input}
    return call("fill_gaps", {k: v for k, v in args.items() if v is not None}, **options)


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Client-held scratch text. Branches never change the original or each other."""

    workspace: Path
    path: str
    base_sha256: str
    source: str
    _inspection: Inspection | None = field(default=None, compare=False, repr=False)

    @classmethod
    def open(cls, path: str, *, workspace: Path | None = None) -> Snapshot:
        from .mcp import _acl_denies
        from .operations import digest

        root = (workspace or Path.cwd()).resolve(strict=True)
        target = (root / path).resolve(strict=True)
        if not target.is_relative_to(root) or target.suffix != ".lean" or not target.is_file():
            raise ValueError("expected a Lean file in the workspace")
        if _acl_denies("read", {"path": str(target)}, root):
            raise PermissionError("read denied")
        text = target.read_bytes().decode()
        return cls(root, str(target.relative_to(root)), digest(text), text)

    def branch(self, source: str) -> Snapshot:
        return replace(self, source=source)

    @contextmanager
    def session(self):
        """Share a private Lean language server among this view and its branches."""
        from .operations import Inspection

        path = (self.workspace / self.path).resolve(strict=True)
        if not path.is_relative_to(self.workspace) or path.suffix != ".lean":
            raise ValueError("expected a Lean file in the workspace")
        inspection = Inspection(path, self.base_sha256)
        try:
            yield replace(self, _inspection=inspection)
        finally:
            inspection.close()

    def _call(self, name: str, **arguments) -> dict:
        params = {"path": self.path, "source": self.source, "base_sha256": self.base_sha256, **arguments}
        if self._inspection is not None and name == "inspect_position":
            with self._inspection.bind():
                return call(name, params, workspace=self.workspace)
        return call(name, params, workspace=self.workspace)

    def inspect(self, line: int, column: int, action: str = "goals", *,
                end_line: int | None = None, end_column: int | None = None,
                encoding: str = "unicode", new_name: str | None = None) -> dict:
        extras = {"end_line": end_line, "end_column": end_column, "new_name": new_name}
        return self._call("inspect_position", line=line, column=column, action=action, encoding=encoding,
                          **{k: v for k, v in extras.items() if v is not None})

    def diagnostics(self, seconds: int = 120) -> dict:
        return self._call("diagnostics", seconds=seconds)

    def with_edit(self, inspection: dict, *, action_index: int = 0) -> Snapshot:
        """Preview a single-file rename or code action from inspect(). Never runs commands."""
        from .lsp import apply_text_edits, file_uri
        from .operations import digest

        current = Snapshot.open(self.path, workspace=self.workspace)
        if current.base_sha256 != self.base_sha256:
            raise ValueError("source changed since snapshot")
        uri = file_uri(self.workspace / self.path)
        try:
            response = inspection["result"]
            if (not inspection["ok"] or response["base_sha256"] != self.base_sha256
                    or response["sha256"] != digest(self.source)):
                raise ValueError("edit requires the same snapshot revision")
            if response["action"] == "rename":
                edit = response["result"]
            elif response["action"] == "actions":
                edit = response["result"][action_index]["edit"]
            else:
                raise ValueError("expected a rename or code action")
            if set(edit) == {"changes"} and set(edit["changes"]) == {uri}:
                edits = edit["changes"][uri]
            elif set(edit) == {"documentChanges"} and len(edit["documentChanges"]) == 1:
                change = edit["documentChanges"][0]
                document = change["textDocument"]
                if ("kind" in change or document["uri"] != uri
                        or document.get("version") not in (None, response["document_version"])):
                    raise ValueError("expected edits to this document version")
                edits = change["edits"]
            else:
                raise ValueError("only edits to a single file are supported")
            if not isinstance(edits, list) or not edits:
                raise ValueError("no text edits")
            return self.branch(apply_text_edits(self.source, edits))
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("missing or unsupported text edits") from exc

    def review(self, *, dependents: bool = False, repair_declaration: str | None = None) -> dict:
        options = {"dependents": True} if dependents else {}
        if repair_declaration:
            options["repair_declaration"] = repair_declaration
        return self._call("review_patch", **options)
