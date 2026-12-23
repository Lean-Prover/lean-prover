"""The language server client (agent/lsp.py): with a real `lean --server`, and its message framing alone."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent import lsp
from tests.lean_project import make_project, needs_lean

TEXT = """import Demo.Basic

theorem helper : 1 = 1 := by
  rfl

theorem t (𝕜 : Nat) (h : 𝕜 = 2) : 𝕜 + 1 = 3 := by
  have h2 : 𝕜 = 2 := h
  sorry
"""
START, INSIDE = "𝕜 : Nat\nh : 𝕜 = 2\n⊢ 𝕜 + 1 = 3", "𝕜 : Nat\nh, h2 : 𝕜 = 2\n⊢ 𝕜 + 1 = 3"


@pytest.fixture
def client(tmp_path):
    root = make_project(tmp_path / "demo")
    file = root / "Work.lean"
    file.write_text(TEXT, encoding="utf-8")
    with lsp.LeanLSP(root, file) as client:
        yield client
    assert client._proc is None


@needs_lean
def test_goals_follow_the_text(client) -> None:
    assert client.goals(7, 2) == INSIDE
    assert client.goal_at_end(TEXT) == START                      # `sorry` closes the goal, so: what is to be proved
    for end, goal in (("  constructor", INSIDE), ("  omega", START), ("  skip", INSIDE)):
        text = TEXT.replace("  sorry", end)
        client.update(text)
        assert client.goal_at_end(text) == goal, end
    assert client.goals(0, 0) is None                             # nothing to prove in an import


@needs_lean
def test_a_server_that_died_is_started_again(client) -> None:
    assert client.goals(7, 2) == INSIDE
    client._proc.kill()
    client._proc.wait()
    assert client.goals(7, 2) == INSIDE


@needs_lean
def test_no_server_no_goals(client, monkeypatch) -> None:
    monkeypatch.setattr(lsp, "sandbox_cmd", lambda *_: ["there-is-no-such-program"])
    assert client.goals(7, 2) is None
    monkeypatch.setattr(lsp, "sandbox_cmd", lambda *_: ["true"])      # ends at once
    assert client.goals(7, 2) is None


# ---- without Lean ----

@pytest.fixture
def unstarted(tmp_path, monkeypatch):
    """A client whose server is never started."""
    file = tmp_path / "T.lean"
    file.write_text(TEXT, encoding="utf-8")
    client = lsp.LeanLSP(tmp_path, file)
    client._opened = True
    client._ensure_started = lambda: True  # type: ignore[method-assign]
    client._send = lambda _message: None  # type: ignore[method-assign]
    yield client
    client._proc = None


def test_width_is_counted_in_utf16() -> None:
    assert [lsp._width(line) for line in ("", "⊢ ℕ", "𝕜")] == [0, 3, 2]


class _ShortReadPipe:
    """Pipe stub whose read() returns at most `chunk` bytes per call,
    mimicking kernel-level partial reads on a raw (bufsize=0) pipe."""

    def __init__(self, data: bytes, chunk: int = 3) -> None:
        self._buf = bytearray(data)
        self._chunk = chunk

    def readline(self) -> bytes:
        i = self._buf.find(b"\n")
        if i < 0:
            out = bytes(self._buf)
            self._buf.clear()
            return out
        out = bytes(self._buf[: i + 1])
        del self._buf[: i + 1]
        return out

    def read(self, n: int) -> bytes:
        n = min(n, self._chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


def _frame(payload: dict) -> bytes:
    body = json.dumps(payload).encode()
    return b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body


def test_read_msg_reassembles_short_pipe_reads(unstarted: lsp.LeanLSP) -> None:
    """A body delivered in several short reads must be reassembled before
    JSON parsing (regression: single read(n) truncated mid-frame)."""
    msg = {"jsonrpc": "2.0", "id": 7, "result": {"ok": True}}
    unstarted._proc = SimpleNamespace(stdout=_ShortReadPipe(_frame(msg)))
    assert unstarted._read_msg() == msg


def test_read_msg_returns_none_on_eof_mid_body(unstarted: lsp.LeanLSP) -> None:
    payload = json.dumps({"jsonrpc": "2.0", "id": 7}).encode()
    frame = b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload[:5]
    unstarted._proc = SimpleNamespace(stdout=_ShortReadPipe(frame))
    assert unstarted._read_msg() is None


# ------------------------------------------------------- server restart state


def test_ensure_started_resets_opened_for_new_process(
        unstarted: lsp.LeanLSP, monkeypatch) -> None:
    """After a respawn the new server never saw didOpen, so `_opened` must
    reset (regression: stale flag permanently disabled goal feedback)."""
    assert unstarted._opened is True
    # Restore the real method: the fixture stubs `_ensure_started`.
    monkeypatch.setattr(unstarted, "_ensure_started",
                        lsp.LeanLSP._ensure_started.__get__(unstarted))
    monkeypatch.setattr(unstarted, "_request", lambda *a, **k: {"result": {}})
    proc = SimpleNamespace(pid=4242, poll=lambda: None)
    monkeypatch.setattr(lsp.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(lsp.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(lsp.os, "killpg", lambda pgid, sig: None)
    try:
        assert unstarted._ensure_started() is True
        assert unstarted._opened is False
    finally:
        unstarted._proc = None


def test_send_and_read_without_a_process_are_noops(unstarted: lsp.LeanLSP) -> None:
    """No server yet: framing must not assert — callers treat None as unavailable.

    Regression: `_send`/`_read_msg` used `assert self._proc ...`, which
    disappears under `python -O` and raised AssertionError before that.
    """
    unstarted._proc = None
    unstarted._send({"jsonrpc": "2.0", "method": "x"})  # must not raise
    assert unstarted._read_msg() is None
    assert unstarted._read_exact(3) is None


def test_kill_clears_opened_flag(unstarted: lsp.LeanLSP, monkeypatch) -> None:
    """The timeout path kills the process group; `_opened` must not survive."""
    unstarted._opened = True
    unstarted._proc = SimpleNamespace(pid=123, poll=lambda: None)
    monkeypatch.setattr(lsp.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(lsp.os, "killpg", lambda pgid, sig: None)
    try:
        unstarted._kill()
        assert unstarted._opened is False
    finally:
        unstarted._proc = None
