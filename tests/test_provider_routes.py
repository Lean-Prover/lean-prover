"""End-to-end provider routing through the real SDK, with in-memory HTTP transports."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent import llm, models
from agent.cli.local import cmd_local
from agent.cli.parser import cli
from agent.messages import AssistantMessage, ToolCall, ToolResultMessage
from agent.provider_config import (
    ProviderConfig,
    require_provider,
    save_provider_settings,
)
from agent.providers import make_provider
from agent.providers.anthropic import httpx
from agent.providers.responses import response_kwargs


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("PROVER_MODEL", "alias")
    monkeypatch.setattr(llm, "_clients", {})
    for name in ("PROVER_PROVIDER", "PROVER_PROVIDERS_PATH", "PROVER_NO_MODEL", "PROVER_OFFLINE",
                 "PROVER_THINKING", "PROVER_DISABLE_THINKING", "PROVER_MAX_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    for vendor in ("ANTHROPIC", "OPENAI", "OLLAMA", "VLLM", "LMSTUDIO", "LLAMA"):
        for suffix in ("BASE_URL", "API_KEY"):
            monkeypatch.delenv(f"{vendor}_{suffix}", raising=False)


@pytest.fixture
def requests(monkeypatch):
    seen = []

    def answer(request):
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "alias"}]})
        body = json.loads(request.content)
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={
                "content": [{"type": "text", "text": "by decide"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 9, "output_tokens": 2},
            })
        if request.url.path.endswith("/responses"):
            response = {"id": "resp_1", "status": "completed", "object": "response", "model": "alias",
                        "output": [{"type": "message", "role": "assistant",
                                    "content": [{"type": "output_text", "text": "by trivial"}]}],
                        "usage": {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5}}
            if body.get("stream"):
                response["output"] = [{"type": "function_call", "name": "probe", "call_id": "call_1",
                                       "id": "fc_1", "arguments": "{}"}]
                return _sse([{"type": "response.completed", "response": response}])
            return httpx.Response(200, json=response)
        if body.get("stream"):
            return _sse([{"id": "resp_1", "choices": [
                {"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}])
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "by rfl"}}]})

    def _sse(events):
        text = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(answer)
    original = httpx.Client.__init__

    def mock_transport(self, *args, **kwargs):
        kwargs["transport"] = transport
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", mock_transport)
    return seen


def ask():
    return llm.chat("prove", [{"role": "user", "content": "True"}], retries=0)


def run_cli(*args):
    with pytest.raises(SystemExit) as exit_info:
        cli(list(args))
    return exit_info.value.code


def test_parallel_same_alias_different_protocols(requests, monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://chat.example/prefix/v1/chat/completions")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://messages.example/prefix/v1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "messages-key")
    models.save_store("alias", [models.ModelProfile("alias", base_url="https://legacy.example", api_key="old")])

    def run(provider):
        with models.provider_scope(provider):
            return ask().content

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(run, ("openai", "anthropic"))) == ["by rfl", "by decide"]
    chat, message = sorted(requests, key=lambda r: r.url.host)
    assert chat.url.path == "/prefix/v1/chat/completions"
    assert chat.headers["authorization"] == "Bearer openai-key"
    assert set(json.loads(chat.content)) == {"model", "temperature", "max_tokens", "messages"}
    assert message.url.path == "/prefix/v1/messages"
    assert message.headers["x-api-key"] == "messages-key"
    assert "authorization" not in message.headers
    assert json.loads(message.content)["system"] == "prove"
    assert llm.client().api_key == "old"


@pytest.mark.parametrize(("name", "port"), [
    ("ollama", 11434), ("lmstudio", 1234), ("llama.cpp", 8080), ("vllm", 8000),
])
def test_local_discovery_proof_and_chat_never_send_vendor_keys(requests, monkeypatch, name, port):
    monkeypatch.setenv("PROVER_OFFLINE", "1")
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "private-key")
    monkeypatch.setenv("OPENAI_ORG_ID", "private-org")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "private-project")
    monkeypatch.setenv("PROVER_PROVIDER", name)
    assert llm.available_models() == ["alias"]
    assert ask().content == "by rfl"
    assert _last_event(name).message.text == "ok"
    for request in requests:
        assert request.url.host == "127.0.0.1" and request.url.port == port
        assert request.url.path in ("/v1/models", "/v1/chat/completions")
        assert "private" not in repr(dict(request.headers))
        assert "authorization" not in request.headers
        if request.content:
            assert "chat_template_kwargs" not in json.loads(request.content)


def _last_event(name, messages=None):
    async def run():
        provider = make_provider(require_provider(name))
        return [e async for e in provider.stream_response(
            model="alias", system="test", messages=messages or [], tools=[])]
    return asyncio.run(run())[-1]


def test_custom_headers_isolated_between_clients(requests, monkeypatch):
    monkeypatch.setenv("PROVER_MAX_TOKENS", "256")
    save_provider_settings([
        ProviderConfig(name=n, base_url="https://example.test/p/v1?team=lean",
                       api_key="shared", headers={"X-Team": n})
        for n in ["a", "b"]
    ])
    for name in ["a", "b"]:
        with models.provider_scope(name):
            assert ask().content == "by rfl"
            assert _last_event(name).message.text == "ok"
    assert [r.headers["x-team"] for r in requests] == ["a", "a", "b", "b"]
    for request in requests:
        assert request.url.path == "/p/v1/chat/completions" and request.url.params["team"] == "lean"
        assert json.loads(request.content)["max_tokens"] == 256


@pytest.mark.parametrize("name", ["openai", "anthropic", "responses"])
@pytest.mark.parametrize("mode", ["PROVER_NO_MODEL", "PROVER_OFFLINE"])
def test_disabled_model_paths_do_not_contact_servers(requests, monkeypatch, name, mode):
    monkeypatch.setenv("PROVER_PROVIDER", name)
    monkeypatch.setenv(mode, "1")
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    assert ask().content.startswith("[LLM error")
    assert _last_event(name).type == "error"
    assert llm.embed(["test"]) is None
    assert llm.available_models() == []
    assert requests == []


def test_user_and_cli_provider_override_project(requests, tmp_path, monkeypatch, capsys):
    user = tmp_path / "config"
    user.mkdir()
    (user / "settings.json").write_text('{"provider": "lmstudio"}')
    project = tmp_path / ".prover"
    project.mkdir()
    (project / "settings.json").write_text('{"provider": "anthropic"}')
    assert models.provider_for_model("claude-test").name == "lmstudio"
    monkeypatch.setenv("PROVER_PROVIDER", "ollama")
    assert models.provider_for_model("claude-test").name == "ollama"
    assert run_cli("providers", "--models", "vllm", "--json") == 0
    assert json.loads(capsys.readouterr().out)["models"] == ["alias"]
    assert requests[0].url.port == 8000
    assert models.provider_for_model("claude-test").name == "ollama"


def test_local_profile_stores_reference_not_key(tmp_path, monkeypatch):
    from argparse import Namespace

    monkeypatch.delenv("PROVER_MODEL")
    assert cmd_local(Namespace(action="configure", url="http://localhost:9090/v1",
                               key="local-secret", model=None)) == 0
    assert cmd_local(Namespace(action="use", model="alias")) == 0
    assert "local-secret" not in models.models_store_path().read_text()
    assert llm.client().api_key == "local-secret"
    assert cmd_local(Namespace(action="use", model="second-alias")) == 0
    assert llm.model() == "second-alias" and llm.client().api_key == "local-secret"
    assert llm.client().base_url.port == 9090
    assert "local-secret" not in models.models_store_path().read_text()
    assert cmd_local(Namespace(action="reset")) == 0
    assert llm.client().api_key == "unused"


def test_no_network_diagnostics_and_separate_live_checks(requests, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("OLLAMA_API_KEY", "secret")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:1133/prefix/v1?key=secret")
    assert run_cli("providers", "--json") == 0
    assert "secret" not in capsys.readouterr().out
    run_cli("doctor", "--provider", "ollama", "--json")
    assert json.loads(capsys.readouterr().out)["live"] is None
    assert not requests
    run_cli("doctor", "--provider", "ollama", "--live", "--json")
    report = json.loads(capsys.readouterr().out)
    assert report["live"] == {"completion": "ok", "streaming": "ok", "discovery": "ok",
                              "listed": True, "tools": "no tool call"}
    assert all(r.headers["authorization"] == "Bearer secret" for r in requests)


def test_responses_proof_and_tool_history(requests, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("PROVER_PROVIDER", "responses")
    reply = ask()
    assert (reply.content, reply.total_tokens) == ("by trivial", 5)
    history = [AssistantMessage(content=[ToolCall(name="read", id="call_0", arguments={"path": "f"})]),
               ToolResultMessage(tool_call_id="call_0", tool_name="read", content="text")]
    answer = _last_event("responses", history).message
    assert answer.response_id == "resp_1"
    assert answer.tool_calls[0].id == "call_1"
    assert answer.usage.total_tokens == 5
    assert all(r.url.path == "/v1/responses" for r in requests)
    body = json.loads(requests[-1].content)
    assert body["input"][0]["type"] == "function_call"
    assert body["input"][1] == {"type": "function_call_output", "call_id": "call_0", "output": "text"}
    assert "messages" not in body and body["store"] is False
    kwargs = response_kwargs("alias", "proof", [], [{"type": "function", "function": {"name": "read"}}])
    assert kwargs["tools"][0]["name"] == "read"


def test_llama_credentials_stay_at_the_configured_endpoint():
    from agent.local_backend import LlamaCppBackend

    backend = LlamaCppBackend()
    backend.configure(endpoint="http://localhost:9000", api_key="scoped-key")
    backend.configure(endpoint="http://localhost:9001")
    assert backend.effective_api_key() is None


def test_embedded_userinfo_and_nonloopback_overrides_fail_closed(requests, monkeypatch):
    monkeypatch.setenv("PROVER_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://bad:test@127.0.0.1/v1")
    assert "embedded credentials" in ask().content
    monkeypatch.setenv("PROVER_OFFLINE", "1")
    monkeypatch.setenv("OLLAMA_BASE_URL", "https://localhost.example/v1")
    assert "offline" in ask().content
    assert requests == []


def _scripted_repair(path, against, *, timeout, replay=True):
    from agent import check
    from agent.proofkit import digest
    from agent.proofkit.toolchain import PIN

    assert timeout == 45 and replay
    assert against.parent == path.parent and not against.samefile(path)
    candidate = path.read_bytes()
    statement = against.read_bytes()
    signature = b"import Init\ntheorem probe_repair : (2 : Nat) + 1 = 3 := by\n  "
    assert statement == signature + b"sorry\n"
    assert candidate.startswith(signature) and b"sorry" not in candidate
    return check.Report(
        file=str(path), spec=str(against), audit_ok=True, target_matched=True, replayed=True,
        targets=["probe_repair"], theorems=[{"name": "probe_repair", "line": 2, "axioms": []}],
        allowed_axioms=sorted(check.STANDARD_AXIOMS), source_sha256=digest(candidate),
        spec_sha256=digest(statement), olean_sha256="c" * 64,
        toolchain={"pin": PIN, "lean_sha256": "d" * 64, "leanchecker_sha256": "e" * 64,
                   "inspector_source_sha256": "a" * 64},
    )


@pytest.mark.parametrize("failure", [
    "source", "spec", "target", "audit", "rejected", "missing", "name", "assumption", "toolchain",
    "partial", "unavailable", "stale",
])
def test_compilation_alone_cannot_certify_provider_repair(failure, tmp_path, monkeypatch):
    from agent import check, lean, leantool
    from agent.cli.providers import _repair_probe

    probes = []

    def compile_file(path, *args, **kwargs):
        if "True.intro" in path.read_text():
            return False, f"{path}:3:2: error: Type mismatch"
        return True, ""

    def verify(*args, **kwargs):
        report = _scripted_repair(*args, **kwargs)
        probes.append(report)
        if failure == "source":
            report.source_sha256 = "1" * 64
        elif failure == "spec":
            report.spec_sha256 = "2" * 64
        elif failure == "name":
            report.targets = ["other"]
            report.theorems[0]["name"] = "other"
        elif failure == "assumption":
            report.allowed_axioms.append("extra")
        elif failure == "toolchain":
            report.toolchain["pin"] = "leanprover/lean4:nightly"
        elif failure == "target":
            report.target_matched = False
        elif failure == "audit":
            report.audit_ok = False
        elif failure == "rejected":
            report.replayed = False
        elif failure == "missing":
            report.replayed = None
        elif failure == "partial":
            report.partial = True
        elif failure == "stale":
            raise leantool.LeanToolError("private details changed")
        else:
            raise OSError("private details unavailable")
        return report

    monkeypatch.setattr(lean, "check_file", compile_file)
    monkeypatch.setattr(check, "check_path", verify)
    monkeypatch.setattr(llm, "chat", lambda *a, **k: llm.LLMResponse("rfl"))
    result = _repair_probe("alias", tmp_path)
    assert result["verified"] is False and result["status"] != "ok"
    assert len(probes) == 1 and result["seed_rejected"] and result["model_calls"] == 1
    if failure in ("name", "source", "spec", "target"):
        assert not result["target_matched"]
    if failure in ("missing", "stale", "unavailable"):
        assert result["status"] == "checker unavailable"
    assert "private details" not in json.dumps(result)
    assert not list(tmp_path.glob("prover_probe_*"))


def test_repair_requires_local_prerequisites_before_provider_requests(requests, monkeypatch, capsys):
    from agent.cli import providers

    monkeypatch.setattr(providers, "_lean_checks", lambda: {
        "lean": None, "lake": None, "lakefile": False, "mathlib": False, "writable": True,
    })
    assert run_cli("doctor", "--provider", "ollama", "--offline", "--live", "--repair", "--json") == 1
    live = json.loads(capsys.readouterr().out)["live"]
    assert not requests
    assert live["completion"] == "blocked" and not live["repair"]["verified"]
    monkeypatch.setattr(providers, "_lean_checks", lambda: {
        "lean": "lean", "lake": "lake", "lakefile": True, "mathlib": True, "writable": True,
        "toolchain": "leanprover/lean4:v4.32.0",
    })
    assert run_cli("doctor", "--provider", "ollama", "--offline", "--live", "--repair", "--json") == 1
    answer = json.loads(capsys.readouterr().out)
    assert "4.33.0" in answer["fixes"][0] and not requests


def test_repair_diagnostic_requires_live_and_honors_blocks(requests, monkeypatch, capsys):
    assert run_cli("doctor", "--repair") == 2
    assert "--live" in capsys.readouterr().err
    monkeypatch.setenv("PROVER_NO_MODEL", "1")
    assert run_cli("doctor", "--provider", "ollama", "--live", "--repair", "--json") == 1
    live = json.loads(capsys.readouterr().out)["live"]
    assert live["completion"] == "blocked" and not live["repair"]["verified"]
    assert not requests


@pytest.mark.parametrize(("provider", "suffix", "tactic", "pricing"), [
    ("openai", "/v1/chat/completions", "rfl", "unknown_usage"),
    ("anthropic", "/v1/messages", "decide", "unknown_price"),
    ("responses", "/v1/responses", "trivial", "unknown_price"),
    ("ollama", "/v1/chat/completions", "rfl", "unknown_usage"),
    ("vllm", "/v1/chat/completions", "rfl", "unknown_usage"),
    ("lmstudio", "/v1/chat/completions", "rfl", "unknown_usage"),
    ("llama.cpp", "/v1/chat/completions", "rfl", "unknown_usage"),
])
def test_repair_through_sdk(requests, monkeypatch, capsys, tmp_path, provider, suffix, tactic, pricing):
    """Opt into real Lean by pointing PROVER_TEST_REPAIR_LEAN_DIR at a built Lean project."""
    import os
    from pathlib import Path

    from agent import lean
    from agent.cli import providers

    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8040/private/v1?key=secret")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8041/private/v1?key=secret")
    if project := os.getenv("PROVER_TEST_REPAIR_LEAN_DIR"):
        root = Path(project).resolve()
        monkeypatch.setenv("PROVER_LEAN_DIR", str(root))
    else:
        root = tmp_path
        monkeypatch.setattr(providers, "_lean_checks", lambda: {
            "project": str(root), "lakefile": True, "lean": "lean", "lake": "lake",
            "writable": True, "mathlib": True, "toolchain": "leanprover/lean4:v4.33.0",
        })

        def check(path, project, timeout):
            assert path.is_relative_to(root)
            source = path.read_text()
            if "exact True.intro" in source:
                return False, f"{path}:3:2: error: Type mismatch\nprivate-diagnostic"
            return source.endswith(f"  {tactic}\n"), ""

        from agent import check as authority

        monkeypatch.setattr(lean, "check_file", check)
        monkeypatch.setattr(authority, "check_path", _scripted_repair)
    assert run_cli("doctor", "--offline", "--provider", provider, "--live", "--repair", "--json") == 0
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert "secret" not in raw and "private/v1" not in raw
    result = report["live"]["repair"]
    assert result["verified"] and result["seed_rejected"] and result["tactic"] == tactic
    assert result["replayed"] and result["target_matched"] and result["audited"]
    assert result["source_sha256"] != result["spec_sha256"]
    assert result["target"] == "probe_repair"
    assert result["model_calls"] == 1 and result["pricing_status"] == pricing and result["cost_usd"] is None
    assert requests[-1].url.path.endswith(suffix)
    assert b"exact True.intro" in requests[-1].content and b"private-diagnostic" not in requests[-1].content
    assert str(root).encode() not in requests[-1].content
    assert not list(root.glob("prover_probe_*"))


def test_repair_rejects_untrusted_output_and_setup_failure(tmp_path, monkeypatch):
    from agent import lean
    from agent.cli.providers import _repair_probe

    calls = []

    def check(path, *args, **kwargs):
        calls.append(path.read_text())
        return False, f"{path}:3:2: error: Type mismatch"

    monkeypatch.setattr(lean, "check_file", check)
    monkeypatch.setattr(llm, "chat", lambda *a, **k: llm.LLMResponse('rfl\n#eval IO.println "leak"'))
    assert _repair_probe("alias", tmp_path)["status"] == "unexpected tactic"
    assert len(calls) == 1 and "True.intro" in calls[0]
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("seed was not checked"))
    for detail in ("toolchain failed", "Probe.lean:2:2: error: Type mismatch",
                   "Probe.lean:3:2: error: Type mismatch\nOther.lean:2:1: error: imports failed"):
        monkeypatch.setattr(lean, "check_file", lambda *a, detail=detail, **k: (False, detail))
        assert _repair_probe("alias", tmp_path)["status"] == "seed check failed"


@pytest.mark.anyio
@pytest.mark.parametrize(("provider", "port", "suffix"), [
    ("anthropic", 8111, "/messages"), ("openai", 8112, "/chat/completions"),
    ("responses", 8112, "/responses"), ("ollama", 11434, "/chat/completions"),
])
async def test_terminal_tests_selected_route_before_activation(requests, monkeypatch, provider, port, suffix):
    """Use real transports with simulated HTTP, including the TUI's background worker."""
    from textual.widgets import Input, Select, Static

    from agent.tui import ProverApp
    from agent.tui.setup import ProviderScreen

    monkeypatch.setenv("PROVER_OFFLINE", "1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8111/proxy/v1")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8112/proxy/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "alice-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "bob-key")
    monkeypatch.setattr("agent.tui.PROBLEMS_FILE", models.models_store_path().with_name("none"))
    app = ProverApp()
    async with app.run_test(size=(90, 28)) as pilot:
        await pilot.pause()
        screen = ProviderScreen()
        await app.push_screen(screen)
        screen.query_one(Select).value = provider
        await pilot.pause()
        screen.query_one("#setup-id", Input).value = "alias"
        assert not requests
        await pilot.click("#setup-test")
        assert not requests
        await pilot.press("y")
        for _ in range(150):
            await pilot.pause(0.03)
            if not screen.pending:
                break
        summary = str(screen.query_one("#setup-result", Static).content)
        assert "completion ok" in summary and "key" not in summary
        assert len(requests) == 4
        assert all(r.url.host == "127.0.0.1" and r.url.port == port for r in requests)
        assert all(r.url.path.endswith(suffix) for r in requests if r.method == "POST")
        assert not models.models_store_path().exists()
        await pilot.click("#setup-use")
        await pilot.pause()
        assert llm.provider_for_run("alias").name == provider
        saved = models.load_profiles()[0]
        assert saved.provider == provider and not saved.api_key and not saved.base_url
        assert not any(k in models.models_store_path().read_text() for k in ("alice-key", "bob-key"))


def test_probe_stops_after_discovery(requests):
    from agent.cli.providers import live_probe

    with models.provider_scope("ollama") as config:
        report = live_probe(config, "alias", stop=lambda: bool(requests))
    assert len(requests) == 1 and requests[0].method == "GET"
    assert report["discovery"] == "ok" and report["completion"] == "not tested"


def test_offline_provider_listing(requests, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://chat.example/v1")
    assert run_cli("providers", "--offline", "--models", "openai", "--json") == 1
    assert json.loads(capsys.readouterr().out)["models"] == [] and not requests
    assert run_cli("providers", "--offline", "--models", "ollama", "--json") == 0
    assert json.loads(capsys.readouterr().out)["models"] == ["alias"]
    assert len(requests) == 1 and requests[0].url.host == "127.0.0.1"


@pytest.mark.parametrize("name", ["openai", "responses", "anthropic", "ollama", "lmstudio", "llama.cpp", "vllm"])
def test_remaining_allowance_sets_wire_cap_across_provider_routes(requests, monkeypatch, name):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("PROVER_PROVIDER", name)
    monkeypatch.setenv("PROVER_MAX_TOKENS", "512")
    budget = llm.ModelBudget(None, 17, None)
    field = "max_output_tokens" if name == "responses" else "max_tokens"
    with budget.task("one", lambda: False):
        first = ask()
        assert not first.content.startswith("[LLM error")
        assert json.loads(requests[-1].content)[field] == 17
        second = ask()
        if first.usage_known:
            assert json.loads(requests[-1].content)[field] == 17 - first.total_tokens
        else:
            assert second.termination == "unknown_usage" and len(requests) == 1
    ask()
    assert json.loads(requests[-1].content)[field] == 512


def test_doctor_matrix_scopes_aliases_and_requires_capabilities(requests, capsys, monkeypatch):
    from agent.cli import providers

    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:8041/private")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "private-key")
    monkeypatch.setattr(providers, "_lean_checks", lambda: {
        "lakefile": True, "lean": "lean", "lake": "lake", "writable": True, "mathlib": True})
    opts = ["doctor", "--json", "--offline", "--route", "anthropic", "alias", "--route", "ollama", "alias"]
    assert run_cli(*opts) == 0 and not requests
    saved = capsys.readouterr().out
    assert "private-key" not in saved and "/private" not in saved
    assert run_cli(*opts, "--live", "--require", "tools") == 1
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"] and len(data["routes"]) == 2
    assert all("tools" in row["failed"] and row["live"]["completion"] == "ok" for row in data["routes"])
    assert {r.url.port for r in requests} == {8041, 11434}
    assert not any("private-key" in str(r.headers) for r in requests if r.url.port == 11434)
    requests.clear()
    assert run_cli(*opts, "--live", "--route", "missing-profile", "test") == 2 and not requests


@pytest.mark.parametrize("name", ["openai", "responses", "anthropic", "ollama", "lmstudio", "llama.cpp", "vllm"])
def test_prompt_reservation_precedes_provider_request(requests, monkeypatch, name):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("PROVER_PROVIDER", name)
    monkeypatch.setenv("PROVER_MAX_TOKENS", "512")
    messages = [{"role": "user", "content": "∀ 𝕟 : Nat, 𝕟 = 𝕟"}]
    prompt = llm.prompt_reserve("prove", messages)
    with llm.ModelBudget(None, prompt, None, reserve_input=True).task("a", lambda: False):
        assert llm.chat("prove", messages).termination == "token_budget"
        assert not requests
    budget = llm.ModelBudget(None, prompt + 13, None, reserve_input=True)
    with budget.task("a", lambda: False):
        assert not llm.chat("prove", messages).content.startswith("[LLM error")
    field = "max_output_tokens" if name == "responses" else "max_tokens"
    assert json.loads(requests[0].content)[field] == 13
    assert budget.snapshot()[1]["a"]["last_reservation"]["prompt_bytes"] == prompt
