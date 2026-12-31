"""MCP (Model Context Protocol) server — Lean proving for any MCP agent.

Zero-dependency implementation of the MCP stdio transport: newline-delimited
JSON-RPC 2.0, batches included (MCP protocol version 2025-03-26). Run via `prover mcp` and
point any MCP client (Claude, opencode, Cursor, ...) at it:

    {"command": "prover", "args": ["mcp"]}

Tools:
- prove_theorem {statement, max_steps?, goal_feedback?} → proof result
- project_status, fill_gaps, try_proofs, check_file, disprove, find_lemmas → agent/mcp_files.py
- validate_proof {lean_code, statement?} → audit of a proof
- loogle_search {query} → online search by type
- benchmark_score {problems?, max_steps?} → run a subset and report scores
- problems {difficulty?} → list benchmark problems

Tool calls run in threads: the server answers `ping`, reports progress when the
client asks for it, and stops a call that the client cancels.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

from . import events, mcp_files, operations
from .leantool import LeanToolError
from .loop import Result
from .prover_loop import proof_outcome
from .provider_config import models_disabled
from .version import current_version

SERVER_INFO = {"name": "lean-prover", "version": current_version()}
PROTOCOL_VERSION = "2025-03-26"
_MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_CALLS = 4                # tool calls at the same time

TOOLS = [
    {
        "name": "prove_theorem",
        "description": "Try local automation for a reviewed Lean theorem. A verified result requires statement agreement, an axiom audit and kernel replay. Model use requires explicit permission.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "statement": {"type": "string", "description": "Lean theorem statement"},
                "max_steps": {"type": "integer", "default": 20, "minimum": 1},
                "goal_feedback": {"type": "boolean", "default": True},
                "use_model": {"type": "boolean", "default": False},
                "hint": {"type": "string", "maxLength": 20000},
                "statement_sha256": {"type": "string", "description": "Reject any change to this reviewed statement."},
            },
            "required": ["statement"],
        },
    },
    {
        "name": "benchmark_score",
        "description": "Run up to five benchmark problems by default. Model use requires explicit permission. Unjudged tasks and refutations do not increase the score.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "problems": {"type": "string", "default": "benchmark/problems.json"},
                "max_steps": {"type": "integer", "default": 20, "minimum": 1},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 100},
                "use_model": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "problems",
        "description": "List benchmark problems, optionally filtered by difficulty tier.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "difficulty": {
                    "type": "string",
                    "enum": ["trivial", "easy", "medium", "hard"],
                },
            },
        },
    },
    {
        "name": "validate_proof",
        "description": "Check proof text against a separately reviewed statement. Verification requires the original target, an axiom audit and kernel replay.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lean_code": {"type": "string", "description": "Full Lean file text to validate"},
                "statement": {"type": "string", "description": "Expected theorem signature for match"},
            },
            "required": ["lean_code"],
        },
    },
    {
        "name": "loogle_search",
        "description": "Search Mathlib by name or type on loogle.lean-lang.org. `find_lemmas` works offline.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Loogle pattern e.g. (?a -> ?b) -> List ?a -> List ?b"},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
        },
    },
    *mcp_files.TOOLS,
    *operations.TOOLS,
]

# A client can decide what to expose without guessing from tool names.
_EFFECTS = {
    "problems": [], "loogle_search": ["network"], "formalize": ["model", "lean"],
    "benchmark_score": ["lean", "model", "session"], "prove_theorem": ["lean", "model", "session"],
    "fill_gaps": ["lean", "optional_model", "optional_write"],
    "build_project": ["build"], "compare_challenge": ["build"],
    "workflow": ["nested"], "code_mode": ["nested"],
}
_OUTPUTS = {
    "prove_theorem": {"proved": "boolean", "verified": "boolean", "outcome": "string", "proof": "string", "steps": "integer"},
    "benchmark_score": {"score": "integer", "total": "integer", "results": "array", "unjudged": "integer",
                        "complete": "boolean", "refuted": "integer", "model_calls": "integer"},
    "problems": {"problems": "array"}, "validate_proof": {"ok": "boolean", "verified": "boolean"},
    "loogle_search": {"hits": "array"}, "project_status": {"gaps": "array"},
    "fill_gaps": {"gaps": "array", "written": "boolean"}, "try_proofs": {
        "results": "array", "base_sha256": "string", "source": "string", "termination": "string", "attempts_used": "integer"},
    "check_file": {"ok": "boolean"}, "disprove": {"verdict": "string"},
    "find_lemmas": {"lemmas": "array"}, "proof_steps": {"proofs": "array"},
    "shorten_proofs": {"changes": "array"}, "formalize": {"compiled": "boolean", "proved": "boolean"},
    "refactor": {"ok": "boolean", "source": "string", "written": "boolean", "revision": "string", "files": "array",
                 "width": "integer", "declarations": "integer", "changed_lines": "array"},
    "inspect_position": {"action": "string"}, "diagnostics": {"compiled": "boolean"},
    "review_patch": {"ok": "boolean", "check": "object"}, "build_project": {"ok": "boolean"},
    "compare_challenge": {"ok": "boolean"}, "code_mode": {"trace": "array"}, "workflow": {"trace": "array"},
}
_LIMITS = {
    "seconds": {"type": "integer", "minimum": 1, "maximum": 7200, "description": "Cooperative time limit"},
    "max_model_calls": {"type": "integer", "minimum": 0, "maximum": 10000,
                        "description": "Maximum generation attempts, including retries and helper calls"},
    "token_budget": {"type": "integer", "minimum": 0, "maximum": 10000000,
                     "description": "Cumulative reported tokens. Limits the next request's output."},
    "cost_budget_usd": {"type": "number", "minimum": 0, "description": "Estimated spend limit in USD"},
    "reserve_input": {"type": "boolean", "description": "Reserve prompt bytes under a token or cost budget"},
}
for _spec in TOOLS:
    _name = _spec["name"]
    if _name in ("prove_theorem", "fill_gaps"):
        _spec["inputSchema"]["properties"].update(_LIMITS)
        _OUTPUTS[_name].update(budget="object", termination="string")
    _spec["effects"] = _EFFECTS.get(_name, ["lean"])
    _spec["_meta"] = {"effects": _spec["effects"], "version": "1"}
    _spec["outputSchema"] = {"type": "object", "properties": {
        key: {"type": kind} for key, kind in _OUTPUTS[_name].items()}}
    _spec["inputSchema"]["additionalProperties"] = False


def _result_json(r: Result, statement: str) -> dict:
    from .prover_loop import run_metadata

    outcome = proof_outcome(r, statement)
    verified = outcome == "verified"
    hint = (getattr(r, "refutation", None)
            if outcome in ("refuted", "unresolved") and getattr(r, "statement", None) == statement else None)
    return {
        "outcome": outcome,
        **({"refutation_check": r.refutation, "reference_sha256": r.refutation["original_sha256"]}
           if outcome == "refuted" else {}),
        **({"counterexample_scope": "theorem" if outcome == "refuted" else "goal"} if hint else {}),
        **run_metadata(r),
        "session": Path(r.session_path).stem if r.session_path else None,
        "statement_sha256": operations.digest(statement),
        "proved": verified,
        "verified": verified,
        **({"check": r.check, "reference_sha256": r.check["spec_sha256"]} if verified else {}),
        "steps": r.steps,
        "seconds": round(r.seconds, 1),
        "tokens": r.total_tokens,
        "proof": r.proof if verified else "",
        "statement": statement,
        **{key: value for key, value in (
            ("counterexample", hint and {k: hint.get(k) for k in ("values", "lean")}), ("error", r.error),
            ("stopped", r.stopped), ("best_attempt", r.best_attempt), ("open_goals", r.open_goals)) if value},
    }


def _validate_args(name: str, args: dict) -> str | None:
    """Validate call args against the tool's inputSchema. None if OK, else error.

    Enforces required fields, JSON types (with a safe int/str coercion for
    clients that send numbers as strings), and the integer minimum/maximum and
    string enum bounds declared in each tool's schema.
    """
    try:
        schema = next(t for t in TOOLS if t["name"] == name)["inputSchema"]
    except (StopIteration, KeyError):
        return f"unknown tool: {name}"
    if name == "try_proofs":
        if "proofs" not in args and "search" not in args:
            return "supply proofs or a search mode"
        if "search" not in args and {"attempts", "seconds", "beam_width"} & args.keys():
            return "attempts, seconds and beam_width require a search mode"
        if "beam_width" in args and args.get("search") != "beam":
            return "beam_width requires beam search"
    props = schema.get("properties", {})
    for key in args:
        if key not in props:
            return f"unexpected argument {key!r} for {name}"
    for req in schema.get("required", []):
        if req not in args:
            return f"missing required argument {req!r}"
    for key, spec in props.items():
        if key not in args:
            continue
        value = args[key]
        typ = spec.get("type")
        if typ in ("integer", "number"):
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                return f"argument {key!r} must be a number"
            if isinstance(value, float) and not math.isfinite(value):
                return f"argument {key!r} must be a number"
            if typ == "integer" and isinstance(value, float) and not value.is_integer():
                return f"argument {key!r} must be an integer"
            try:
                num = int(value) if typ == "integer" else float(value)
            except (TypeError, ValueError, OverflowError):
                return f"argument {key!r} must be a number"
            args[key] = num
            if "minimum" in spec and num < spec["minimum"]:
                return f"argument {key!r} must be >= {spec['minimum']}"
            if "maximum" in spec and num > spec["maximum"]:
                return f"argument {key!r} must be <= {spec['maximum']}"
        elif typ == "string":
            if not isinstance(value, str):
                return f"argument {key!r} must be a string"
            if "maxLength" in spec and len(value) > spec["maxLength"]:
                return f"argument {key!r} is too long"
            if "enum" in spec and value not in spec["enum"]:
                return f"argument {key!r} must be one of {spec['enum']}"
        elif typ == "boolean" and not isinstance(value, bool):
            return f"argument {key!r} must be a boolean"
        elif typ == "array":
            items = dict if spec["items"]["type"] == "object" else str
            if not isinstance(value, list) or not all(isinstance(x, items) for x in value):
                return f"argument {key!r} must be a list of {spec['items']['type']}s"
            if not spec["minItems"] <= len(value) <= spec["maxItems"]:
                return f"argument {key!r} must have {spec['minItems']} to {spec['maxItems']} items"
    from .validate import runs_code

    # Reject known program-execution constructs before elaboration, including
    # on nested calls. Lean projects themselves still need to be trusted.
    for key in ("statement", "lean_code", "source", "proof", "query", "proofs"):
        if key in args and (key != "query" or name == "find_lemmas"):
            for text in (args[key] if key == "proofs" else [args[key]]):
                if program := runs_code(text):
                    return f"program construct {program!r} is not permitted in {key}"
    return None


def _benchmark_path(rel_or_abs: str) -> Path | None:
    """Resolve a benchmark problems path, requiring it under the repo's
    ``benchmark/`` dir. Returns None (and thus a client-visible error) for
    absolute/``..`` paths that escape it, so an MCP client cannot read
    arbitrary JSON files on the host."""
    from .bundled import ROOT as root

    bench = (root / "benchmark").resolve()
    try:
        candidate = Path(rel_or_abs).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        resolved.relative_to(bench)
        return resolved
    except (ValueError, OSError):
        return None


def _handle_tool(name: str, args: dict, progress: Callable[[str], None] = lambda _: None,
                 stop: Callable[[], bool] = lambda: False, *, proof_options: dict | None = None) -> tuple[dict, bool]:
    """Run a tool; return (payload, is_error)."""
    if handler := mcp_files.HANDLERS.get(name):
        try:
            return handler(args, progress, stop), False
        except (LeanToolError, ValueError, OSError) as exc:
            return {"error": str(exc)}, True

    tokens = 0
    started = time.monotonic()

    def tell(record: dict) -> None:
        nonlocal tokens
        if record.get("event") == "llm_response":
            tokens += record.get("tokens", 0)
        if line := events.format(record):
            progress(line.strip())

    if name == "prove_theorem":
        from .loop import prove

        statement = args.get("statement", "").strip()
        if not statement:
            return {"error": "statement is required"}, True
        if args.get("statement_sha256", operations.digest(statement)) != operations.digest(statement):
            return {"error": "reviewed statement has changed"}, True
        def limit():
            if "seconds" in args and time.monotonic() - started >= args["seconds"]:
                return "time_budget"
            if tokens and "token_budget" in args and tokens >= args["token_budget"]:
                return "token_budget"
            return None

        options = dict(proof_options or {})
        options.setdefault("problem_id", re.sub(r"\W+", "_", statement.split()[1])[:40]
                           if len(statement.split()) > 1 else None)
        r = prove(
            statement,
            notes=args.get("hint", ""),
            max_steps=int(args.get("max_steps", 20)) if args.get("use_model") is True else 0,
            verbose=False,
            **options,
            goal_feedback=bool(args.get("goal_feedback", True)),
            on_event=tell,
            should_stop=lambda: stop() or limit() is not None,
        )
        payload = _result_json(r, statement)
        if not r.proved and not r.error and not r.refutation and not stop() and (reason := limit()):
            payload.update(outcome="unresolved", termination=reason)
        return payload, False

    if name == "benchmark_score":
        problems_path = _benchmark_path(args.get("problems", "benchmark/problems.json"))
        if problems_path is None or not problems_path.exists():
            return {"error": f"problems file not found (must be under benchmark/): {args.get('problems', 'benchmark/problems.json')}"}, True
        from .loop import prove
        from .problems import active_problems, load_problems, outcome_counts

        results = []
        before = operations.digest(problems_path.read_bytes().decode("utf-8"))
        tasks = active_problems(load_problems(problems_path))
        for p in tasks[: int(args.get("limit", 5))]:
            if stop():
                break
            r = prove(
                p.statement,
                max_steps=int(args.get("max_steps", 20)) if args.get("use_model") is True else 0,
                verbose=False,
                problem_id=p.id,
                should_stop=stop,
            )
            row = _result_json(r, p.statement)
            results.append({"id": p.id, "difficulty": p.difficulty, **row})
            progress(f"{p.id}: {row['outcome']}")
        if stop():
            return {"error": "cancelled", "outcome": "cancelled"}, True
        if operations.digest(problems_path.read_bytes().decode("utf-8")) != before:
            return {"error": "benchmark inputs changed while solving"}, True
        return {**outcome_counts(results, len(tasks), finished=True),
                "results": results, "problems_sha256": before,
                "total_tokens": sum(r["tokens"] for r in results),
                "model_calls": sum(r["model_calls"] for r in results)}, False

    if name == "problems":
        problems_path = _benchmark_path("benchmark/problems.json")
        if problems_path is None or not problems_path.exists():
            return {"error": "benchmark/problems.json not found"}, True
        problems = json.loads(problems_path.read_text())
        tier = args.get("difficulty")
        if tier:
            problems = [p for p in problems if p["difficulty"] == tier]
        return {"problems": problems}, False

    if name == "validate_proof":
        from .prover_loop import _resolve_lean_dir
        from .validate import matches_proof, validate_text, validation_source

        lean_code = args.get("lean_code", "")
        statement = args.get("statement")
        lean_dir = _resolve_lean_dir()
        r = validate_text(lean_code, lean_dir, expected_signature=statement)
        verified = r.ok is True and matches_proof(statement, validation_source(lean_code), r.evidence)
        return {"ok": verified, "verified": verified, "check": r.evidence if verified else None,
                "input_sha256": operations.digest(lean_code),
                "statement_sha256": operations.digest(statement) if statement else None,
                "reason": r.reason if verified or not r.ok else "missing verification evidence",
                "axioms_found": r.axioms_found}, not verified

    if name == "loogle_search":
        from .loogle import lookup

        return lookup(args.get("query", ""), limit=int(args.get("limit", 5))), False

    return {"error": f"unknown tool: {name}"}, True


_MALFORMED = object()  # sentinel: line was readable but not valid JSON
_output = threading.Lock()


def _utf8_stdin():
    """stdin as UTF-8 whatever the locale; a bad byte becomes U+FFFD, not a dead server."""
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    return sys.stdin


def _read_message(stdin) -> dict | list | object | None:
    """Next message (a list is a batch), None on EOF, or _MALFORMED on a bad line.

    Malformed input must not terminate the server (a client that sends one
    bad frame should get an error response, not a dead session).
    """
    line = stdin.readline(_MAX_LINE_BYTES + 1)
    if not line:
        return None
    if len(line) > _MAX_LINE_BYTES and not line.endswith("\n"):
        # Drain the rest of the oversized line so the next read starts cleanly.
        while True:
            chunk = stdin.readline(_MAX_LINE_BYTES)
            if not chunk or chunk.endswith("\n"):
                break
        return _MALFORMED
    try:
        msg = json.loads(line)
    except (ValueError, RecursionError):  # ValueError: also an integer with too many digits
        return _MALFORMED
    return msg if isinstance(msg, (dict, list)) else _MALFORMED


def _write_message(msg: dict | list) -> None:
    try:
        # ASCII escapes: a lone surrogate from the client has no UTF-8 form.
        line = json.dumps(msg, allow_nan=False)
    except (ValueError, RecursionError):  # an id that cannot be sent back, such as 1e999
        line = json.dumps(_error(None, -32600, "invalid request"))
    with _output:                       # calls finish in different threads
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _reply(rid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _error(rid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _acl_denies(name: str, args: dict, workspace: Path | None = None) -> bool:
    """True when the permission ACL denies the call (tool, serialized args).

    Uses the mode-aware :meth:`PermissionStore.check` so a user who configured
    ``ask``/``auto``/``yolo`` gets that posture on the MCP surface too, not
    just the local loop. Fails closed: any store/parse error denies rather
    than silently reopening every tool.
    """
    try:
        from .permissions import PermissionStore

        return PermissionStore().check(name, args, workspace) == "deny"
    except Exception:  # noqa: BLE001 — never let the ACL take the server down
        return True


def _read_denied(args: dict, root: Path) -> bool:
    from .permissions import PermissionStore

    store = PermissionStore()
    return any(store.lookup("read", {"path": args[key]}, root) == "deny"
               for key in ("path", "against") if key in args)


def _metered(name, args, progress, stop, proof_options):
    """Share one allowance across all helper calls and file gaps in this request."""
    from . import llm

    limits = (args.get("max_model_calls"), args.get("token_budget"), args.get("cost_budget_usd"))
    reserve = args.get("reserve_input", False)
    budget = llm.ModelBudget(*limits, reserve_input=reserve) if reserve or any(v is not None for v in limits) else None
    deadline = time.monotonic() + args["seconds"] if "seconds" in args else None

    def timed_out():
        return deadline is not None and time.monotonic() >= deadline

    def stopped():
        return stop() or timed_out()

    with budget.task(name, stopped) if budget else nullcontext():
        payload, failed = _handle_tool(name, args, progress, stopped, proof_options=proof_options)
    if budget:
        state, usage = budget.snapshot()
        payload.update(budget=state, **usage.get(name, {}))
    if timed_out() and not stop() and not failed and not payload.get("proved") and not payload.get("written"):
        payload["termination"] = "time_budget"
        if name == "prove_theorem" and not payload.get("counterexample"):
            payload["outcome"] = "unresolved"
    return payload, failed


def _call_tool(name, args, progress: Callable[[str], None] = lambda _: None,
               stop: Callable[[], bool] = lambda: False, *, workspace: Path | None = None,
               proof_options: dict | None = None) -> tuple[dict, bool]:
    """Check one tools/call against the ACL and the schema, then run it."""
    if not isinstance(name, str) or not isinstance(args, dict):
        return {"error": "expected name and arguments object"}, True
    if err := _validate_args(name, args):
        return {"error": err}, True
    try:
        root = (workspace or Path.cwd()).resolve(strict=True)
        if stop():
            return {"error": "cancelled", "outcome": "cancelled"}, True
        args = dict(args)
        for key in ("path", "against", "other"):
            if key not in args:
                continue
            target = (root / args[key]).resolve()
            if not target.is_relative_to(root):
                return {"error": f"{key} outside workspace"}, True
            args[key] = str(target)
        if name in ("prove_theorem", "benchmark_score", "validate_proof") and os.getenv("PROVER_SKIP_AXIOM_AUDIT") == "1":
            return {"error": "agent verification requires axiom auditing"}, True
        if _read_denied(args, root):
            return {"error": "permission denied for reading this file"}, True
        if _acl_denies(name, args, root):
            return {"error": f"permission denied for tool {name!r}"}, True
        if models_disabled() and args.get("use_model"):
            return {"error": "server started with --no-model"}, True
        if any(t["name"] == name for t in operations.TOOLS):
            return operations.handle(name, args, progress, stop, root), False
        if name in ("prove_theorem", "fill_gaps") and args.keys() & _LIMITS.keys():
            return _metered(name, args, progress, stop, proof_options)
        return _handle_tool(name, args, progress, stop, proof_options=proof_options)
    except Exception as e:  # noqa: BLE001 — report tool crashes as MCP results
        return {"error": str(e)}, True


def _progress_to(params: dict) -> Callable[[str], None]:
    """Sends what a running call does to the client, if it asked for that."""
    meta = params.get("_meta")
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    count = 0

    def tell(message: str) -> None:
        nonlocal count
        if token is not None:
            count += 1
            _write_message({"jsonrpc": "2.0", "method": "notifications/progress",
                            "params": {"progressToken": token, "progress": count, "message": message}})
    return tell


def _handle_message(msg, stop: Callable[[], bool] = lambda: False) -> dict | None:
    """The response to one message, or None for a notification."""
    if not isinstance(msg, dict):
        return _error(None, -32600, "a message must be a JSON object")
    method = msg.get("method")
    if "id" not in msg or method in ("notifications/initialized", "notifications/cancelled"):
        return None
    rid = msg["id"]
    params = {} if msg.get("params") is None else msg["params"]
    if not isinstance(params, dict):
        return _error(rid, -32602, "params must be a JSON object")

    if method == "initialize":
        return _reply(rid, {
            "protocolVersion": (params.get("protocolVersion") if params.get("protocolVersion") in
                                ("2025-06-18", "2025-11-25") else PROTOCOL_VERSION),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        })
    if method == "ping":
        return _reply(rid, {})
    if method == "tools/list":
        from .sdk import _server_capabilities

        return _reply(rid, {"tools": _server_capabilities()["tools"]})
    if method == "tools/call":
        name = params.get("name", "")
        args = {} if params.get("arguments") is None else params["arguments"]
        if not isinstance(args, dict):
            return _error(rid, -32602, "arguments must be a JSON object")
        if not isinstance(name, str):
            return _error(rid, -32602, "tool name must be a string")
        payload, is_error = _call_tool(name, dict(args), _progress_to(params), stop)
        return _reply(rid, {
            "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}],
            "structuredContent": payload,
            "isError": is_error,
        })
    if not isinstance(method, str):
        return _error(rid, -32600, "method must be a string")
    return _error(rid, -32601, f"method not found: {method}") if rid is not None else None


def _answer(msg, stop: Callable[[], bool] = lambda: False) -> dict | list | None:
    """The response to a message or a batch; None when nothing is to be sent."""
    if msg is _MALFORMED:
        return _error(None, -32700, "parse error")
    if msg == []:
        return _error(None, -32600, "empty batch")
    if isinstance(msg, list):
        return [r for m in msg if (r := _handle_message(m, stop)) is not None] or None
    return _handle_message(msg, stop)


def _calls_tool(msg) -> bool:
    return any(isinstance(m, dict) and m.get("method") == "tools/call" for m in (msg if isinstance(msg, list) else [msg]))


def serve() -> int:
    """Run the MCP stdio server until stdin closes and the last call is answered."""
    stdin = _utf8_stdin()
    running: dict[str, threading.Event] = {}         # by request id, as JSON: 1 and "1" differ

    def run(msg, key: str, cancelled: threading.Event) -> None:
        try:
            response = _answer(msg, cancelled.is_set)
            if response is not None and not cancelled.is_set():       # the client expects none after a cancel
                _write_message(response)
        finally:
            running.pop(key, None)

    with ThreadPoolExecutor(MAX_CALLS, thread_name_prefix="mcp") as pool:
        while (msg := _read_message(stdin)) is not None:
            if _calls_tool(msg):
                key = json.dumps(msg.get("id")) if isinstance(msg, dict) else f"batch {id(msg)}"
                running[key] = cancelled = threading.Event()
                pool.submit(run, msg, key, cancelled)
                continue
            if isinstance(msg, dict) and msg.get("method") == "notifications/cancelled":
                params = msg.get("params")
                if isinstance(params, dict) and (call := running.get(json.dumps(params.get("requestId")))):
                    call.set()
            if (response := _answer(msg)) is not None:
                _write_message(response)
    return 0


def main() -> None:
    # The bare module entry point accepts no owner permission flags.
    os.environ.update(PROVER_NO_MODEL="1", PROVER_OFFLINE="1")
    sys.exit(serve())


if __name__ == "__main__":
    main()
