"""Regressions for providers, sign-in and stores.

Which host gets which key, what happens to replies that end early, how
sign-ins are renewed, and what a damaged or odd config file may do. Everything
runs against loopback servers and a temporary HOME.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agent import llm, models, settings
from agent.cli_coding import cmd_chat, cmd_export, cmd_login
from agent.coding_session import CodingSession, CodingSessionConfig
from agent.credentials import FileCredentialStore, OAuthCredential
from agent.extensions import ExtensionRuntime
from agent.local_backend import LlamaCppBackend
from agent.messages import AssistantMessage, TextContent, UserMessage
from agent.oauth import access, anthropic, codex, github_copilot
from agent.project_defaults import load_project_defaults
from agent.prompt_templates import expand_prompt_template_command, load_prompt_templates
from agent.provider_config import load_provider_settings, provider_config_from_name
from agent.providers import make_provider
from agent.providers.anthropic import AnthropicProvider, _convert_messages
from agent.providers.openai_compatible import OpenAICompatibleProvider
from agent.session.flat import sessions_dir

_ENV = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
        "OPENROUTER_API_KEY", "PARTICLE_API_KEY", "PROVER_MODEL", "PROVER_THINKING",
        "PROVER_DISABLE_THINKING", "PROVER_CONTEXT_WINDOW", "PROVER_MAX_TOKENS", "PROVER_MAX_STEPS",
        "PROVER_WORKERS", "PROVER_PERMISSION_MODE", "PROVER_TRUST", "PROVER_PROVIDERS_PATH",
        "PROVER_CREDENTIALS_PATH", "PROVER_SESSIONS_DIR", "PROVER_PROMPTS_DIR", "PROVER_PROJECT_CONFIG",
        "LLAMA_BASE_URL", "LLAMA_API_KEY", "DISPLAY", "WAYLAND_DISPLAY", "BROWSER")


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch) -> Path:
    """An empty config directory, no keys in the environment, cwd in an empty project."""
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    directory = tmp_path / "config"
    directory.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(directory))
    monkeypatch.chdir(project)
    monkeypatch.setattr(llm, "_clients", {})
    settings.clear_settings_cache()
    return directory


class FakeServer:
    """Answers with the queued (status, body) replies; the last one repeats."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.replies: list[tuple[int, str]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
                fake.requests.append({
                    "auth": self.headers.get("authorization"),
                    "body": json.loads(raw) if raw.startswith("{") else raw,
                })
                status, text = fake.replies.pop(0) if len(fake.replies) > 1 else fake.replies[0]
                self.send_response(status)
                kind = "text/event-stream" if text.startswith("data:") else "application/json"
                self.send_header("Content-Type", kind)
                self.end_headers()
                self.wfile.write(text.encode())

            def log_message(self, *args) -> None:
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_address[1]}"
        threading.Thread(target=self._http.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self._http.shutdown()
        self._http.server_close()


@pytest.fixture
def server():
    fake = FakeServer()
    yield fake
    fake.close()


def sse(*events: dict) -> str:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events)


def chat_stream(*deltas: dict, finish: str | None = "stop") -> str:
    """An OpenAI-style streamed reply; ``finish=None`` cuts it off."""
    def chunk(delta: dict, reason: str | None = None) -> dict:
        return {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m",
                "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
    return sse(*map(chunk, deltas), *([chunk({}, finish)] if finish else []))


def tool_delta(name: str, arguments: str, call_id: str = "c1", index: int | None = 0) -> dict:
    return {"tool_calls": [{"index": index, "id": call_id, "type": "function",
                            "function": {"name": name, "arguments": arguments}}]}


def claude_stream(text: str = "hello", *, complete: bool = True) -> str:
    events = [
        {"type": "message_start", "message": {}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
    ]
    if complete:
        events += [{"type": "content_block_stop", "index": 0},
                   {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                   {"type": "message_stop"}]
    return sse(*events)


CHAT_REPLY = json.dumps({
    "id": "x", "object": "chat.completion", "created": 1, "model": "m",
    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


def last_event(provider, model: str = "m"):
    """Run one request and return its final event."""
    async def run():
        async for event in provider.stream_response(
                model=model, system="s", messages=[UserMessage(content="hi")], tools=[]):
            last = event
        return last
    return asyncio.run(run())


def run_session(server: FakeServer, *replies: str) -> list:
    """Drive a coding session through scripted replies; return the tool result events."""
    server.replies = [(200, r) for r in (*replies, chat_stream({"content": "done"}))]

    async def run() -> list:
        provider = OpenAICompatibleProvider(base_url=server.url, api_key="k")
        session = await CodingSession.load(
            CodingSessionConfig(model="m", provider=provider, cwd=Path.cwd(), max_turns=4))
        return [e async for e in session.prompt("go") if e.type == "tool_execution_end"]
    return asyncio.run(run())


# --------------------------------------------------------- keys go to their own host


def test_openai_key_is_not_sent_to_other_hosts(config, server, monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
    (config / "providers.json").write_text(json.dumps({"providers": [
        {"name": "other", "base_url": server.url, "env_key": "OTHER_API_KEY"}]}))
    server.replies = [(200, chat_stream({"content": "ok"}))]

    async def ask() -> None:
        session = await CodingSession.load(
            CodingSessionConfig(model="m", provider_name="other", cwd=Path.cwd()))
        assert [e async for e in session.prompt("hi")]
    asyncio.run(ask())
    assert "sk-env" not in server.requests[0]["auth"]
    assert provider_config_from_name("openrouter").effective_api_key is None

    # The endpoint the user pairs with the key in the environment does get it.
    monkeypatch.setenv("OPENAI_BASE_URL", server.url)
    last_event(OpenAICompatibleProvider())
    assert server.requests[-1]["auth"] == "Bearer sk-env"
    assert provider_config_from_name("openai").effective_api_key == "sk-env"


def test_sign_in_tokens_are_not_sent_to_other_hosts(server, monkeypatch) -> None:
    store = FileCredentialStore()
    store.set(OAuthCredential(provider="anthropic", access_token="claude-token"))
    store.set(OAuthCredential(provider="openai-codex", access_token="codex-token"))
    # Without a base URL each family is asked at its own vendor, with its own token.
    claude = make_provider(models.provider_for_model("claude-sonnet-4"))
    assert (claude.base_url, claude._api_key_for("claude-sonnet-4")) == (
        "https://api.anthropic.com", ("claude-token", True))
    assert llm.client("gpt-5").base_url.host == "api.openai.com"
    assert llm.client("gpt-5").api_key == "codex-token"

    monkeypatch.setenv("OPENAI_BASE_URL", server.url)
    server.replies = [(200, CHAT_REPLY)]
    for name in ("gpt-oss-20b", "claude-opus-5-6"):
        assert llm.chat("s", [{"role": "user", "content": "x"}], model_name=name).content == "ok"
    server.replies = [(200, chat_stream({"content": "ok"}))]
    last_event(OpenAICompatibleProvider(), model="o3-clone")
    assert [r["auth"] for r in server.requests] == ["Bearer unused"] * 3


# --------------------------------------------------------- settings reach the request


def test_user_settings_reach_the_request(config, server, monkeypatch) -> None:
    (config / "settings.json").write_text(json.dumps(
        {"thinking": "high", "context_window": 32000, "max_tokens": 9000}))
    monkeypatch.setenv("OPENAI_BASE_URL", server.url)
    server.replies = [(200, CHAT_REPLY)]
    llm.chat("s", [{"role": "user", "content": "x"}], model_name="m")
    body = server.requests[0]["body"]
    assert (body["reasoning_effort"], body["max_tokens"]) == ("high", 9000)
    assert llm.context_window_tokens("m") == 32000


def test_thinking_is_switched_off_at_a_profile_endpoint(config, server, monkeypatch) -> None:
    """The endpoint in use decides, not whether OPENAI_BASE_URL is set."""
    (config / "models.json").write_text(json.dumps(
        {"active": "qwen", "profiles": [{"name": "qwen", "base_url": server.url}]}))
    server.replies = [(200, CHAT_REPLY)]
    llm.chat("s", [{"role": "user", "content": "x"}])
    assert server.requests[0]["body"]["chat_template_kwargs"] == {"enable_thinking": False}

    sent = {}

    class Stub:
        def create(self, **kwargs):
            sent.update(kwargs)
            raise RuntimeError("stop here")

    monkeypatch.setattr(llm, "client", lambda *_: argparse.Namespace(chat=argparse.Namespace(completions=Stub())))
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    llm.chat("s", [{"role": "user", "content": "x"}], model_name="gpt-4o", retries=0)
    assert sent["model"] == "gpt-4o"
    assert "extra_body" not in sent  # OpenAI rejects the field


@pytest.mark.parametrize(("model", "level", "thinking", "effort"), [
    ("claude-opus-5-6", "high", {"type": "adaptive"}, {"effort": "high"}),
    ("anthropic/claude-sonnet-4.6", "xhigh", {"type": "adaptive"}, {"effort": "max"}),
    ("claude-sonnet-5", "minimal", {"type": "adaptive"}, {"effort": "low"}),
    ("claude-opus-4-20250514", "high", {"type": "enabled", "budget_tokens": 8192}, None),
    ("claude-3-7-sonnet-20250219", "high", {"type": "enabled", "budget_tokens": 8192}, None),
    ("claude-opus-4-8", "off", None, None),
    ("claude-opus-4-8", None, None, None),
    # Claude 5 thinks in any case: "off" means as little as possible, and without
    # a level the model's own default applies.
    ("claude-opus-5-6", "off", {"type": "adaptive"}, {"effort": "low"}),
    ("claude-opus-5-6", None, {"type": "adaptive"}, None),
])
def test_claude_thinking_request(config, monkeypatch, model, level, thinking, effort) -> None:
    """Claude 4.7 and later answer a thinking budget with an error 400."""
    if level:
        monkeypatch.setenv("PROVER_THINKING", level)
    body = AnthropicProvider(api_key="k")._request_body(model, "s", [], [])
    assert body.get("thinking") == thinking
    assert body.get("output_config") == effort
    # Thinking counts towards max_tokens, so it needs room, unless the user set a limit.
    if thinking and thinking["type"] == "adaptive":
        assert body["max_tokens"] == 64_000
        monkeypatch.setenv("PROVER_MAX_TOKENS", "9000")
        assert AnthropicProvider(api_key="k")._request_body(model, "s", [], [])["max_tokens"] == 9000


# --------------------------------------------------------- replies that end early


@pytest.mark.parametrize(("provider", "reply"), [
    (OpenAICompatibleProvider, chat_stream({"content": "The proof is by indu"}, finish=None)),
    (OpenAICompatibleProvider, chat_stream(tool_delta("bash", '{"command": "ls'), finish=None)),
    (AnthropicProvider, claude_stream("The proof is by indu", complete=False)),
])
def test_cut_stream_is_an_error(server, provider, reply) -> None:
    server.replies = [(200, reply)]
    event = last_event(provider(base_url=server.url, api_key="k"))
    assert event.type == "error"
    assert "before the reply was complete" in event.error.error_message


def test_tool_call_cut_by_the_output_limit_does_not_run(server) -> None:
    results = run_session(server, chat_stream(
        tool_delta("write", '{"path": "big.lean", "content": "theorem a : '), finish="length"))
    assert [r.is_error for r in results] == [True]
    assert "not a complete JSON object" in results[0].result.content[0].text
    assert list(Path.cwd().iterdir()) == []


@pytest.mark.parametrize("index", [None, 0])
def test_parallel_tool_calls_without_distinct_indexes(server, index) -> None:
    for name in "ab":
        Path(f"{name}.txt").write_text(name.upper())
    results = run_session(server, chat_stream(
        tool_delta("read", '{"path": "a.txt"}', "c1", index),
        tool_delta("read", '{"path": "b.txt"}', "c2", index), finish="tool_calls"))
    assert [r.result.content[0].text for r in results] == ["A", "B"]


def test_empty_assistant_turn_is_not_sent_to_claude() -> None:
    turns = _convert_messages([
        UserMessage(content="a"),
        AssistantMessage(content=[TextContent(text="")], model="m", stop_reason="stop"),
        UserMessage(content="b")])
    assert [t["role"] for t in turns] == ["user", "user"]


# --------------------------------------------------------- Anthropic transport


@pytest.mark.parametrize("failure", [
    (408, "{}"), (503, "{}"), (520, "{}"), (529, "{}"),
    (200, sse({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})),
])
def test_claude_overload_is_retried(server, monkeypatch, failure) -> None:
    monkeypatch.setattr("agent.provider_retry.retry_delay_seconds", lambda *a, **k: 0.0)
    server.replies = [failure, (200, claude_stream())]
    event = last_event(AnthropicProvider(base_url=server.url, api_key="k"))
    assert (event.type, len(server.requests)) == ("done", 2)


# --------------------------------------------------------- Claude models in `prove`


def claude_reply(*texts: str, stop: str = "end_turn", **details) -> str:
    """A streamed reply with a thinking block, then text, and its token counts."""
    return sse(
        {"type": "message_start", "message": {"usage": {
            "input_tokens": 10, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 1000}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_stop", "index": 0},
        *([{"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}] if texts else []),
        *({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": text}}
          for text in texts),
        {"type": "message_delta", "delta": {"stop_reason": stop, **details}, "usage": {"output_tokens": 50}},
        {"type": "message_stop"})


@pytest.fixture
def claude(server, monkeypatch) -> FakeServer:
    """Anthropic's API at the fake server."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-claude")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", server.url)
    return server


def ask(name: str = "claude-opus-5-6") -> llm.LLMResponse:
    return llm.chat("be brief", [{"role": "user", "content": "prove it"}], model_name=name, retries=0)


def test_nobody_is_asked_without_a_key(server, config, monkeypatch) -> None:
    """The network guard of the tests would turn a request into another error."""
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    assert ask("gpt-4o-mini").content.startswith("[LLM error: no API key for gpt-4o-mini: set OPENAI_API_KEY")
    assert ask("claude-opus-5-6").content.startswith("[LLM error: no API key for claude-opus-5-6: set ANTHROPIC_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert llm.missing_key("gpt-4o-mini") == ""
    # An endpoint of one's own may need none.
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setenv("OPENAI_BASE_URL", server.url)
    assert llm.missing_key("gpt-4o-mini") == "" and llm.missing_key("qwen-prover") == ""


def test_claude_is_asked_through_its_own_api(claude) -> None:
    claude.replies = [(200, claude_reply("by ", "ring"))]
    reply = ask()
    body = claude.requests[0]["body"]
    assert (body["model"], body["system"]) == ("claude-opus-5-6", "be brief")
    assert body["messages"] == [{"role": "user", "content": "prove it"}]
    assert "temperature" not in body          # an error 400 from Claude 4.7 on
    assert reply.content == "by ring"
    assert (reply.prompt_tokens, reply.completion_tokens, reply.total_tokens) == (1210, 50, 1260)
    # $4 in, $20 out, $0.20 for cached input, $5 for what is written to the cache
    assert reply.cost_usd == pytest.approx((10 * 4 + 200 * 5 + 1000 * 0.20 + 50 * 20) / 1e6)
    assert llm.context_window_tokens("claude-opus-5-6") == 1_000_000
    assert llm.context_window_tokens("claude-haiku-4-5") == 200_000


@pytest.mark.parametrize(("reply", "message"), [
    (claude_reply(stop="refusal", stop_details={"category": "cyber", "explanation": "not this"}),
     "Claude declined this request: not this"),
    (claude_reply(stop="max_tokens"), "raise `max_tokens`"),
    (claude_reply(stop="model_context_window_exceeded"), "raise `max_tokens`"),
    (claude_reply(), "empty reply"),
])
def test_claude_reply_without_an_answer_is_an_error(claude, reply, message) -> None:
    claude.replies = [(200, reply)]
    assert ask().content.startswith("[LLM error: ")
    assert message in ask().content


def test_an_overloaded_claude_is_asked_once_per_try(claude) -> None:
    claude.replies = [(529, "overloaded")]
    assert "HTTP 529" in ask().content
    assert len(claude.requests) == 1          # chat() does the retrying: here it may not


def test_claude_uses_the_endpoint_the_user_names(claude, config, server, monkeypatch) -> None:
    """OPENAI_BASE_URL is a choice of endpoint; a profile without one is not."""
    assert models.provider_for_model("claude-opus-5-6").kind == "anthropic"
    (config / "models.json").write_text(json.dumps({"active": "claude-opus-5-6", "profiles": [
        {"name": "claude-opus-5-6", "context_window": 50_000}]}))
    claude.replies = [(200, claude_reply("ok"))]
    assert ask().content == "ok"
    assert "system" in claude.requests[-1]["body"]
    assert llm.context_window_tokens("claude-opus-5-6") == 50_000

    (config / "models.json").unlink()
    monkeypatch.delenv("ANTHROPIC_BASE_URL")
    monkeypatch.setenv("OPENAI_BASE_URL", server.url)
    assert models.provider_for_model("claude-opus-5-6") is None
    claude.replies = [(200, CHAT_REPLY)]
    assert ask().content == "ok"
    assert claude.requests[-1]["body"]["messages"][0]["role"] == "system"


# --------------------------------------------------------- odd and damaged config files


DAMAGED = ('{"note": "caf\u00e9"}'.encode("latin-1"), b'{"n": ' + b"9" * 5000 + b"}", b"[" * 100_000)


@pytest.mark.parametrize("content", DAMAGED, ids=["latin-1", "huge-int", "deep"])
def test_damaged_config_files_are_tolerated(config, content) -> None:
    for path in (config / "settings.json", config / "models.json", config / "providers.json",
                 config / "credentials", config / "state" / "llama.cpp.json",
                 Path.cwd() / ".prover.json", Path.cwd() / ".prover" / "settings.json"):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)
    assert settings.get("max_steps") == 20
    assert load_project_defaults()[0] == {}
    assert models.resolved_model_name() == models.DEFAULT_MODEL
    assert load_provider_settings() == []
    assert FileCredentialStore().get("anthropic") is None
    assert LlamaCppBackend().effective_endpoint() == "http://127.0.0.1:8080"


def test_damaged_models_store_is_kept(config, capsys) -> None:
    store = config / "models.json"
    good = {"name": "small", "base_url": "https://api.example/v1", "api_key": "key-2"}
    bad = {"name": "big", "api_key": "key-1", "context_window": "128k"}
    original = json.dumps({"active": "big", "profiles": [bad, good]})
    store.write_text(original)
    assert [p.name for p in models.load_profiles()] == ["small"]
    assert models.save_store(active="small") is True
    copies = list(config.glob("models.json.damaged-*"))
    assert [c.read_text() for c in copies] == [original]
    assert copies[0].stat().st_mode & 0o777 == 0o600
    assert str(copies[0]) in capsys.readouterr().err
    # A clean store is simply rewritten.
    assert models.save_store(active="") is True
    assert len(list(config.glob("models.json.damaged-*"))) == 1


def test_save_store_reports_a_failed_write(config, monkeypatch) -> None:
    (config / "file").write_text("")
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(config / "file" / "sub"))
    assert models.save_store(active="x") is False


def test_damaged_credentials_are_not_overwritten(config) -> None:
    path = config / "credentials"
    path.write_text('{"anthropic": {"access_token": "precious"},}')
    with pytest.raises(OSError, match="cannot read the credential store"):
        FileCredentialStore().set(OAuthCredential(provider="llama.cpp", access_token="x"))
    assert "precious" in path.read_text()


def test_repo_settings_out_of_range_are_ignored(config) -> None:
    project = Path.cwd() / ".prover" / "settings.json"
    project.parent.mkdir()
    project.write_text(json.dumps({"workers": 100_000, "max_steps": 0, "context_window": 64_000}))
    assert (settings.get("workers"), settings.get("max_steps")) == (1, 20)
    assert settings.get("context_window") == 64_000


# --------------------------------------------------------- renewing sign-ins


def test_parallel_workers_renew_a_token_once(monkeypatch) -> None:
    spent = []

    def refresh(token: str, client_id: str = "") -> dict | None:
        spent.append(token)
        time.sleep(0.05)
        # Refresh tokens are single-use.
        return {"access_token": "new", "refresh_token": "R1", "expires_in": 3600} if spent == ["R0"] else None

    monkeypatch.setitem(access._REFRESHERS, "anthropic", (refresh, ""))
    FileCredentialStore().set(OAuthCredential(
        provider="anthropic", access_token="old", refresh_token="R0", expires_at=time.time() - 1))
    start = threading.Barrier(4)
    tokens = []

    def worker() -> None:
        start.wait()
        tokens.append(access.token_for_model("claude-x"))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert (spent, tokens) == (["R0"], ["new"] * 4)


def test_copilot_key_is_reused_until_it_expires(monkeypatch) -> None:
    exchanged = []

    def exchange(token: str) -> dict:
        exchanged.append(token)
        return {"token": f"key-{len(exchanged)}", "expires_at": time.time() + 1500}

    monkeypatch.setattr(access, "_copilot_exchange", exchange)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.githubcopilot.com")
    FileCredentialStore().set(OAuthCredential(provider="github-copilot", access_token="gh-reuse"))
    clients = {llm.client("copilot-x") for _ in range(3)}
    assert (len(clients), clients.pop().api_key, exchanged) == (1, "key-1", ["gh-reuse"])


def test_new_clients_do_not_close_those_in_use(config) -> None:
    (config / "models.json").write_text(json.dumps({"profiles": [
        {"name": f"p{i}", "base_url": "http://127.0.0.1:9/v1", "api_key": f"k{i}"} for i in range(12)]}))
    created = [llm.client(f"p{i}") for i in range(12)]
    assert not any(c.is_closed() for c in created)
    assert len(llm._clients) <= 8


# --------------------------------------------------------- which endpoint serves a model


def test_open_model_families_use_the_env_endpoint(config, monkeypatch) -> None:
    """A stored profile for one model must not capture other models."""
    (config / "models.json").write_text(json.dumps(
        {"active": "llama-3", "profiles": [{"name": "llama-3", "base_url": "http://127.0.0.1:8080/v1"}]}))
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    for name in ("gpt-4o", "qwen/qwen3-coder", "deepseek-v4", "mistral-large", "glm-5"):
        assert str(llm.client(name).base_url) == "http://127.0.0.1:9/v1/", name
    assert str(llm.client("llama-3").base_url) == "http://127.0.0.1:8080/v1/"
    # Nor does it hide the built-in providers.
    assert provider_config_from_name("anthropic").kind == "anthropic"

    async def load():
        return await CodingSession.load(CodingSessionConfig(model="llama-3", cwd=Path.cwd()))
    session = asyncio.run(load())
    assert session.harness.config.provider.base_url == "http://127.0.0.1:8080/v1"


def chat_args(**kwargs) -> argparse.Namespace:
    return argparse.Namespace(**{"model": "m", "provider": "", "cwd": None, "session_id": None, "go_on": False, **kwargs})


def test_unknown_provider_is_an_error(capsys) -> None:
    assert cmd_chat(chat_args(provider="antropic")) == 2
    err = capsys.readouterr().err
    assert "antropic" in err and "anthropic" in err


# --------------------------------------------------------- prover login


@pytest.mark.parametrize("provider", ["anthropic", "github-copilot"])
def test_device_sign_in_from_the_command_line(server, monkeypatch, capsys, provider) -> None:
    server.replies = [
        (200, json.dumps({"device_code": "D", "user_code": "ABCD-1234", "interval": 1,
                          "verification_uri": "https://device.example"})),
        (200, json.dumps({"access_token": "token"}))]
    for module, name in ((anthropic, "ANTHROPIC_DEVICE_CODE_URL"), (anthropic, "ANTHROPIC_TOKEN_URL"),
                         (github_copilot, "GITHUB_DEVICE_URL"), (github_copilot, "GITHUB_TOKEN_URL")):
        monkeypatch.setattr(module, name, server.url)
    assert cmd_login(argparse.Namespace(provider=provider)) == 0
    out = capsys.readouterr().out
    assert "https://device.example" in out and "ABCD-1234" in out
    assert FileCredentialStore().get(provider).access_token == "token"


@pytest.mark.parametrize("display", ["", ":0"])
def test_codex_sign_in_shows_the_address(monkeypatch, capsys, display) -> None:
    opened = []
    monkeypatch.setenv("DISPLAY", display)
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: opened.append(url))
    monkeypatch.setattr(codex, "_local_platform_server",
                        lambda state, timeout: codex.AuthorizationCode(code="C", state=state))
    monkeypatch.setattr(codex, "_exchange_code", lambda *a: {"access_token": "token"})
    assert cmd_login(argparse.Namespace(provider="openai-codex")) == 0
    shown = [line for line in capsys.readouterr().out.splitlines() if "/oauth/authorize?" in line]
    assert len(shown) == 1
    # A text browser would take over the terminal, so only a graphical one is opened.
    assert opened == (shown if display else [])


def test_idle_connection_does_not_block_the_codex_redirect(monkeypatch) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(codex, "LOCAL_PORT", port)
    result = []
    listener = threading.Thread(
        target=lambda: result.append(codex._local_platform_server("STATE", timeout=8)), daemon=True)
    listener.start()
    for _ in range(100):
        try:
            idle = socket.create_connection(("127.0.0.1", port))  # a browser's spare connection
            break
        except ConnectionRefusedError:
            time.sleep(0.02)
    with idle:
        url = f"http://127.0.0.1:{port}/auth/callback?code=C&state=STATE"
        with urllib.request.urlopen(url, timeout=4) as reply:
            assert reply.status == 200
        listener.join(4)
        assert [r.code for r in result] == ["C"]


# --------------------------------------------------------- prover chat and export


def test_chat_strips_terminal_escapes(server, monkeypatch, capsys) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", server.url)
    server.replies = [(200, chat_stream({"content": "ok \x1b]52;c;Y3Vy\x07 \x9b8m\u211d\tdone\n"}))]
    lines = iter(["hi"])

    def read(_prompt: str) -> str:
        try:
            return next(lines)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", read)
    assert cmd_chat(chat_args()) == 0
    out = capsys.readouterr().out
    assert "ok ]52;c;Y3Vy 8m\u211d\tdone\n" in out
    assert not {"\x1b", "\x07", "\x9b"} & set(out)


def test_export_accepts_a_session_id(capsys) -> None:
    sessions = sessions_dir()
    sessions.mkdir(parents=True)
    (sessions / "abc123.jsonl").write_text(json.dumps({"kind": "start", "statement": "1 = 1"}) + "\n")
    (sessions.parent / "secret.jsonl").write_text("{}\n")

    def export(session: str) -> int:
        return cmd_export(argparse.Namespace(session=session, output="out.jsonl", format="jsonl"))

    for name in ("abc123", "abc123.jsonl", str(sessions / "abc123.jsonl")):
        assert export(name) == 0, name
        assert "1 = 1" in Path("out.jsonl").read_text()
        Path("out.jsonl").unlink()
    for name in ("../secret", "missing", "."):
        assert export(name) == 2, name
    assert "session not found" in capsys.readouterr().err


# --------------------------------------------------------- extensions, templates, local server


def test_failed_extensions_are_dropped_and_named(tmp_path, capsys) -> None:
    directory = tmp_path / "ext"
    directory.mkdir()
    register = "    tau.register_tool('{0}', {{'execute': lambda a: a}})\n"
    (directory / "good.py").write_text("def setup(tau):\n" + register.format("good"))
    (directory / "half.py").write_text(
        "def setup(tau):\n" + register.format("half") + "    raise RuntimeError('missing key')\n")
    (directory / "quits.py").write_text("import sys\nsys.exit('needs numpy')\n")
    runtime = ExtensionRuntime.load([directory])
    assert ([e.name for e in runtime.extensions], list(runtime.tools)) == (["good"], ["good"])
    err = capsys.readouterr().err
    assert "missing key" in err and "needs numpy" in err


def test_front_matter_is_not_part_of_the_prompt(config) -> None:
    (config / "prompts").mkdir()
    (config / "prompts" / "review.md").write_text("---\ndescription: Review\n---\nReview {{ args }}\n")
    templates = load_prompt_templates()
    assert templates[0].description == "Review"
    assert expand_prompt_template_command("/review foo", templates) == "Review foo\n"


def test_local_doctor_survives_a_non_http_server() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()

        def answer() -> None:
            conn, _ = listener.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")

        threading.Thread(target=answer, daemon=True).start()
        report = LlamaCppBackend(endpoint=f"http://127.0.0.1:{listener.getsockname()[1]}").doctor()
    assert report["reachable"] is False
    assert "valid HTTP" in report["warning"]
