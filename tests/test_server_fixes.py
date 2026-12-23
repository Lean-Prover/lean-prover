"""Regressions for the stdio servers (MCP, ACP, RPC) and the coding tools."""

from __future__ import annotations

import asyncio
import io
import json
import os
import signal
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import acp, loop, mcp, rpc
from agent.coding_tools import create_coding_tools


@pytest.fixture(autouse=True)
def _hermetic(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("PROVER_PERMISSION_MODE", raising=False)


# --------------------------------------------------------- servers


def converse(monkeypatch, serve, *lines: bytes) -> list:
    """Feed raw lines to a server until EOF; return its replies, parsed strictly."""
    def reject(constant: str) -> None:
        raise ValueError(f"{constant} is not JSON")

    out = io.BytesIO()
    # ASCII streams stand for an unhelpful locale.
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"\n".join(lines) + b"\n"), encoding="ascii"))
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(out, encoding="ascii", write_through=True))
    assert serve() == 0
    return [json.loads(line, parse_constant=reject) for line in out.getvalue().splitlines()]


ODD_LINES = (
    b"[" * 100_000,
    b'{"id": ' + b"9" * 5000 + b', "method": "ping", "type": "get_state"}',
    b'{"id": 1e999, "method": "ping", "type": "get_state"}',
    b'{"id": "\\ud83d", "method": "ping", "type": "get_state"}',
    b'{"id": 1, "method": "p\xffng", "type": "\xff"}',
    b'{"id": 1, "method": ["x"], "type": ["x"]}',
    b"null", b'"text"', b"[1]",
)


@pytest.mark.parametrize("serve", [mcp.serve, acp.serve, rpc.serve_rpc], ids=["mcp", "acp", "rpc"])
def test_odd_input_does_not_end_the_session(monkeypatch, serve) -> None:
    replies = converse(monkeypatch, serve, *ODD_LINES,
                       b'{"id": 99, "method": "ping", "type": "get_state"}')
    assert len(replies) == len(ODD_LINES) + 1
    assert replies[-1]["id"] == 99
    assert "error" not in replies[-1]


def test_mcp_rejects_an_infinite_number(monkeypatch) -> None:
    reply, = converse(monkeypatch, mcp.serve, b'{"id": 1, "method": "tools/call", "params": {"name": '
                      b'"prove_theorem", "arguments": {"statement": "x", "max_steps": 1e999}}}')
    assert reply["result"]["isError"] is True
    assert "must be a number" in reply["result"]["content"][0]["text"]


def test_mcp_answers_batches(monkeypatch) -> None:
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    batches = ([ping, note, {**ping, "id": 2, "method": "tools/list"}, 7], [note], [])
    replies = converse(monkeypatch, mcp.serve, *(json.dumps(b).encode() for b in batches))
    first, empty = replies  # nothing is sent for a batch of notifications
    assert [r["id"] for r in first] == [1, 2, None]
    assert first[0]["result"] == {}
    assert first[1]["result"]["tools"] == mcp.TOOLS
    assert (first[2]["error"]["code"], empty["error"]["code"]) == (-32600, -32600)


def acp_prompt(rid: int, sid: str) -> dict:
    return {"id": rid, "method": "session/prompt", "params": {
        "sessionId": sid, "prompt": [{"type": "text", "text": "theorem t : True"}]}}


def test_acp_cancel_stops_the_running_proof(monkeypatch) -> None:
    started = threading.Semaphore(0)

    def prove(statement, should_stop=lambda: False, **kwargs):
        started.release()
        deadline = time.monotonic() + 1
        while not should_stop() and time.monotonic() < deadline:
            time.sleep(0.01)
        return SimpleNamespace(proved=False, proof="", steps=1)

    monkeypatch.setattr(loop, "prove", prove)
    in_read, in_write = os.pipe()
    out_read, out_write = os.pipe()
    with (open(in_read, encoding="utf-8") as stdin, open(in_write, "w", encoding="utf-8", buffering=1) as client,
          open(out_write, "w", encoding="utf-8") as stdout, open(out_read, encoding="utf-8") as replies):
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(sys, "stdout", stdout)
        server = threading.Thread(target=acp.serve, daemon=True)
        server.start()

        def send(message: dict) -> None:
            client.write(json.dumps(message) + "\n")

        def answer(rid: int) -> dict:
            return next(m for m in map(json.loads, replies) if m.get("id") == rid)["result"]

        send({"id": 1, "method": "session/new", "params": {}})
        sid = answer(1)["sessionId"]
        send(acp_prompt(2, sid))
        assert started.acquire(timeout=10)
        send({"method": "session/cancel", "params": {"sessionId": "another"}})
        send({"method": "session/cancel", "params": {"sessionId": sid}})
        assert answer(2) == {"stopReason": "cancelled"}
        # The cancel is spent: the next prompt runs, also when stdin closes meanwhile.
        send(acp_prompt(3, sid))
        client.close()
        assert answer(3) == {"stopReason": "end_turn"}
        server.join(10)
        assert not server.is_alive()


# --------------------------------------------------------- write and edit


@pytest.fixture
def tools(tmp_path) -> dict:
    return {t["name"]: t["execute"] for t in create_coding_tools(tmp_path)}


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.anyio
async def test_file_modes_are_kept(tmp_path, tools) -> None:
    script = tmp_path / "run.sh"
    script.write_text("echo one\n")
    script.chmod(0o755)
    await tools["edit"]({"path": "run.sh", "old_string": "one", "new_string": "two"})
    assert (script.read_text(), mode(script)) == ("echo two\n", 0o755)
    await tools["write"]({"path": "run.sh", "content": "echo three\n"})
    assert (script.read_text(), mode(script)) == ("echo three\n", 0o755)

    (tmp_path / "plain").touch()  # created with the umask in force
    await tools["write"]({"path": "new.txt", "content": "x"})
    assert mode(tmp_path / "new.txt") == mode(tmp_path / "plain")


@pytest.mark.anyio
async def test_line_endings_are_kept(tmp_path, tools) -> None:
    dos = tmp_path / "win.bat"
    dos.write_bytes(b"echo off\r\nset A=1\r\nset B=2\r\n")
    await tools["edit"]({"path": "win.bat", "old_string": "A=1\nset", "new_string": "A=9\nSET"})
    assert dos.read_bytes() == b"echo off\r\nset A=9\r\nSET B=2\r\n"

    mixed = tmp_path / "mixed.txt"
    mixed.write_bytes(b"one\r\ntwo\r\nthree\nfour\n")
    await tools["edit"]({"path": "mixed.txt", "old_string": "four", "new_string": "4"})
    assert mixed.read_bytes() == b"one\r\ntwo\r\nthree\n4\n"

    await tools["write"]({"path": "win.bat", "content": "a\r\nb\n"})
    assert dos.read_bytes() == b"a\r\nb\n"


@pytest.mark.anyio
@pytest.mark.parametrize(("tool", "arguments"), [
    ("write", {}), ("write", {"content": None}), ("write", {"content": {"a": 1}}),
    ("edit", {"old_string": "data"}), ("edit", {"old_string": "data", "new_string": None}),
    ("edit", {"edits": [{"old_string": "data", "new_string": 5}]})])
async def test_missing_text_does_not_change_the_file(tmp_path, tools, tool, arguments) -> None:
    path = tmp_path / "important.txt"
    path.write_text("data\n")
    result = await tools[tool]({"path": "important.txt", **arguments})
    assert result["is_error"] is True
    assert path.read_text() == "data\n"


# --------------------------------------------------------- read


@pytest.mark.anyio
async def test_cut_read_says_where_to_go_on(tmp_path, tools) -> None:
    (tmp_path / "big.txt").write_text("".join(f"line {i:05d} {'x' * 60}\n" for i in range(1500)))
    result = await tools["read"]({"path": "big.txt"})
    assert result["truncated"] is True
    head, marker, tail = result["content"].partition("\n[... ")
    shown = head.count("\n")
    assert f"{1500 - shown - 8} more lines truncated after the first {shown}]" in marker + tail
    assert "line 01499" in tail
    following = await tools["read"]({"path": "big.txt", "offset": shown})
    assert following["content"].startswith(f"line {shown:05d} ")

    (tmp_path / "long.txt").write_text("x" * 100_000)
    result = await tools["read"]({"path": "long.txt"})
    assert "truncated inside the first line]" in result["content"]
    assert len(result["content"]) < 52_000


# --------------------------------------------------------- bash


@pytest.mark.anyio
async def test_background_process_does_not_hold_up_the_command(tools) -> None:
    result = await tools["bash"]({"command": "sleep 30 & echo $!", "timeout": 5})
    pid, note = result["content"].splitlines()
    os.kill(int(pid), signal.SIGKILL)  # raises if it was not left running
    assert "background process is still running" in note
    assert "is_error" not in result


@pytest.mark.anyio
async def test_timeout_ends_every_child_and_keeps_the_output(tools) -> None:
    result = await tools["bash"]({"command": "sleep 30 & echo $!; wait", "timeout": 1})
    assert result["is_error"] is True
    pid, note = result["content"].splitlines()
    assert note == "command timed out after 1 s"
    for _ in range(100):
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.02)
    pytest.fail("the child outlived the timeout")


@pytest.mark.anyio
async def test_command_does_not_read_the_provers_stdin(tools) -> None:
    """In a stdio server that is the protocol stream; in the TUI, the keyboard."""
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"next request")
    os.close(write_fd)
    saved = os.dup(0)
    os.dup2(read_fd, 0)
    try:
        result = await tools["bash"]({"command": "cat"})
    finally:
        os.dup2(saved, 0)
        os.close(saved)
    left = os.read(read_fd, 100)
    os.close(read_fd)
    assert (result["content"], left) == ("(exit 0)", b"next request")


@pytest.mark.anyio
async def test_long_output_keeps_its_start_and_end(tools) -> None:
    result = await tools["bash"]({"command": "seq 1 400000"})
    assert result["truncated"] is True
    assert result["content"].startswith("1\n2\n3\n")
    assert result["content"].endswith("\n400000\n")
    assert "MB truncated]" in result["content"]
    assert len(result["content"]) < 52_000


@pytest.mark.anyio
async def test_exit_code_is_part_of_the_text(tools) -> None:
    result = await tools["bash"]({"command": "echo compiling; exit 3"})
    assert (result["content"], result["exit_code"]) == ("compiling\n(exit 3)", 3)
    result = await tools["bash"]({"command": "echo fine"})
    assert result == {"content": "fine\n"}
