"""Additional project operations exposed through the shared tool catalog."""

from __future__ import annotations

import hashlib
import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import check, fill, lean, leantool, refactor, shorten, steps
from .mcp_files import _lean_file
from .proofkit.modules import FileRevision, current, observe_project


def _tool(name, description, properties, *required):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": list(required),
    }}


_STR = {"type": "string"}
_PATH = {"path": {"type": "string", "description": "Lean file relative to the workspace"}}
_POS = {"line": {"type": "integer", "minimum": 1}, "column": {"type": "integer", "minimum": 1}}
_SECONDS = {"type": "integer", "minimum": 1, "maximum": 900}
_INSPECT = ("goals", "term", "hover", "definition", "references", "symbols", "completion", "actions", "rename")
TOOLS = [
    refactor.TOOL,
    _tool("proof_steps", "Show source, goals, errors and proof-term premises for each tactic row.",
          {**_PATH, "line": _POS["line"], "declaration": _STR}, "path"),
    _tool("shorten_proofs", "Preview shorter Lean-checked proofs without editing the file.",
          {**_PATH, "declaration": _STR, "seconds": _SECONDS}, "path"),
    _tool("formalize", "Draft a Lean statement for human review. This does not prove it.",
          {"text": _STR, "max_attempts": {"type": "integer", "minimum": 1, "maximum": 10}}, "text"),
    _tool("inspect_position", "Query Lean LSP. Line and column start at 1. Positions in the result use LSP units.",
          {**_PATH, **_POS, "action": {"type": "string", "enum": list(_INSPECT)},
           "source": _STR, "new_name": _STR, "base_sha256": _STR,
           "end_line": _POS["line"], "end_column": _POS["column"], "encoding": {"type": "string", "enum": ["unicode", "utf16"]}},
          "path", "action"),
    _tool("diagnostics", "Compile the file or an in-memory revision in project context. Returns messages, not a proof audit.",
          {**_PATH, "source": _STR, "base_sha256": _STR, "seconds": _SECONDS}, "path"),
    _tool("review_patch", "Check proposed file text against the saved specification. Returns a diff and receipt, never writes.",
          {**_PATH, "source": _STR, "base_sha256": _STR,
           "dependents": {"type": "boolean", "description": "Rebuild transitive importers in the built Lake project."},
           "repair_declaration": {"type": "string", "description": "Named theorem with one broken tactic in the original file."}},
          "path", "source"),
    _tool("build_project", "Run lake build for a workspace project and refresh workers.",
          {"path": _STR, "seconds": _SECONDS}, "path"),
    _tool("compare_challenge", "Run the installed Lake comparator with the project's challenge configuration.",
          {"path": _STR, "seconds": _SECONDS}, "path"),
    _tool("code_mode", "Run a bounded Prover script. Use assignments, tool(name, args), search(text), indexing and list comprehensions. End with a result expression.",
          {"script": _STR}, "script"),
    _tool("workflow", "Run a bounded sequence of tool calls with optional references to earlier results.",
          {"steps": {"type": "array", "minItems": 1, "maxItems": 16, "items": {"type": "object",
                     "properties": {"name": _STR, "arguments": {"type": "object"}}, "required": ["name"]}}}, "steps"),
]


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Inspection:
    """One SDK owner's LSP process. Only bound during an individual tool call."""

    def __init__(self, path: Path, base: str):
        self.path, self.base = path, base
        self.root = leantool.find_root(path)
        self.policy = os.getenv("PROVER_SANDBOX")
        self.build = None
        self.client = None
        self.closed = False
        self.lock = threading.RLock()

    def close(self):
        with self.lock:
            self.closed = True
            if self.client:
                self.client.close()
                self.client = None

    @contextmanager
    def bind(self):
        token = _active.set(self)
        try:
            yield
        finally:
            _active.reset(token)


_active: ContextVar[Inspection | None] = ContextVar("active_inspection", default=None)


@contextmanager
def _document(path: Path, base: str):
    from .lsp import LeanLSP

    session = _active.get()
    root = leantool.find_root(path)
    if session is None:
        with LeanLSP(root, path) as client:
            yield client
        return
    with session.lock:
        if session.closed:
            raise ValueError("inspection session closed")
        if ((session.path, session.base, session.root) != (path, base, root)
                or session.policy != os.getenv("PROVER_SANDBOX")):
            session.close()
            raise ValueError("inspection session invalidated by project or sandbox change")
        current = leantool.build_state(root)
        if session.client and current != session.build:
            session.client.close()
            session.client = None
        if session.client is None:
            session.client = LeanLSP(root, path)
            session.build = current
        yield session.client
        if current != leantool.build_state(root):
            session.client.close()
            session.client = None
            raise ValueError("project rebuilt during inspection, retry")


def _inspect(path: Path, args: dict) -> dict:
    action = args["action"]
    methods = {"term": "$/lean/plainTermGoal", "definition": "textDocument/definition",
               "hover": "textDocument/hover", "symbols": "textDocument/documentSymbol",
               "references": "textDocument/references", "completion": "textDocument/completion",
               "actions": "textDocument/codeAction", "rename": "textDocument/rename"}
    disk = path.read_bytes().decode()
    if args.get("base_sha256", digest(disk)) != digest(disk):
        if session := _active.get():
            session.close()
        raise ValueError("source changed since snapshot")
    source = args.get("source", disk)
    lines = source.split("\n")

    def position(prefix: str) -> dict:
        line, column = args.get(prefix + "line", 1) - 1, args.get(prefix + "column", 1) - 1
        if line >= len(lines):
            raise ValueError("line outside file")
        row = lines[line].removesuffix("\r")
        if args.get("encoding") == "utf16":
            encoded = row.encode("utf-16-le")
            if column * 2 > len(encoded):
                raise ValueError("column outside line")
            encoded[:column * 2].decode("utf-16-le")
        else:
            if column > len(row):
                raise ValueError("column outside line")
            column = len(row[:column].encode("utf-16-le")) // 2
        return {"line": line, "character": column}

    pos = position("")
    if ("end_line" in args) != ("end_column" in args):
        raise ValueError("end_line and end_column must be provided together")
    end = position("end_") if "end_line" in args else pos
    if tuple(end.values()) < tuple(pos.values()):
        raise ValueError("end position precedes start")
    with _document(path, digest(disk)) as client:
        if not client.open_file():
            raise ValueError("Lean language server unavailable")
        if source != getattr(client, "source", disk):
            client.update(source)
        if getattr(client, "source", source) != source:
            raise ValueError("Lean did not open the requested revision")
        version, messages = client.diagnostics() if hasattr(client, "diagnostics") else (None, [])
        focused = [m for m in messages if "line" not in args or (
            m["range"]["start"]["line"] <= end["line"] and m["range"]["end"]["line"] >= pos["line"])]
        if action == "goals":
            result = client.goals(**pos)
            if "end_line" in args:
                result = {"before": result, "after": client.goals(**end)}
        else:
            params = {"textDocument": {"uri": client.uri}}
            if action == "actions":
                params.update(range={"start": pos, "end": end}, context={"diagnostics": focused})
            elif action != "symbols":
                params["position"] = pos
            if action == "references":
                params["context"] = {"includeDeclaration": True}
            if action == "rename":
                if not args.get("new_name"):
                    raise ValueError("rename requires new_name")
                params["newName"] = args["new_name"]
            answer = client._request(methods[action], params)
            if not answer or "error" in answer:
                raise ValueError(str((answer or {}).get("error", "Lean did not answer")))
            result = answer["result"]
        if version is not None and not client.has_revision(source, version):
            raise ValueError("Lean lost the requested document revision")
    if path.read_bytes() != disk.encode():
        if session := _active.get():
            session.close()
        raise ValueError("source changed during inspection")
    return {"action": action, "result": result, "sha256": digest(source), "position": pos,
            "base_sha256": digest(disk), "end": end, "document_version": version,
            "encoding": "utf16", "diagnostics": focused, "diagnostic_count": len(messages)}


def review(path: Path, source: str, base: str | None = None, repair: str | None = None) -> dict:
    """Always derive verification evidence from the current file and candidate."""
    revision = FileRevision.capture(path)
    original = revision.data.decode()
    if base is not None and digest(original) != base:
        raise ValueError("source changed since preview")
    project = leantool.open_project(path)
    before = check.receipt(project, path)
    watched = observe_project(project.root, source, original)

    def unchanged() -> bool:
        return (check.receipt(project, path) == before and current(project.root, watched)
                and revision.current())

    setup = leantool.file_setup(project, path)
    if not unchanged():
        raise ValueError("source or project changed during setup")
    with project.workdir() as folder:
        reference = path
        if repair:
            reference = folder / "RepairSpec.lean"
            stub = refactor.repair_spec(project, path, setup, folder, original, repair)
            reference.write_bytes(stub.encode())
        spec = check.compile_spec(project, reference, setup, folder, 300)
        if not spec.written():
            raise ValueError("no named declarations to compare")
        candidate = folder / "Candidate.lean"
        candidate.write_bytes(source.encode())
        report = check.verify(project, candidate, setup, folder, spec=spec)
    if not unchanged():
        raise ValueError("source changed during verification")
    report.file, report.receipt = str(path), before
    return {**({"repair_declaration": repair} if repair else {}), "path": str(path), "source": source,
            "ok": report.ok, "check": report.as_dict(), "base_sha256": digest(original),
            "sha256": digest(source), "diff": fill.diff(path.name, original, source), "written": False}


def handle(name, args, progress, stop, workspace):
    if name in ("workflow", "code_mode"):
        from .workflow import execute

        return execute(args, workspace, progress, stop)
    if name == "formalize":
        from .formalize import formalize
        from .provider_config import models_disabled

        if models_disabled():
            raise ValueError("formalization requires a model")
        result = formalize(args["text"], max_attempts=args.get("max_attempts", 4))
        return {"compiled": result.ok, "original": args["text"], "statement": result.statement,
                "statement_sha256": digest(result.statement.strip()), "warning": result.warning,
                "diagnostics": result.diagnostics, "review_required": True, "proved": False}
    if name in ("build_project", "compare_challenge"):
        root = Path(args["path"])
        if not any((root / n).is_file() for n in ("lakefile.lean", "lakefile.toml")):
            raise ValueError("expected a Lake project directory")
        compare = name == "compare_challenge"
        if compare:
            import re

            code, out, err = lean.run_group(["lake", "--help"], root, 15)
            if code or not re.search(r"(?m)^\s*comparator\s", out):
                return {"ok": False, "status": "unavailable", "exit_code": code or None,
                        "reason": err[-2000:] or "The selected Lake does not advertise comparator support."}
        cmd = ["lake", "comparator", "--json"] if compare else ["lake", "build"]
        try:
            code, out, err = lean.run_group(cmd, root, args.get("seconds", 300))
        finally:
            leantool.invalidate_project(root)
        status = "timeout" if code == -1 and "timeout after" in err else "failed"
        if compare:
            import json

            result = {"exit_code": code, "sandbox": "strict" if lean.strict_sandbox() else "project",
                      "stderr": err[-8000:]}
            try:
                report = json.loads(out)
            except (ValueError, RecursionError):
                report = None
            if not isinstance(report, (dict, list)) or not report:
                return {**result, "ok": False, "status": status, "stdout": out[-32000:],
                        "reason": "Lake returned no structured comparator report."}
            rows = report if isinstance(report, list) else [report]

            def passed(row):
                if not isinstance(row, dict):
                    return False
                flags = [row[k] is True for k in ("ok", "success") if k in row]
                if "status" in row:
                    flags.append(row["status"] in ("passed", "success", "ok"))
                return bool(flags) and all(flags) and not row.get("error")

            if code == 0 and all(passed(row) for row in rows):
                status = "passed"
            return {**result, "ok": status == "passed", "status": status, "report": report}
        return {"ok": code == 0, "status": "passed" if code == 0 else status,
                "exit_code": code, "stdout": out[-32000:], "stderr": err[-8000:]}
    path = _lean_file(args["path"])
    if name == "refactor":
        if args["action"] == "rename_project":
            from . import rename

            return rename.prepare(args, workspace, progress, stop).result
        return refactor.handle(path, args)
    if name == "inspect_position":
        return _inspect(path, args)
    if name == "proof_steps":
        proofs = steps.steps_of_file(path, args.get("line"), args.get("declaration"))
        return {"proofs": [p.as_dict() for p in proofs]}
    if name == "shorten_proofs":
        r = shorten.shorten_file(path, args.get("declaration"), seconds=args.get("seconds", 60))
        return {"path": str(path), "source": r.text, "changes": r.changes, "finished": r.finished, "base_sha256": digest(r.original),
                "diff": fill.diff(path.name, r.original, r.text), "written": False,
                "check": r.report.as_dict() if r.report else None}
    if name == "review_patch":
        if args.get("dependents"):
            from .queue_review import review_with_dependents

            return review_with_dependents(args, workspace, progress, stop)
        return review(path, args["source"], args.get("base_sha256"), args.get("repair_declaration"))
    if name == "diagnostics":
        original = path.read_bytes().decode()
        if args.get("base_sha256", digest(original)) != digest(original):
            raise ValueError("source changed since snapshot")
        text = args.get("source", original)
        project = leantool.open_project(path)
        with project.workdir() as folder:
            scratch = folder / "Preview.lean"
            scratch.write_bytes(text.encode())
            compiled = leantool.compile_file(project, scratch, leantool.file_setup(project, path),
                                            "Preview", folder, args.get("seconds", 120))
        if path.read_bytes() != original.encode():
            raise ValueError("source changed during diagnostics")
        return {"compiled": compiled.ok, "messages": compiled.messages, "base_sha256": digest(original),
                "sha256": digest(text)}
    raise ValueError(f"unknown operation {name!r}")
