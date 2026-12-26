"""Host-side broker for declared workflows and isolated Code Mode scripts."""
from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import time
from pathlib import Path

_MAX_BYTES = 1_000_000
_MAX_CALLS = 16
_DEADLINE = 300
_FRAME = _MAX_BYTES + 100_000
_WORKER = Path(__file__).resolve().with_name("_code_worker.py")
_UNSUPPORTED = ("Code Mode unsupported: isolation requires Linux, libseccomp.so.2 and resource limits. "
                "Use the workflow tool for declarative steps.")


def _bounded(value):
    size = 0
    for item in json.JSONEncoder(allow_nan=False).iterencode(value):
        size += len(item)
        if size > _MAX_BYTES:
            raise ValueError("workflow result too large")
    return value


def _exchange(proc, packet, stopped):
    """Bound both sides of the pipe. A stalled or oversized frame ends the worker."""
    response = bytearray()
    deadline = time.monotonic() + 10
    with selectors.DefaultSelector() as selector:
        if packet is not None:
            data = memoryview(json.dumps(packet, allow_nan=False).encode("ascii") + b"\n")
            if len(data) > _FRAME:
                raise ValueError("Code Mode message too large")
            selector.register(proc.stdin, selectors.EVENT_WRITE)
        else:
            selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            if stopped() or time.monotonic() >= deadline:
                raise ValueError("Code Mode cancelled or timed out")
            ready = selector.select(0.1)
            if not ready:
                continue
            if ready[0][0].fileobj is proc.stdin:
                data = data[os.write(proc.stdin.fileno(), data):]
                if not data:
                    selector.unregister(proc.stdin)
                    selector.register(proc.stdout, selectors.EVENT_READ)
                continue
            block = os.read(proc.stdout.fileno(), 65536)
            if not block:
                raise EOFError
            response.extend(block)
            if len(response) > _FRAME:
                raise ValueError("Code Mode response too large")
            if b"\n" in block:
                frame = json.loads(response)
                if not isinstance(frame, dict):
                    raise ValueError("invalid Code Mode response")
                return frame


def _script(source, tools, invoke, stopped):
    if len(source.encode()) > 16384:
        raise ValueError("script too large")
    if sys.platform != "linux":
        raise ValueError(_UNSUPPORTED)
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", "-u", str(_WORKER)], cwd="/", env={},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, close_fds=True, start_new_session=True)
    except OSError as exc:
        raise ValueError(_UNSUPPORTED) from exc
    with process:
        try:
            os.set_blocking(process.stdin.fileno(), False)
            os.set_blocking(process.stdout.fileno(), False)
            try:
                ready = _exchange(process, None, stopped)
            except (EOFError, OSError) as exc:
                raise ValueError(_UNSUPPORTED) from exc
            if ready != {"ready": True}:
                raise ValueError(_UNSUPPORTED)
            packet = {"script": source, "tools": tools}
            while True:
                frame = _exchange(process, packet, stopped)
                if set(frame) == {"value"}:
                    return _bounded(frame["value"])
                if set(frame) == {"error"}:
                    raise ValueError(str(frame["error"])[:600])
                if set(frame) != {"tool", "arguments"}:
                    raise ValueError("invalid Code Mode request")
                packet = {"result": invoke(frame["tool"], frame["arguments"])}
        except (EOFError, BrokenPipeError) as exc:
            raise ValueError("Code Mode worker exited or exceeded its resource limits") from exc
        finally:
            if process.poll() is None:
                process.kill()


def _script_policy(name, args, root):
    """The script's syscall filter does not follow a tool into a Lean worker."""
    from .lean import strict_sandbox
    from .project_trust import project_inputs_trusted

    if name == "problems" or strict_sandbox():
        return
    # Saved, trusted projects can be inspected locally. In particular support
    # trying common built-in tactics without accepting arbitrary Lean source.
    simple = {"rfl", "simp", "simp_all", "omega", "grind", "aesop", "assumption", "decide",
              "trivial", "ring", "linarith", "nlinarith", "exact?"}
    if (not project_inputs_trusted(root)
            or any(key in args for key in ("source", "statement", "lean_code", "proof"))
            or name in ("formalize", "benchmark_score")
            or (name == "find_lemmas" and " " in str(args.get("query", "")).strip())
            or (name == "try_proofs" and any(p not in simple for p in args.get("proofs", [])))):
        raise ValueError(f"{name} requires PROVER_SANDBOX=strict with Bubblewrap for this Code Mode call. "
                         "Reviewed steps can also be run separately with the workflow tool.")


def execute(args, root, progress, stop):
    """Every nested operation is validated and authorized anew by the parent."""
    from .mcp import TOOLS, _call_tool

    variables = {}
    trace = []
    start = time.monotonic()
    remaining = 2048
    scripted = "script" in args

    def stopped():
        return stop() or time.monotonic() - start >= _DEADLINE

    def tick():
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or stopped():
            raise ValueError("workflow cancelled or out of budget")

    def invoke(name, values):
        tick()
        if not isinstance(name, str) or not isinstance(values, dict):
            raise TypeError("tool expects a name and an argument object")
        if name in ("workflow", "code_mode", "build_project", "compare_challenge") or values.get("write"):
            raise ValueError("nested workflows and writes are disabled")
        if len(trace) >= _MAX_CALLS:
            raise ValueError("workflow call limit reached")
        if scripted:
            _script_policy(name, values, root)
        result, error = _call_tool(name, _bounded(values), progress, stopped, workspace=root)
        if error:
            raise ValueError(f"{name}: {result.get('error') or result.get('reason') or 'tool failed'}")
        trace.append({"name": name, "outcome": result.get("outcome"), "ok": result.get("ok")})
        tick()
        return _bounded(result)

    def resolve(data, depth=0):
        tick()
        if depth > 32:
            raise ValueError("workflow arguments too deeply nested")
        if isinstance(data, list):
            return [resolve(x, depth + 1) for x in data]
        if isinstance(data, dict):
            if set(data) == {"$ref"}:
                keys = data["$ref"].split(".")
                val = variables[keys[0]]
                for key in keys[1:]:
                    val = val[int(key) if isinstance(val, list) else key]
                return val
            return {k: resolve(v, depth + 1) for k, v in data.items()}
        return data

    try:
        if scripted:
            result = _script(args["script"], TOOLS, invoke, stopped)
        else:
            for i, step in enumerate(args["steps"]):
                variables[str(i)] = invoke(step["name"], resolve(step.get("arguments", {})))
                _bounded(variables)
            result = list(variables.values())
    except (LookupError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError(f"invalid workflow: {exc}") from exc
    return {"value": _bounded(result), "trace": trace}
