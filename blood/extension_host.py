"""Compatibility host for explicitly selected Python extensions.

The Blood process retains the terminal, command registry and proof lifecycle.
Only the Python plug-in ABI and the selected extensions run here.
"""

import contextlib
import inspect
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.extensions import ExtensionRuntime, StderrUiBridge


def load():
    paths = [Path(path) for path in sys.argv[1:]]
    return ExtensionRuntime.load(
        paths=[path for path in paths if path.is_dir()],
        extra_paths=[path for path in paths if path.is_file()],
        ui=StderrUiBridge(),
    )


def handle(runtime, request):
    kind = request["type"]
    if kind == "session_start" or kind == "reload":
        if kind == "reload":
            runtime.reset_for_reload()
            runtime = load()
        runtime.emit_event({"type": kind})
        return runtime, {
            "extensions": [ext.name for ext in runtime.extensions],
            "commands": list(runtime.command_specs()),
            "tools": list(runtime.tools),
        }
    if kind == "input":
        outcome = runtime.run_input_hooks(request["text"])
        return runtime, {
            "handled": outcome.handled,
            "text": outcome.transform
            if outcome.transform is not None
            else outcome.text,
        }
    if kind in ("command", "tool"):
        name = request["name"]
        if kind == "tool":
            result = runtime.tools[name]["execute"](request["args"])
        else:
            spec = runtime.command_specs()[name]
            owner = next(
                context
                for context in reversed(runtime.contexts.values())
                if name in context.command_specs
            )
            result = spec["handler"](request["args"], owner)
        if inspect.isawaitable(result):
            import asyncio

            result = asyncio.run(result)
        return runtime, {"result": result}
    runtime.emit_event(request)
    return runtime, {}


def main():
    with contextlib.redirect_stdout(sys.stderr):
        runtime = load()
    for line in sys.stdin:
        request = {}
        try:
            request = json.loads(line)
            with contextlib.redirect_stdout(sys.stderr):
                runtime, answer = handle(runtime, request)
            body = json.dumps(answer, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001 - user plug-ins can raise arbitrary errors
            body = json.dumps({"error": f"extension failed ({type(exc).__name__})"})
        print(body, flush=True)
        if request.get("type") == "session_end":
            break


if __name__ == "__main__":
    main()
