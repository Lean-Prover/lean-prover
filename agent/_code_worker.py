"""Private Code Mode subprocess. Install confinement before reading any input.

Run as a file under Python -I -S, with no import path into the host application.
The only protocol is one JSON object per line on stdin/stdout.
"""
from __future__ import annotations

import ast
import ctypes
import errno
import json
import os
import resource
import signal
import sys
import unicodedata  # noqa: F401 — load Unicode identifier support before locking down


def _isolate():
    os.environ.clear()
    for kind, limit in ((resource.RLIMIT_AS, 128 * 1024**2), (resource.RLIMIT_CPU, 3),
                        (resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 0)):
        resource.setrlimit(kind, (limit, limit))
    # Independent of the parent reading stdout or waiting on a tool call.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    signal.alarm(300)

    sec = ctypes.CDLL("libseccomp.so.2")
    context, action = ctypes.c_void_p, ctypes.c_uint32
    sec.seccomp_init.argtypes = [action]
    sec.seccomp_init.restype = context
    sec.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    sec.seccomp_rule_add.argtypes = [context, action, ctypes.c_int, ctypes.c_uint]
    sec.seccomp_load.argtypes = [context]
    sec.seccomp_release.argtypes = [context]
    sec.seccomp_release.restype = None

    # SCMP_ACT_ERRNO(EPERM) by default. The only descriptors are two pipes
    # and /dev/null. No filesystem lookup, networking, fork, exec or ptrace.
    profile = sec.seccomp_init(0x00050000 | errno.EPERM)
    if not profile:
        raise OSError("seccomp initialization failed")
    try:
        allowed = (b"read write close exit exit_group rt_sigreturn rt_sigaction "
                   b"brk mmap mremap munmap mprotect madvise futex clock_gettime")
        for name in allowed.split():
            number = sec.seccomp_syscall_resolve_name(name)
            if number < 0 or sec.seccomp_rule_add(profile, 0x7FFF0000, number, 0) != 0:  # SCMP_ACT_ALLOW
                raise OSError("seccomp rule rejected")
        if sec.seccomp_load(profile) != 0:
            raise OSError("seccomp filter rejected")
    finally:
        sec.seccomp_release(profile)
    # A successful library call alone is insufficient for the handshake.
    try:
        os.stat("/")
    except PermissionError as exc:
        if exc.errno == errno.EPERM:
            return
    raise OSError("filesystem lookup still available")


def _send(value):
    sys.stdout.buffer.write(json.dumps(value, allow_nan=False).encode("ascii") + b"\n")
    sys.stdout.buffer.flush()


def _receive():
    packet = sys.stdin.buffer.readline(1_100_001)
    if not packet.endswith(b"\n"):
        raise ValueError("missing or oversized broker message")
    return json.loads(packet)


def _bounded(value):
    # A short expression can expand into a large tree of repeated references.
    size = 0
    for item in json.JSONEncoder(allow_nan=False).iterencode(value):
        size += len(item)
        if size > 1_000_000:
            raise ValueError("workflow result too large")
    return value


def _run(script, tools):
    variables = {}
    remaining = 2048

    def expr(node, depth=0):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 32:
            raise ValueError("script too complex")

        def evaluate(child):
            return expr(child, depth + 1)

        if isinstance(node, ast.Constant) and type(node.value) in (str, int, float, bool, type(None)):
            return node.value
        if isinstance(node, ast.Name) and node.id in variables:
            return variables[node.id]
        if isinstance(node, ast.List):
            return _bounded([evaluate(child) for child in node.elts])
        if isinstance(node, ast.Dict):
            result = {}
            for key, value in zip(node.keys, node.values, strict=True):
                label = evaluate(key)
                if not isinstance(label, str):
                    raise TypeError("object keys must be strings")
                result[label] = evaluate(value)
            return _bounded(result)
        if isinstance(node, ast.Subscript):
            return evaluate(node.value)[evaluate(node.slice)]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            if node.func.id == "tool" and len(node.args) == 2:
                name, args = map(evaluate, node.args)
                _send(_bounded({"tool": name, "arguments": args}))
                return _receive()["result"]
            if node.func.id == "search" and len(node.args) == 1:
                q = evaluate(node.args[0]).lower()
                return [t for t in tools if q in (t["name"] + " " + t["description"]).lower()]
        if isinstance(node, ast.IfExp):
            return evaluate(node.body if evaluate(node.test) else node.orelse)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
            equal = evaluate(node.left) == evaluate(node.comparators[0])
            return equal if isinstance(node.ops[0], ast.Eq) else not equal
        if isinstance(node, ast.ListComp) and len(node.generators) == 1:
            gen = node.generators[0]
            items = evaluate(gen.iter)
            if (not isinstance(gen.target, ast.Name) or gen.is_async or not isinstance(items, list)
                    or len(items) > 100 or gen.target.id in variables):
                raise ValueError("expected a fresh loop variable and at most 100 items")
            result = []
            for item in items:
                variables[gen.target.id] = item
                if all(evaluate(cond) for cond in gen.ifs):
                    result.append(evaluate(node.elt))
                    _bounded(result)
            variables.pop(gen.target.id, None)
            return result
        raise ValueError(f"unsupported expression: {type(node).__name__}")

    program = ast.parse(script)
    if not program.body or not isinstance(program.body[-1], ast.Expr):
        raise ValueError("end the script with a result expression")
    for line in program.body[:-1]:
        if not isinstance(line, ast.Assign) or len(line.targets) != 1 or not isinstance(line.targets[0], ast.Name):
            raise ValueError("only assignments may precede the result")
        variables[line.targets[0].id] = expr(line.value)
        _bounded(variables)
    return _bounded(expr(program.body[-1].value))


def main():
    try:
        _isolate()
    except Exception:  # noqa: BLE001 — do not read the script if isolation could not start
        _send({"ready": False})
        return
    _send({"ready": True})
    try:
        packet = _receive()
        _send({"value": _run(packet["script"], packet["tools"])})
    except (ValueError, SyntaxError, LookupError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
        _send({"error": f"invalid workflow: {str(exc)[:512]}"})


if __name__ == "__main__":
    main()
