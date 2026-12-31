"""Lean LSP client: goal-state feedback via `lean --server` + widget RPC.

The Lean 4 language server exposes interactive goal states through the
`Lean.Widget.getInteractiveGoals` RPC procedure (the same one the VS Code
infoview uses). We drive a short-lived server over stdio JSON-RPC so the
repair loop can feed the model the actual open goals, not just error text.

Falls back to None on any failure — the loop must work with errors alone.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
from copy import deepcopy
from pathlib import Path
from typing import Self
from urllib.parse import quote

from .lean import project_env, sandbox_cmd

_THEOREM_RE = re.compile(r"(?:@\[[^\]]*\]\s*)?(?:(?:private|protected|nonrec)\s+)*(?:theorem|lemma|example)\b")
LSP_TIMEOUT = float(os.environ.get("PROVER_LSP_TIMEOUT", "90"))


def file_uri(path: Path) -> str:
    return "file://" + quote(str(path))


def _tt_str(tt) -> str:
    """Flatten Lean's TaggedText JSON to plain text."""
    if isinstance(tt, dict):
        if "text" in tt:
            return tt["text"]
        if "tag" in tt:
            return _tt_str(tt["tag"][1])
        if "append" in tt:
            return "".join(_tt_str(c) for c in tt["append"])
        if "group" in tt:
            return _tt_str(tt["group"])
    return ""


def _width(line: str) -> int:
    """The length of a line as the protocol counts it: `𝕜` is two units."""
    return len(line.encode("utf-16-le")) // 2


def apply_text_edits(source: str, edits: list[dict]) -> str:
    """Apply simultaneous LSP text edits to a string, rejecting invalid UTF-16 ranges."""
    rows = source.split("\n")
    starts = [0]
    for row in rows[:-1]:
        starts.append(starts[-1] + len(row) + 1)

    def offset(position: dict) -> int:
        line, column = position["line"], position["character"]
        if type(line) is not int or not 0 <= line < len(rows) or type(column) is not int:
            raise ValueError("invalid edit position")
        encoded = rows[line].removesuffix("\r").encode("utf-16-le")
        if not 0 <= 2 * column <= len(encoded):
            raise ValueError("edit column outside line")
        return starts[line] + len(encoded[:2 * column].decode("utf-16-le"))

    replacements = []
    for edit in edits:
        start, end = offset(edit["range"]["start"]), offset(edit["range"]["end"])
        if end < start or not isinstance(edit["newText"], str):
            raise ValueError("invalid text edit")
        replacements.append((start, end, edit["newText"]))
    cursor, parts = 0, []
    for start, end, replacement in sorted(replacements, key=lambda r: r[:2]):
        if start < cursor:
            raise ValueError("overlapping text edits")
        parts.extend([source[cursor:start], replacement])
        cursor = end
    return "".join([*parts, source[cursor:]])


def format_goals(result: dict) -> str | None:
    """Render a getInteractiveGoals result as an infoview-style string."""
    goals = result.get("goals") or []
    parts = []
    for g in goals:
        lines = []
        for hyp in g.get("hyps", []):
            names = ", ".join(hyp.get("names", []))
            lines.append(f"{names} : {_tt_str(hyp.get('type', {}))}")
        lines.append(g.get("goalPrefix", "⊢") + _tt_str(g.get("type", {})))
        parts.append("\n".join(lines))
    return "\n\n".join(parts) if parts else None


class LeanLSP:
    """One `lean --server` session bound to one file."""

    def __init__(self, lean_dir: Path, lean_file: Path):
        self.lean_dir = lean_dir
        self.lean_file = lean_file
        self.uri = file_uri(lean_file)
        self.version = 1
        self._next_id = 0
        self._opened = False  # didOpen sent for current server process
        self.source: str | None = None
        self._diagnostics: list[dict] = []
        self._synchronized = 0
        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()

    def _send(self, obj: dict) -> None:
        if self._proc is None or self._proc.stdin is None:
            return  # no server: callers treat the result as unavailable
        data = json.dumps(obj).encode()
        body = memoryview(b"Content-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
        while body:
            sent = self._proc.stdin.write(body)
            if not sent:
                raise BrokenPipeError("language server closed stdin")
            body = body[sent:]
        self._proc.stdin.flush()

    def _request(self, method: str, params: dict, timeout: float | None = None) -> dict | None:
        """Send a request and block until its response arrives. None on failure."""
        timeout = LSP_TIMEOUT if timeout is None else timeout
        self._next_id += 1
        rid = self._next_id
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except (OSError, ValueError):
            return None
        return self._wait_for(rid, timeout)

    def _wait_for(self, rid: int, timeout: float) -> dict | None:
        deadline = threading.Timer(timeout, self._kill)
        deadline.start()
        try:
            while True:
                msg = self._read_msg()
                if msg is None:
                    return None
                if msg.get("method") == "textDocument/publishDiagnostics":
                    params = msg.get("params") or {}
                    if params.get("uri") == self.uri and params.get("version") == self.version - 1:
                        if not params.get("isIncremental"):
                            self._diagnostics.clear()
                        self._diagnostics.extend(params.get("diagnostics", []))
                    continue
                if "method" in msg and "id" in msg:
                    # Acknowledge refreshes. Never execute server requests to edit files.
                    reply = {"jsonrpc": "2.0", "id": msg["id"]}
                    if msg["method"].endswith("/refresh"):
                        reply["result"] = None
                    else:
                        reply["error"] = {"code": -32601, "message": "unsupported client method"}
                    self._send(reply)
                    continue
                # The server sends requests too, numbered 0, 1, 2… like ours.
                if msg.get("id") == rid and "method" not in msg:
                    return msg
        finally:
            deadline.cancel()

    def _read_exact(self, n: int) -> bytes | None:
        """Read exactly `n` bytes; None on EOF or short read (stream lost)."""
        if self._proc is None or self._proc.stdout is None:
            return None
        buf = bytearray()
        while len(buf) < n:
            chunk = self._proc.stdout.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _read_msg(self) -> dict | None:
        if self._proc is None or self._proc.stdout is None:
            return None  # no server: no message to read
        headers = {}
        line = self._proc.stdout.readline()
        if not line:
            return None
        while line.strip():
            k, _, v = line.decode("utf-8", "replace").partition(":")
            headers[k.strip()] = v.strip()
            line = self._proc.stdout.readline()
        try:
            n = int(headers.get("Content-Length", "0"))
            if n <= 0:
                return None
            body = self._read_exact(n)
            if body is None:
                return None
            return json.loads(body)
        except (ValueError, json.JSONDecodeError):
            return None

    def _kill(self) -> None:
        """Kill the entire LSP process group.

        `lake env lean --server` spawns `lean --server`, which spawns one
        `lean --worker` (~1GB) per file. Killing only the direct child
        orphans the rest; killing the session group (start_new_session)
        takes the whole tree down.
        """
        if self._proc and self._proc.poll() is None:
            try:
                pgid = os.getpgid(self._proc.pid)
                # Guard against pgid <= 0 (killpg(0, ...) nukes our own group!)
                # and against killing our own process group if start_new_session
                # wasn't in effect or a PID was recycled.
                if pgid > 0 and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    self._proc.kill()
            except OSError:
                try:
                    self._proc.kill()
                except OSError:
                    pass
        # The server is gone: the next one must see didOpen again.
        self._opened = False

    def _ensure_started(self) -> bool:
        if self._proc and self._proc.poll() is None:
            return True
        try:
            self._proc = subprocess.Popen(
                sandbox_cmd(["lake", "env", "lean", "--server"], self.lean_dir),
                cwd=self.lean_dir,
                env=project_env(self.lean_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                start_new_session=True,  # own process group → killpg in close()
            )
        except OSError:
            return False
        # Fresh server process: any didOpen from the previous one is void.
        self._opened = False
        init = self._request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": file_uri(self.lean_dir),
                "capabilities": {},
            },
        )
        if init is None or "error" in init:
            self.close()
            return False
        try:
            self._send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        except OSError:
            self.close()
            return False
        return True

    def open_file(self) -> bool:
        with self._lock:
            if not self._ensure_started():
                return False
            if not self._opened:
                text = self.lean_file.read_bytes().decode("utf-8")
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didOpen",
                        "params": {
                            "textDocument": {
                                "uri": self.uri,
                                "languageId": "lean",
                                "version": self.version,
                                "text": text,
                            }
                        },
                    }
                )
                self.version += 1
                self._opened = True
                self.source = text
                self._diagnostics.clear()
            return True

    def update(self, text: str) -> None:
        """Push new file contents (didChange) so the next query sees them."""
        with self._lock:
            if not self._ensure_started() or not self._opened:
                return
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/didChange",
                    "params": {
                        "textDocument": {"uri": self.uri, "version": self.version},
                        "contentChanges": [{"text": text}],
                    },
                }
            )
            self.version += 1
            self.source = text
            self._diagnostics.clear()

    def diagnostics(self) -> tuple[int, list[dict]]:
        """Wait for the complete diagnostic set of this document revision."""
        with self._lock:
            version = self.version - 1
            if not self._opened or not version:
                raise ValueError("language server document is not open")
            if self._synchronized != version:
                response = self._request("textDocument/waitForDiagnostics", {"uri": self.uri, "version": version})
                if response is None or "error" in response or "result" not in response:
                    raise ValueError("Lean could not synchronize diagnostics for this revision")
                self._synchronized = version
            return version, deepcopy(self._diagnostics)

    def has_revision(self, source: str, version: int) -> bool:
        return self._opened and self.version == version + 1 and self.source == source

    def goals(self, line: int, character: int) -> str | None:
        """Goal state at a 0-indexed LSP position, or None if unavailable."""
        with self._lock:
            if not self.open_file():
                return None
            td = {"uri": self.uri}
            pos = {"line": line, "character": character}
            resp = self._request(
                "$/lean/rpc/connect", {"uri": self.uri}
            )
            if resp is None or "error" in resp:
                return None
            sid = resp.get("result", {}).get("sessionId")
            inner = {"textDocument": td, "position": pos}
            resp = self._request(
                "$/lean/rpc/call",
                {
                    "sessionId": sid,
                    "method": "Lean.Widget.getInteractiveGoals",
                    "textDocument": td,
                    "position": pos,
                    "params": inner,
                },
            )
            if resp is None or "error" in resp or resp.get("result") is None:
                return None
            return format_goals(resp["result"])

    def goal_at_end(self, text: str) -> str | None:
        """Open goal state for `text` (already updated to server).

        Tries, in order: end of last non-empty line, end of the `:= by`
        signature line (the initial goal), so that `sorry` bodies still yield
        a goal state rather than nothing.
        """
        lines = text.splitlines()
        idx = len(lines) - 1
        while idx >= 0 and not lines[idx].strip():
            idx -= 1

        candidates = []
        if idx >= 0:
            candidates.append((idx, _width(lines[idx])))
        # Helper lemmas above the theorem have goals too: start at the theorem.
        starts = [i for i, ln in enumerate(lines) if _THEOREM_RE.match(ln)]
        first = starts[-1] if starts else 0
        for i, ln in enumerate(lines[first:], first):
            if ":=" in ln and "by" in ln:
                candidates.append((i, _width(ln)))
        for line, char in candidates:
            goals = self.goals(line, char)
            if goals:
                return goals
        return None

    def close(self) -> None:
        with self._lock:
            if self._proc is not None:
                self._kill()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # Already SIGKILLed; block to reap the zombie so the PID
                    # is not leaked across many sessions.
                    self._proc.wait()
                self._proc = None
            self._opened = False
            self.version = 1
            self._synchronized = 0
            self._diagnostics.clear()
            self.source = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: S110, BLE001 — never let finalization raise
            pass
