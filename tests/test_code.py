"""Offline coding sessions, tool boundaries and subprocess isolation."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import sys

import pytest

from agent import cli_coding, coding_session, lean, mcp_files
from agent.coding_tools import create_coding_tools
from agent.messages import AssistantMessage, TextContent, ToolCall
from agent.permissions import PermissionStore
from agent.provider_events import AssistantDoneEvent, AssistantErrorEvent


class Script:
    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.sent = []

    async def stream_response(self, *, model, messages, **kwargs):
        self.sent.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            error = AssistantMessage(model=model, stop_reason="error", error_message=str(reply))
            yield AssistantErrorEvent(reason="error", error=error)
            return
        if isinstance(reply, list):
            message = AssistantMessage(model=model, content=reply, stop_reason="toolUse")
        else:
            message = AssistantMessage(model=model, content=reply)
        yield AssistantDoneEvent(reason=message.stop_reason, message=message)


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    for name in ("PROVER_PROVIDER", "PROVER_NO_MODEL", "PROVER_SANDBOX", "PROVER_PERMISSION_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("PROVER_MODEL", "fake")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def tool(name, **args):
    return ToolCall(id=name, name=name, arguments=args)


def code(monkeypatch, capsys, provider, *argv, status=0):
    monkeypatch.setattr(coding_session, "make_provider", lambda config: provider)
    assert cli_coding.main(["code", "--json", *argv]) == status
    return json.loads(capsys.readouterr().out)


def test_stdin_and_continuation(monkeypatch, capsys, project):
    fake = Script([TextContent(text="Working"), tool("read", path="test")], "First.", "Second.")
    (project / "test").write_text("document")
    monkeypatch.setattr(sys, "stdin", io.StringIO("long\nrequest"))
    result = code(monkeypatch, capsys, fake, "-", "--session-id", "x", "--model", "custom", "--provider", "ollama")
    assert result == {"session_id": "x", "answer": "First.", "model": "custom",
                      "error": None, "tools": [{"name": "read", "path": "test"}]}
    assert fake.sent[0][0].text == "long\nrequest"
    assert fake.sent[1][-1].text == "document"
    assert code(monkeypatch, capsys, fake, "Go on", "--continue")["session_id"] == "x"
    assert fake.sent[-1][-2].text == "First."


def test_noninteractive_defaults_and_explicit_grants(monkeypatch, capsys, project):
    write = tool("write", path="a.txt", content="new")
    shell = tool("bash", command="touch b")
    nested = tool("fill_gaps", path="A.lean", use_model=True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("unexpected prompt"))
    denied = code(monkeypatch, capsys, Script([write, shell, nested], "Done."), "go")
    assert all("permission denied" in t["error"] for t in denied["tools"])
    assert not (project / "a.txt").exists() and not (project / "b").exists()
    store = PermissionStore()
    store.add_rule("write", "a.txt", True)
    store.save()
    accepted = code(monkeypatch, capsys, Script([write, shell], "ok"), "go")
    assert (project / "a.txt").read_text() == "new"
    assert accepted["tools"][0]["written"] and "permission denied" in accepted["tools"][1]["error"]


def test_grants_ignore_unrelated_model_supplied_fields():
    store = PermissionStore()
    store.add_rule("write", "safe.txt", True)
    store.add_rule("bash", "git status", True)
    assert store.check("write", {"path": "other", "command": "safe.txt"}) == "deny"
    assert store.check("write", {"content": "safe.txt"}) == "deny"
    assert store.check("bash", {"path": "git status"}) == "deny"


def test_no_project_escape_and_no_unearned_verification(monkeypatch, capsys, project):
    (project / "link").symlink_to(project.parent)
    monkeypatch.setitem(mcp_files.HANDLERS, "check_file", lambda *_: {"ok": False})
    fake = Script([tool("read", path=".env"), tool("check_file", path="X.lean", against="link/A.lean")],
                  [tool("check_file", path="X.lean")], "I proved it.")
    result = code(monkeypatch, capsys, fake, "go")
    assert "private" in result["tools"][0]["error"]
    assert "workspace" in result["tools"][1]["error"]
    assert result["tools"][2]["ok"] is False and "proved" not in result


def test_invalid_input_errors_and_budget(monkeypatch, capsys):
    for argv in [[], [""], ["go", "--max-turns", "0"], ["go", "--cwd", "missing"]]:
        assert code(monkeypatch, capsys, Script(), *argv, status=2)["error"]
    fake = Script([tool("read", path="missing")])
    assert "max_turns" in code(monkeypatch, capsys, fake, "go", "--max-turns", "1", status=1)["error"]
    assert code(monkeypatch, capsys, Script(Exception("unavailable")), "go", status=1)["error"] == "unavailable"
    monkeypatch.setenv("PROVER_NO_MODEL", "1")
    assert "disabled" in code(monkeypatch, capsys, Script(), "go", status=2)["error"]


def test_chat_fallback_and_plain_text(monkeypatch, capsys):
    monkeypatch.setattr(cli_coding, "cmd_chat", lambda args: 42)
    assert cli_coding.main(["code"]) == 42
    monkeypatch.setattr(coding_session, "make_provider", lambda _: Script("Result\x1b"))
    assert cli_coding.main(["code", "hello"]) == 0
    assert capsys.readouterr().out == "Result\n"


def test_strict_mode_never_launches_unwrapped(monkeypatch, project):
    monkeypatch.setenv("PROVER_SANDBOX", "strict")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    cmd = ["touch", "unsafe"]
    for mode in (None, "off", "auto"):
        status, _, err = lean.run_group(cmd, project, 2, sandbox=mode)
        assert status == -1 and "bubblewrap" in err
    assert not (project / "unsafe").exists()
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/bwrap")
    wrapped = lean.sandbox_cmd(cmd, project)
    assert "--unshare-all" in wrapped and wrapped[-2:] == cmd
    assert "/" not in wrapped
    (project / ".lake").rmdir()
    (project / ".lake").symlink_to(project.parent)
    with pytest.raises(OSError, match="symlink"):
        lean.sandbox_cmd(cmd, project)


def test_command_and_lean_environments_exclude_credentials(monkeypatch, project):
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("CUSTOM_GATEWAY", "private")
    cmd = ["env"]
    status, out, _ = lean.run_group(cmd, project, 5, dict(os.environ))
    assert status == 0 and "OPENAI_API_KEY" not in out and "CUSTOM_GATEWAY" not in out
    bash = next(t["execute"] for t in create_coding_tools(project) if t["name"] == "bash")
    answer = asyncio.run(bash({"command": "env"}))
    assert "PATH=" in answer["content"] and "OPENAI_API_KEY" not in answer["content"] and "CUSTOM_GATEWAY" not in answer["content"]


def test_acp_modes_and_resume(monkeypatch, project):
    from agent import acp

    fake = Script("I can help.", "Next.")
    monkeypatch.setattr(coding_session, "make_provider", lambda _: fake)
    monkeypatch.setattr(acp.uuid, "uuid4", lambda: "testsid")
    create = {"id": 1, "method": "session/new", "params": {"cwd": str(project)}}
    switch = {"id": 2, "method": "session/set_mode", "params": {"sessionId": "testsid", "modeId": "code"}}
    prompt = {"id": 3, "method": "session/prompt", "params": {
        "sessionId": "testsid", "prompt": [{"type": "text", "text": "Help"}]}}

    def drive(*commands):
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        monkeypatch.setattr(sys, "stdin", io.StringIO("".join(json.dumps(c) + "\n" for c in commands)))
        acp.serve()
        return list(map(json.loads, out.getvalue().splitlines()))

    replies = drive(create, switch, prompt)
    assert replies[0]["result"]["modes"]["currentModeId"] == "prove"
    assert replies[-2]["params"]["update"]["content"]["text"] == "I can help."
    resumed = drive({"id": 4, "method": "session/resume", "params": {"sessionId": "testsid"}}, prompt)
    assert resumed[0]["result"]["modes"]["currentModeId"] == "code"
    assert fake.sent[-1][-2].text == "I can help."
    monkeypatch.setenv("PROVER_NO_MODEL", "1")
    assert "unavailable" in drive(create, switch)[1]["error"]["message"]


def test_acp_permission_response(monkeypatch):
    import threading

    from agent import acp

    turn = {"closed": threading.Event()}
    call = tool("write", path="file", content="test")
    replies = iter(["deny", "allow", "unknown"])

    def decide(request):
        assert request["method"] == "session/request_permission"
        assert request["params"]["toolCall"]["rawInput"] == call.arguments
        turn["pending"][1].put({"outcome": "selected", "optionId": next(replies)})

    monkeypatch.setattr(acp, "_write", decide)
    assert [acp._permission("sid", turn, call) for _ in range(3)] == [False, True, False]


def test_coding_review_tools_share_workspace_policy(monkeypatch, project):
    from agent import operations, tools

    catalog = {t.name: t for t in tools.review_tools(project)}
    assert set(catalog) == {"diagnostics", "inspect_position", "proof_steps", "review_patch", "shorten_proofs"}
    seen = []
    monkeypatch.setattr(operations, "handle", lambda name, args, *_: seen.append((name, args)) or {"ok": False})
    run = catalog["review_patch"].execute
    assert asyncio.run(run({"path": "../a.lean", "source": ""}))["is_error"]
    output = asyncio.run(run({"path": "A.lean", "source": "theorem t : True"}))
    assert not output["is_error"] and json.loads(output["content"]) == {"ok": False}
    assert seen == [("review_patch", {"path": str(project / "A.lean"), "source": "theorem t : True"})]


@pytest.mark.parametrize(("outcome", "reported"), [
    ({"refutation": {"values": [["n", 2]]}}, "REFUTED\n\ncounterexample n = 2"),
    ({"error": "Lean missing"}, "error: Lean missing"),
    ({"open_goals": "⊢ False"}, "UNRESOLVED after 1 step\n\n⊢ False"),
])
def test_acp_progress_and_outcomes(monkeypatch, outcome, reported):
    from types import SimpleNamespace

    from agent import acp, loop

    chunks = []

    def fake_prove(text, on_event, **kwargs):
        on_event({"event": "goals", "step": 1, "goals": "⊢ False"})
        return SimpleNamespace(proved=False, steps=1, **outcome)

    monkeypatch.setattr(loop, "prove", fake_prove)
    monkeypatch.setattr(acp, "_agent_chunk", lambda sid, mid, text: chunks.append(text))
    assert acp._handle_prompt("session", "theorem t : False", {}) == "end_turn"
    assert chunks[-2:] == ["[step 1] goal: ⊢ False\n", reported]
