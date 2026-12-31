"""One private native RPC process and one replayable, in-memory LSP document."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from contextlib import suppress
from typing import TYPE_CHECKING

from .engine import Cancelled, EngineError, Timeout, _terminate, project_identity
from .modules import Snapshot, current, imports, local_inputs

if TYPE_CHECKING:
    from .engine import Engine


class Inspection:
    """Use serially. Each query still needs a trusted Engine with the current disk revision."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._identity = None
        self._sequence = 0
        self._modules = None
        self._inputs: Snapshot = {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._lock:
            self._reset()

    def _reset(self, *, abort=False):
        proc, self._proc = self._proc, None
        if proc is not None:
            if not abort:
                with suppress(OSError, subprocess.TimeoutExpired):
                    proc.stdin.close()
                    proc.wait(timeout=1.5)
            _terminate(proc)
            for stream in (proc.stdin, proc.stdout):
                with suppress(OSError):
                    stream.close()

    def query(self, engine: Engine, args: dict):
        with self._lock:
            engine._guard()
            path = engine.path(args["path"])
            revision = engine._revision(path)
            project = project_identity(engine.root)
            source = args["source"]
            key = (engine.root, project, frozenset(imports(source)))
            # A cursor move should not read the whole import graph. Rebuild
            # its small watch list on import, project or artifact changes.
            if self._modules != key or not current(engine.root, self._inputs):
                self._reset()
                inputs: Snapshot = {}
                local_inputs(engine.root, source, "", engine._guard, observe=inputs)
                self._modules, self._inputs = key, inputs
            engine.inspected_inputs = self._inputs.copy()
            ident = (
                engine.root,
                path,
                args["base_sha256"],
                project,
                engine.executable,
                revision,
                *(
                    engine.env.get(k)
                    for k in (
                        "ELAN_TOOLCHAIN",
                        "LEAN_PATH",
                        "PATH",
                        "PROVER_ROOT",
                        "PROVER_SANDBOX",
                        "PROVER_CONFIG_DIR",
                        "PROVER_LSP_TIMEOUT",
                    )
                ),
            )
            if ident != self._identity or (
                self._proc and self._proc.poll() is not None
            ):
                self._reset()
            self._sequence += 1
            body = {
                "type": "tools/call",
                "id": self._sequence,
                "params": {
                    "session": "document",
                    "name": "inspect_position",
                    "arguments": args,
                },
            }
            frame = (
                json.dumps(body, ensure_ascii=False, allow_nan=False).encode() + b"\n"
            )
            if len(frame) > 4194304:
                self._reset()
                return engine.call("inspect_position", args)
            if self._proc is None:
                env = dict(
                    engine.env,
                    PROVER_NO_MODEL="1",
                    PROVER_NO_SESSIONS="1",
                    PROVER_OFFLINE="1",
                )
                try:
                    self._proc = subprocess.Popen(
                        [engine.executable, "rpc", "--offline", "--no-model"],
                        cwd=engine.root,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        env=env,
                        start_new_session=os.name == "posix",
                    )
                except OSError as exc:
                    raise EngineError(
                        "Cannot start the local inspection service."
                    ) from exc
                self._identity = ident
            try:
                response = self._exchange(self._proc, engine, frame)
                if (
                    not isinstance(response, dict)
                    or response.get("id") != self._sequence
                    or not response.get("success")
                    or response.get("ok") is not True
                    or response.get("tool") != "inspect_position"
                    or not isinstance(response.get("result"), dict)
                ):
                    detail = response.get("error") if isinstance(response, dict) else ""
                    raise EngineError(
                        str(detail or "Invalid local inspection response.")[:4096]
                    )
                result = response["result"]
                if (
                    result.get("base_sha256") != args["base_sha256"]
                    or engine._revision(path) != revision
                    or project_identity(engine.root) != project
                    or not current(engine.root, self._inputs)
                ):
                    raise EngineError("Discarded analysis after a project change.")
                return result
            except (EngineError, OSError, ValueError, RecursionError):
                self._reset(abort=True)
                raise

    @staticmethod
    def _exchange(proc, engine, frame):
        # A pipe read can block on every platform. Keep cancellation and the
        # hard deadline on the caller thread, including during a large write.
        answer = []

        def io():
            try:
                proc.stdin.write(frame)
                proc.stdin.flush()
                answer.append(proc.stdout.readline(16_777_217))
            except (OSError, ValueError):
                return

        worker = threading.Thread(target=io, daemon=True)
        deadline = time.monotonic() + engine.timeout
        worker.start()
        while worker.is_alive():
            if engine.cancelled():
                raise Cancelled("Cancelled.")
            left = deadline - time.monotonic()
            if left <= 0:
                raise Timeout("The language server reached its deadline.")
            worker.join(min(0.06, left))
        if engine.cancelled():
            raise Cancelled("Cancelled.")
        if not answer or len(answer[0]) > 16_777_216 or not answer[0].endswith(b"\n"):
            raise EngineError(
                "The local language server stopped or exceeded the reply limit."
            )
        return json.loads(answer[0])
