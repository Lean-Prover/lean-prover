"""Regression tests for bugs fixed during the full-repository audit."""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.widgets import ListView

from agent import (
    acp,
    coding_tools,
    finetune,
    mcp,
    provider_retry,
    rldata,
    terminal_title,
)
from agent.commands import create_default_command_registry
from agent.extensions import ExtensionRuntime, load_extensions
from agent.local_backend import LlamaCppBackend
from agent.messages import (
    AssistantMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
)
from agent.models import ModelProfile, load_profiles, save_store
from agent.permissions import PermissionStore
from agent.provider_events import AssistantDoneEvent, TextDeltaEvent, ToolCallEndEvent
from agent.providers.anthropic import AnthropicProvider, _convert_messages
from agent.providers.openai_compatible import OpenAICompatibleProvider
from agent.tui import ProverApp

# ------------------------------------------------------------------ providers


def test_anthropic_stream_flag_and_max_tokens_above_budget(monkeypatch) -> None:
    monkeypatch.setenv("PROVER_THINKING", "xhigh")
    p = AnthropicProvider(base_url="https://api.anthropic.com", api_key="k")
    body = p._request_body("claude", "sys", [{"role": "user", "content": "hi"}], [])
    assert body["stream"] is True
    assert body["max_tokens"] > body["thinking"]["budget_tokens"]


def test_anthropic_merges_consecutive_tool_results_and_drops_unsigned_thinking() -> None:
    msgs = [
        AssistantMessage(
            model="claude",
            content=[
                ThinkingContent(thinking="unsigned thought", thinking_signature=None),
                TextContent(text="checking"),
            ],
        ),
        ToolResultMessage(tool_call_id="c1", tool_name="t1", content=[TextContent(text="ok")]),
        ToolResultMessage(
            tool_call_id="c2",
            tool_name="t2",
            content=[TextContent(text="boom")],
            is_error=True,
        ),
    ]
    wire = _convert_messages(msgs)
    assert len(wire) == 2
    assert wire[0]["role"] == "assistant"
    # Unsigned thinking must not be sent back to Anthropic.
    assert [b["type"] for b in wire[0]["content"]] == ["text"]
    assert wire[1]["role"] == "user"
    assert len(wire[1]["content"]) == 2
    assert wire[1]["content"][0]["tool_use_id"] == "c1"
    assert wire[1]["content"][1]["tool_use_id"] == "c2"
    assert wire[1]["content"][1]["is_error"] is True


@pytest.mark.anyio
async def test_openai_stream_handles_text_after_tool_and_zero_arg_tool() -> None:
    def _chunk(delta=None, finish_reason=None):
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])

    chunks = [
        _chunk(SimpleNamespace(
            content=None,
            tool_calls=[SimpleNamespace(index=0, id="call_zero", function=SimpleNamespace(name="ping", arguments=None))],
        )),
        _chunk(SimpleNamespace(content="trailing text", tool_calls=None)),
        _chunk(finish_reason="tool_calls"),
    ]

    class _FakeClient:
        @property
        def chat(self):
            return SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: iter(chunks)))

    p = OpenAICompatibleProvider(base_url="http://localhost/v1", api_key="k")
    p._client = _FakeClient()
    events = [ev async for ev in p.stream_response(model="m", system="s", messages=[], tools=[])]
    tool_ends = [ev for ev in events if isinstance(ev, ToolCallEndEvent)]
    text_deltas = [ev for ev in events if isinstance(ev, TextDeltaEvent)]
    done = events[-1]
    assert isinstance(done, AssistantDoneEvent)
    assert len(tool_ends) == 1
    assert tool_ends[0].tool_call.name == "ping"
    assert tool_ends[0].tool_call.arguments == {}
    assert "".join(e.delta for e in text_deltas) == "trailing text"


def test_provider_retry_word_bounded_status_codes() -> None:
    assert not provider_retry.is_transient_error("context length 15000 tokens exceeded")
    assert not provider_retry.is_transient_error("budget 4290 too large")
    assert provider_retry.is_transient_error("HTTP 429 rate limited")
    assert provider_retry.is_transient_error("503 Service Unavailable")


# --------------------------------------------------------------- coding tools


def test_coding_tools_format_size_and_line_endings() -> None:
    assert coding_tools.format_size(512) == "512 B"
    assert coding_tools.format_size(2048) == "2.0 KB"
    assert coding_tools.format_size(3 * 1024 * 1024) == "3.0 MB"
    assert coding_tools.detect_line_ending("a\r\nb\r\n") == "\r\n"
    assert coding_tools.detect_line_ending("a\nb\n") == "\n"
    assert coding_tools.detect_line_ending("a\rb\r") == "\r"


@pytest.mark.anyio
async def test_coding_tools_truncate_and_workspace_containment(tmp_path: Path) -> None:
    text = "\n".join(f"line {i}" for i in range(50))
    truncated_text, truncated = coding_tools.truncate_for_read(
        text, max_lines=10, max_bytes=10_000
    )
    assert truncated is True
    assert "more lines truncated" in truncated_text

    outside = tmp_path.parent / "outside_secret.txt"
    tools = {t["name"]: t["execute"] for t in coding_tools.create_coding_tools(tmp_path)}
    out = await tools["read"]({"path": f"../{outside.name}"})
    assert out["is_error"] is True
    assert "outside" in out["content"]


@pytest.mark.anyio
async def test_coding_tools_bash_timeout_terminates_cleanly(tmp_path: Path) -> None:
    tools = {t["name"]: t["execute"] for t in coding_tools.create_coding_tools(tmp_path)}
    res = await tools["bash"]({"command": "sleep 30", "timeout": 1})
    assert res["is_error"] is True
    assert "timed out" in res["content"]


@pytest.mark.anyio
async def test_coding_session_acl_hook_enforces_permission_store(monkeypatch, tmp_path: Path) -> None:
    from agent.coding_session import CodingSession, CodingSessionConfig

    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    store = PermissionStore()
    store.mode = "auto"
    store.add_rule("bash", "rm", False)
    store.save()

    sess = await CodingSession.load(CodingSessionConfig(cwd=tmp_path))
    hook = sess.harness.config.before_tool_call
    assert hook is not None
    blocked, reason = await hook(ToolCall(id="1", name="bash", arguments={"command": "rm -rf /"}))
    assert blocked is True
    assert reason is not None

    blocked_read, _ = await hook(ToolCall(id="2", name="read", arguments={"path": "README.md"}))
    assert blocked_read is False

    # Switching persisted mode to ask fails closed live without rebuilding session.
    store.mode = "ask"
    store.save()
    blocked_ask, _ = await hook(ToolCall(id="3", name="read", arguments={"path": "README.md"}))
    assert blocked_ask is True


# ----------------------------------------------------------- extensions / CLI


def test_extension_cannot_hijack_builtin_and_failures_reported(tmp_path: Path) -> None:
    bad = tmp_path / "broken.py"
    bad.write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    loaded, failures = load_extensions([tmp_path])
    assert loaded == []
    assert len(failures) == 1
    assert failures[0][0] == bad

    good = tmp_path / "good.py"
    good.write_text(
        "def setup(tau):\n"
        "    tau.register_tool('custom_t', {'name': 'bash', 'execute': lambda a: a})\n",
        encoding="utf-8",
    )
    rt = ExtensionRuntime.load([tmp_path])
    composed = rt.compose_tools([{"name": "bash", "execute": lambda a: a}])
    names = [t["name"] for t in composed]
    assert names == ["bash", "custom_t"]
    # ExtensionApi blocks private attributes and retire().
    ctx = rt.contexts["good"]
    with pytest.raises(AttributeError):
        _ = ctx.api._active
    with pytest.raises(AttributeError):
        _ = ctx.api._tools
    with pytest.raises(AttributeError):
        _ = ctx.api.retire


def test_rldata_extracts_event_key_and_passes_grpo_flags(monkeypatch) -> None:
    from agent import prover_loop as pl

    captured: list[dict] = []

    def fake_best_of(statement, **kwargs):
        captured.append(kwargs)
        a1 = pl.Result(
            statement=statement,
            proved=False,
            steps=1,
            seconds=0.1,
            trace=[{"event": "llm_response", "body": "omega"}],
        )
        a2 = pl.Result(
            statement=statement,
            proved=True,
            steps=1,
            seconds=0.1,
            trace=[{"event": "llm_response", "body": "simp"}],
        )
        return pl.Result(statement=statement, proved=True, steps=1, seconds=0.2, attempts=[a1, a2])

    monkeypatch.setattr(pl, "prove_best_of", fake_best_of)
    groups = rldata.generate([{"id": "p1", "statement": "theorem p1 : True := by sorry"}], n_attempts=2)
    assert len(groups) == 1
    assert groups[0]["completions"] == ["omega", "simp"]
    assert groups[0]["rewards"] == [0.0, 1.0]
    assert captured[0]["skip_hammers"] is True
    assert captured[0]["early_stop"] is False


def test_finetune_launcher_contains_valid_python(tmp_path: Path) -> None:
    sft = tmp_path / "sft.jsonl"
    sft.write_text(
        json.dumps({
            "id": "a",
            "system": "sys",
            "instruction": "theorem a : True",
            "output": "```lean\n  trivial\n```",
            "fidelity": "auto",
        }) + "\n",
        encoding="utf-8",
    )
    chat = tmp_path / "chat.jsonl"
    launcher = tmp_path / "finetune_lora.sh"
    assert finetune.prepare(sft, chat, launcher) == 0
    script = launcher.read_text(encoding="utf-8")
    blocks = re.findall(r"<<'EOF'[^\n]*\n(.*?)\nEOF", script, re.DOTALL)
    assert len(blocks) == 2
    for block in blocks:
        ast.parse(block)


def test_ask_passes_verbose_false(monkeypatch, capsys, scripted_audit) -> None:
    from agent import main as main_mod
    from agent.prover_loop import Result

    seen: dict = {}

    def fake_prove(statement, **kwargs):
        seen.update(kwargs)
        proof = "theorem t : True := by trivial"
        return Result(
            statement=statement,
            proved=True,
            steps=1,
            seconds=0.1,
            total_tokens=10,
            total_prompt_tokens=6,
            total_completion_tokens=4,
            estimated_cost_usd=0.0,
            session_path=None,
            proof=proof,
            check=scripted_audit(statement, proof),
        )

    monkeypatch.setattr(main_mod, "prove", fake_prove)
    monkeypatch.setattr("agent.cli.prove._warn_model_mismatch", lambda: None)
    rc = main_mod.cmd_ask(argparse.Namespace(
        statement="theorem t : True := by sorry",
        max_steps=5,
        no_goal_feedback=False,
        no_record=True,
        full_file=False,
        adaptive=False,
    ))
    assert rc == 0
    assert seen["verbose"] is False
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["proved"] is True


def test_local_backend_preserves_endpoint_and_profiles(monkeypatch, tmp_path: Path) -> None:
    from agent import main as main_mod

    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path))
    backend = LlamaCppBackend(config_dir=tmp_path)
    backend.configure(endpoint="http://10.0.0.9:8081/v1/", model="m1")
    assert backend.effective_endpoint() == "http://10.0.0.9:8081"
    # Reconfiguring only the model must preserve the saved endpoint.
    backend.configure(model="m2")
    assert backend.effective_endpoint() == "http://10.0.0.9:8081"
    assert backend.snapshot()["model"] == "m2"

    with pytest.raises(ValueError, match="http"):
        backend.configure(endpoint="file:///etc/passwd")

    # `prover local use` must merge into existing profiles rather than wiping them.
    save_store(active="cloud-model", profiles=[ModelProfile(name="cloud-model", base_url="https://example.com/v1")])
    rc = main_mod.cmd_local(argparse.Namespace(action="use", model="m2", config_dir=tmp_path))
    assert rc == 0
    names = {p.name for p in load_profiles()}
    assert names == {"cloud-model", "m2"}


def test_mcp_and_acp_protocol_hardening(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    # Relative benchmark path resolves against repo root even when CWD is elsewhere.
    resolved = mcp._benchmark_path("benchmark/problems.json")
    assert resolved is not None and resolved.name == "problems.json"
    assert mcp._benchmark_path("../etc/passwd") is None
    # JSON null in ACP must be treated as _MALFORMED, never EOF.
    assert acp._read_message(io.StringIO("null\n")) is acp._MALFORMED


# ------------------------------------------------------------ TUI & terminal


def test_terminal_title_strips_c1_controls() -> None:
    cleaned = terminal_title.sanitize_terminal_title("ok\x9d0;evil\x9c!")
    assert "\x9d" not in cleaned
    assert "\x9c" not in cleaned
    seq = terminal_title.osc_terminal_title_sequence("a\x1b]0;bad\x07b")
    assert seq.startswith("\x1b]0;") and seq.endswith("\x07")
    assert "\x1b" not in seq[4:-1]


def test_bare_compact_sets_compact_requested() -> None:
    registry = create_default_command_registry()
    res = registry.execute(None, "/compact")
    assert res.handled is True
    assert res.compact_requested is True
    assert res.compact_summary is None


@pytest.mark.anyio
async def test_tui_vim_navigation_and_theme_variables(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    problems = [
        {"id": f"p{i}", "statement": f"theorem p{i} : True := by trivial", "difficulty": "easy"}
        for i in range(4)
    ]
    app = ProverApp()
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause()
        app.problems = list(problems)
        app._filtered_problems = list(problems)
        await app._render_problem_list(problems)
        await pilot.pause()
        lv = app.query_one("#problems-list", ListView)
        assert lv.index == 0
        app.action_vim_down()
        assert lv.index == 1
        app.action_vim_end()
        assert lv.index == 3
        app.action_vim_up()
        assert lv.index == 2
        app.action_vim_home()
        assert lv.index == 0
        assert "prover-accent" in app.get_theme_variables()
