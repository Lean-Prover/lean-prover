"""`prover chat`: the tools it gives the model, and the conversation in a real terminal."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import chats, mcp_files, rpc, tools
from agent.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from agent.paths import ProverPaths
from agent.permissions import PermissionStore, acl_before_tool_call
from tests.lean_project import make_project, needs_lean

ROOT = Path(__file__).resolve().parent.parent


def call(cwd: Path, name: str, **args) -> dict:
    return asyncio.run(next(t for t in tools.lean_tools(cwd) if t.name == name).execute(args))


def test_the_tools_are_those_of_the_mcp_server(tmp_path, monkeypatch) -> None:
    names = [t.name for t in tools.lean_tools(tmp_path)]
    assert names == [t["name"] for t in mcp_files.TOOLS] and len(names) == 6
    assert rpc._handle_frame({"type": "tools/list", "id": 1})["tools"] == names

    seen = []
    monkeypatch.setitem(mcp_files.HANDLERS, "check_file", lambda args, _tell, _stop: seen.append(args) or {"ok": "ℕ"})
    assert json.loads(call(tmp_path, "check_file", path="A.lean", against="/other/B.lean")["content"]) == {"ok": "ℕ"}
    assert seen == [{"path": str(tmp_path / "A.lean"), "against": "/other/B.lean"}]
    assert call(tmp_path, "check_file") == {"is_error": True, "content": "missing required argument 'path'"}


def test_an_interrupted_call_ends_its_thread(tmp_path, monkeypatch) -> None:
    started, ended = threading.Event(), threading.Event()

    def slow(_args, _tell, stop) -> dict:
        started.set()
        while not stop():
            time.sleep(0.01)
        ended.set()
        return {}

    monkeypatch.setitem(mcp_files.HANDLERS, "fill_gaps", slow)

    async def interrupted() -> None:
        fill = next(t for t in tools.lean_tools(tmp_path) if t.name == "fill_gaps")
        running = asyncio.ensure_future(fill.execute({"path": "A.lean"}))
        await asyncio.to_thread(started.wait, 10)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    asyncio.run(interrupted())
    assert ended.wait(10)


def test_only_what_changes_something_is_asked_for(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("PROVER_PERMISSION_MODE", raising=False)
    store = PermissionStore(tmp_path / "permissions.json")
    asked = []
    gate = acl_before_tool_call(store, tmp_path, ask=lambda call: asked.append(call.name))

    def blocked(name: str, **args) -> bool:
        asked.clear()
        return asyncio.run(gate(SimpleNamespace(name=name, arguments=args)))[0]

    changing = [("bash", {"command": "ls"}), ("write", {"path": "a"}), ("edit", {"path": "a"}), ("fill_gaps", {"path": "a", "write": True})]
    for name, args in changing:
        assert blocked(name, **args) and asked == [name]
    assert not blocked("fill_gaps", path="a") and not blocked("read", path="a") and not asked
    store.add_rule("bash", "lake build", allow=True)
    store.add_rule("read", "secret", allow=False)
    store.save()                                           # from now on there are settings, in the mode `ask`
    assert not blocked("bash", command="lake build Demo") and not asked
    assert blocked("bash", command="ls") and asked == ["bash"]
    assert blocked("read", path="secret.txt") and not asked
    assert not blocked("read", path="a")
    store.mode = "auto"
    store.save()
    assert not blocked("write", path="a") and not asked
    (tmp_path / "permissions.json").write_text("{")        # a rule may be lost in it
    store.reload()
    assert blocked("write", path="a") and not asked


# ---- in a terminal ----

class Model:
    """An OpenAI-compatible server that gives the replies of a list: a text, a tool call, or `None` to say nothing."""

    def __init__(self, *replies) -> None:
        self.asked: list[dict] = []
        self.waiting = threading.Event()
        replies = list(replies)
        model = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                model.asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                reply = replies.pop(0)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if isinstance(reply, dict):
                    delta = {"tool_calls": [{"index": 0, "id": f"c{len(replies)}", "type": "function", "function": {
                        "name": reply["tool"], "arguments": json.dumps(reply["args"])}}]}
                    self.event({"delta": delta}, {"delta": {}, "finish_reason": "tool_calls"})
                elif reply is None:
                    self.event({"delta": {"content": "Let me think"}})
                    model.waiting.set()
                    time.sleep(30)
                else:
                    self.event({"delta": {"content": reply}}, {"delta": {}, "finish_reason": "stop"})

            def event(self, *choices) -> None:
                for choice in choices:
                    self.wfile.write(f"data: {json.dumps({'id': 'x', 'choices': [{'index': 0, **choice}]})}\n\n".encode())
                    self.wfile.flush()

            def log_message(self, *_args) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.http.server_port}/v1"


class Terminal:
    def __init__(self, model: Model, cwd: Path, home: Path, *options: str) -> None:
        self.main, side = pty.openpty()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI_", "ANTHROPIC_", "PROVER_"))}
        self.process = subprocess.Popen(
            [sys.executable, "-m", "agent.main", "chat", "--model", "scripted", *options], stdin=side, stdout=side, stderr=side,
            cwd=cwd, start_new_session=True, preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),  # noqa: PLW1509
            env={**env, "PYTHONPATH": str(ROOT), "PROVER_CONFIG_DIR": str(home), "OPENAI_API_KEY": "not-a-key", "OPENAI_BASE_URL": model.url,
                 "TERM": "xterm"})
        os.close(side)
        self.text = ""

    def until(self, pattern: str, seconds: float = 60) -> str:
        """What appears up to the pattern, without colours."""
        end = time.monotonic() + seconds
        while not (found := re.search(pattern, self.text)):
            assert time.monotonic() < end, f"waiting for {pattern!r}, saw: {self.text!r}"
            if select.select([self.main], [], [], 0.2)[0]:
                try:
                    data = os.read(self.main, 65536)
                except OSError:
                    data = b""
                assert data, f"ended while waiting for {pattern!r}, saw: {self.text!r}"
                self.text += re.sub(r"\x1b\[[?0-9;]*[a-zA-Z]", "", data.decode("utf-8", "replace"))
        before, self.text = self.text[:found.end()], self.text[found.end():]
        return before

    def type(self, text: str) -> None:
        if text == "\x03":
            time.sleep(0.5)        # like a person: Python's input() misses one that comes before it waits for a key
        os.write(self.main, text.encode())


@pytest.fixture
def terminal(tmp_path):
    opened = []

    def start(cwd: Path, *replies, options: tuple[str, ...] = ()) -> tuple[Terminal, Model]:
        model = Model(*replies)
        opened.append((Terminal(model, cwd, tmp_path / "home", *options), model))
        return opened[-1]

    (tmp_path / "home").mkdir()
    yield start
    for running, model in opened:
        if running.process.poll() is None:
            os.killpg(running.process.pid, signal.SIGKILL)
        running.process.wait()
        os.close(running.main)
        model.http.shutdown()


def test_ctrl_c_stops_the_answer_and_not_the_chat(terminal, tmp_path) -> None:
    chat, model = terminal(tmp_path, None, "Fine.")
    chat.until("> ")
    chat.type("think\r")
    chat.until("Let me think")
    chat.type("\x03")
    chat.until("stopped.*\n> ", 10)
    chat.type("two\rlines\r")                               # pasted as one text
    chat.until("Fine.")
    chat.until("> ")
    assert [m["content"] for m in model.asked[-1]["messages"] if m["role"] == "user"] == ["think\n\ntwo\nlines"]
    chat.type("\x03")                                      # at the prompt it ends the chat, the first time
    assert chat.process.wait(10) == 0


def test_commands_and_changes_are_asked_for(terminal, tmp_path) -> None:
    def write(name: str) -> dict:
        return {"tool": "write", "args": {"path": name, "content": "one\ntwo"}}

    touch = {"tool": "bash", "args": {"command": "touch made\x1b[2K\u202e\n# done"}}
    chat, _ = terminal(tmp_path, touch, touch, write("a.txt"), write("b.txt"), touch, "Over.", touch, "Out.")
    chat.until("> ")
    chat.type("go\r")
    assert "  $ touch made[2K\r\n  $ # done\r\n" in chat.until(r"Allow bash\?.*: ")          # nothing hidden
    chat.type("\r")
    chat.until("did not allow")
    chat.until(r"Allow bash\?.*: ")
    chat.type("\x03")                                      # stops the answer, like anywhere else
    chat.until("stopped.*\n> ")
    assert not list(tmp_path.glob("made*"))
    chat.type("go on\r")
    assert "  a.txt\r\n  + one\r\n  + two\r\n" in chat.until(r"Allow write\?.*: ")
    chat.type("a\r")
    assert "Allow write" not in chat.until(r"Allow bash\?.*: ")
    assert (tmp_path / "a.txt").exists() and (tmp_path / "b.txt").exists()
    chat.type("n\r")
    chat.until("Over.")
    (tmp_path / "home" / "permissions.json").write_text('{"mode": "auto", "rules": {}}')         # read at every call
    chat.until("> ")
    chat.type("again\r")
    assert "Allow" not in chat.until("Out.")
    assert list(tmp_path.glob("made*"))


def test_a_chat_goes_on_later(terminal, tmp_path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "x.txt").write_text("forty-two")
    first, _ = terminal(tmp_path / "a", {"tool": "read", "args": {"path": "x.txt"}}, "It says 42.", None)
    first.until("> ")
    first.type("read x\r")
    first.until("It says 42.")
    first.until("> ")
    busy, _ = terminal(tmp_path / "a", options=("--continue",))
    busy.until("is open in another terminal")
    assert busy.process.wait(10) == 2
    first.type("and more\r")
    first.until("Let me think")
    os.killpg(first.process.pid, signal.SIGKILL)               # the window is closed

    other, _ = terminal(tmp_path / "b", options=("--continue",))
    other.until("no earlier chat in this folder")
    other.until("> ")
    other.type("\x04")
    assert "To go on" not in other.until("\n") and other.process.wait(10) == 0

    again, model = terminal(tmp_path / "a", "Yes, 42.", options=("--continue",))
    assert "goes on after 5 messages, the last ones:\r\n> and more\r\nIt says 42." in again.until("ends the chat")
    again.until("> ")
    again.type("sure?\r")
    again.until("Yes, 42.")
    again.until("> ")
    sent = model.asked[-1]["messages"][1:]
    assert [m["role"] for m in sent] == ["user", "assistant", "tool", "assistant", "user"]
    assert "forty-two" in sent[2]["content"] and sent[-1]["content"] == "and more\n\nsure?"
    again.type("\x04")
    again.until("prover chat --continue")
    assert again.process.wait(10) == 0
    files = list((tmp_path / "home" / "chats").iterdir())
    assert len(files) == 1 and files[0].stat().st_mode & 0o777 == 0o600


def test_a_saved_chat_can_be_damaged(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path))
    assert chats.last(tmp_path) is None
    call = ToolCall(id="c1", name="read", arguments={"path": "ℕ.lean"})
    asked = AssistantMessage(content=[ThinkingContent(thinking="secret", thinking_signature="s"), call])
    chat = chats.Chat(None, tmp_path)
    chat.add(UserMessage(content="old"))
    chat.add(CompactionSummaryMessage(summary="before", tokens_before=5), UserMessage(content="new"))
    chat.add(asked, ToolResultMessage(tool_call_id="c1", tool_name="read", content="text", details={"path": tmp_path}))
    with chat.path.open("a", encoding="utf-8") as fh:
        fh.write(ToolResultMessage(tool_call_id="gone", tool_name="read", content="no call").model_dump_json() + "\n")
        fh.write('{"role": "user", "content": "cut o')
    chat._file.close()
    assert "secret" not in chat.path.read_text(encoding="utf-8")
    read = chats.Chat(chats.last(tmp_path), tmp_path).messages
    assert [m.role for m in read] == ["compactionSummary", "user", "assistant", "toolResult"]
    assert read[2].tool_calls == (call,) and read[3].text == "text"
    for name in ("../up", ".hidden", "a/b", "x" * 101):
        with pytest.raises(ValueError, match="not a name"):
            chats.Chat(name, tmp_path)


def test_a_chat_that_cannot_be_saved_goes_on(terminal, tmp_path) -> None:
    (tmp_path / "home" / "chats").write_text("not a folder")
    chat, _ = terminal(tmp_path, "One.", "Two.")
    chat.until("> ")
    chat.type("a\r")
    chat.until("not saved from here on")
    chat.until("One.")
    chat.until("> ")
    chat.type("b\r")
    assert "not saved" not in chat.until("Two.")


def test_a_long_chat_is_folded(terminal, tmp_path) -> None:
    (tmp_path / "home" / "settings.json").write_text('{"context_window": 12000}')
    (tmp_path / "big.txt").write_text("line of text\n" * 1_500)
    read = {"tool": "read", "args": {"path": "big.txt"}}
    chat, model = terminal(tmp_path, read, read, "Both read.")
    chat.until("> ")
    chat.type("read it twice\r")
    chat.until("older messages folded")
    chat.until("Both read.")
    assert all("read it twice" in request["messages"][1]["content"] for request in model.asked)
    assert '<call>\nread {"path": "big.txt"}\nline of text' in model.asked[-1]["messages"][1]["content"]


@needs_lean
def test_a_proof_from_the_first_try_to_the_check(terminal, tmp_path) -> None:
    project = make_project(tmp_path / "demo")
    (project / "Work.lean").write_text("import Demo.Basic\n\ntheorem t (n : Nat) : Demo.twice n = 2 * n := by\n  sorry\n")
    cache = ProverPaths().config_dir / "cache"                # Lean's helper is compiled once for all tests
    cache.mkdir(parents=True, exist_ok=True)
    (tmp_path / "home" / "cache").symlink_to(cache)
    chat, model = terminal(
        project,
        {"tool": "try_proofs", "args": {"path": "Work.lean", "line": 4, "proofs": ["simp", "unfold Demo.twice; omega"]}},
        {"tool": "edit", "args": {"path": "Work.lean", "edits": [{"old_string": "sorry", "new_string": "unfold Demo.twice; omega"}]}},
        {"tool": "check_file", "args": {"path": "Work.lean"}},
        {"tool": "check_file", "args": {"path": "None.lean"}},
        "It is proved.")
    chat.until("> ")
    chat.type("prove t\r")
    seen = chat.until(r"Allow edit\?.*: ", 200)
    assert "  - sorry\r\n  + unfold Demo.twice; omega\r\n" in seen
    chat.type("y\r")
    seen += chat.until("It is proved", 100)
    results = [m["content"] for m in model.asked[-1]["messages"] if m["role"] == "tool"]
    assert [r["works"] for r in json.loads(results[0])["results"]] == [False, True]
    assert "unfold Demo.twice; omega" in (project / "Work.lean").read_text()
    assert json.loads(results[2])["ok"] is True
    assert re.findall(r"\[tool\] (.*?)\r", seen) == ["try_proofs Work.lean", "edit Work.lean", "check_file Work.lean", "check_file None.lean"]
    assert "[tool error] not a Lean file" in seen
    assert {"find_lemmas", "disprove", "bash"} <= {t["function"]["name"] for t in model.asked[0]["tools"]}
    assert "Lean" in model.asked[0]["messages"][0]["content"]
    chat.until("> ")
    chat.type("\x04")
    assert chat.process.wait(20) == 0
