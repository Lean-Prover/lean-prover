"""Shared project allowances through CLI dispatch, SDK tools and in-memory provider requests."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent import fill, lean, llm, mcp_files, validate
from agent.cli.parser import cli
from agent.providers.anthropic import httpx


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("PROVER_NO_MODEL", "PROVER_SKIP_AXIOM_AUDIT", "PROVER_PROVIDERS_PATH",
                 "PROVER_EMBED", "PROVER_LEMMA_PLAN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "CONFIG_DIR": str(tmp_path / "config"), "LOGS_DIR": str(tmp_path / "logs"),
        "SESSIONS_DIR": str(tmp_path / "sessions"), "OFFLINE": "1", "PROVIDER": "ollama",
        "MODEL": "gpt-4o", "AUTOMATION": "0", "PERMISSION_MODE": "auto", "RETRIEVE": "0",
    }.items():
        monkeypatch.setenv(f"PROVER_{name}", value)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setattr(llm, "_clients", {})
    monkeypatch.setattr(lean, "check_file", lambda path, root: ("rfl" in path.read_text(), "goals remain"))
    monkeypatch.setattr(validate, "audit_file", lambda *a, **kw: validate.ValidationResult(True, "", "", []))
    monkeypatch.setattr("agent.lsp.LeanLSP", lambda *a: Mock(goal_at_end=lambda *_: ""))
    monkeypatch.setitem(mcp_files.HANDLERS, "check_file", lambda *a: {"ok": False})

    state = SimpleNamespace(seen=[], status=200, answer="rfl",
                            usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6})

    def answer(request):
        state.seen.append(request)
        assert request.url.path == "/v1/chat/completions"
        if state.status != 200:
            return httpx.Response(state.status, json={"error": {"message": "temporarily unavailable"}})
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": state.answer}}], "usage": state.usage,
        })

    transport = httpx.MockTransport(answer)
    original = httpx.Client.__init__

    def fake(self, *args, **kwargs):
        original(self, *args, **{**kwargs, "transport": transport})

    monkeypatch.setattr(httpx.Client, "__init__", fake)
    return state


def _run(*flags, count=3, files=False, expected=1):
    tasks = [{"id": f"t{i}", "statement": f"theorem t{i} (n : Nat) : n = n"} for i in range(count)]
    if files:
        Path("A.lean").write_text("theorem unfinished : True := by sorry")
        tasks.append({"id": "gaps", "path": "A.lean"})
        flags = (*flags, "--fill", "--use-model")
    Path("tasks.json").write_text(json.dumps({"tasks": tasks}))
    with pytest.raises(SystemExit) as exit_info:
        cli(["project", "tasks.json", "--workers", "4", "--max-steps", "3", *flags])
    assert exit_info.value.code == expected
    if expected == 2:
        assert not Path("prover-project.json").exists()
        return None
    return json.loads(Path("prover-project.json").read_text())


def test_last_admitted_proof_is_checked_and_scope_is_reset(server):
    report = _run("--max-model-calls", "1", count=1, expected=0)
    assert report["complete"] and report["tasks"][0]["status"] == "verified"
    assert report["model_calls"] == 1 and report["total_tokens"] == 6 and report["total_cost_usd"] == 0.00005
    assert report["budget"]["exhausted"] == "model_call_budget" and "termination" not in report
    assert llm.chat("test", [], retries=0).content == "rfl" and len(server.seen) == 2


@pytest.mark.parametrize(("flags", "reason", "calls"), [
    (("--max-model-calls", "0"), "model_call_budget", 0),
    (("--max-model-calls", "2"), "model_call_budget", 2),
    (("--token-budget", "5"), "token_budget", 1),
    (("--token-budget", "6"), "token_budget", 1),
    (("--cost-budget-usd", "0.000045"), "cost_budget", 1),
    (("--cost-budget-usd", "0"), "cost_budget", 0),
    (("--cost-budget-usd", "1", "--model", "unpriced"), "unknown_price", 0),
])
def test_worker_caps_and_soft_overshoot(server, flags, reason, calls):
    report = _run(*flags, "--events", "events.jsonl")
    assert report["termination"] == reason and not report["complete"]
    assert report["model_calls"] == len(server.seen) == calls
    assert report["total_tokens"] == 6 * calls and report["budget"]["in_flight"] == 0
    assert sum(t["status"] == "verified" for t in report["tasks"]) == calls
    assert sum(t.get("termination") == reason for t in report["tasks"]) == 3 - calls
    assert all(t["model_calls"] == 0 for t in report["tasks"] if t.get("termination"))
    assert reason in Path("events.jsonl").read_text()


def test_file_gap_workers_share_statement_allowance(server, monkeypatch):
    def gaps(path, *a, ask, **kw):
        # Like fill.solve, ask for independent gaps in parallel on nested workers.
        with ThreadPoolExecutor(max_workers=4) as pool:
            answers = list(pool.map(lambda _: ask("fill", [{"role": "user", "content": "True"}]), range(10)))
        assert sum(s == "rfl" for s in answers) <= 3
        return fill.Outcome(path.read_text(), path.read_text(), [])

    monkeypatch.setattr(fill, "fill_file", gaps)
    report = _run("--max-model-calls", "3", count=1, files=True)
    assert report["model_calls"] == len(server.seen) == 3
    assert report["total_tokens"] == 18 and report["total_cost_usd"] == pytest.approx(0.00015)
    task = next(t for t in report["tasks"] if "path" in t)
    assert task["termination"] == "model_call_budget" and 2 <= task["model_calls"] <= 3
    assert Path("A.lean").read_text().endswith("sorry")


def test_unknown_token_usage_stops_soft_budget_and_is_preserved(server):
    server.usage = None
    report = _run("--token-budget", "200")
    assert report["termination"] == "unknown_usage" and report["pricing_status"] == "unknown_usage"
    assert report["total_cost_usd"] is None and report["model_calls"] == len(server.seen) == 1
    assert not report["budget"]["token_usage_complete"]


def test_transient_failures_cannot_retry_past_cap(server):
    server.status = 503
    report = _run("--max-model-calls", "1", count=1)
    assert report["model_calls"] == len(server.seen) == 1
    assert report["termination"] == "model_call_budget" and report["total_cost_usd"] is None


def test_failed_file_tool_keeps_its_model_usage(server, monkeypatch):
    def broken(path, *a, ask, **kw):
        assert ask("fill", []) == "rfl"
        raise ValueError("the source changed")

    monkeypatch.setattr(fill, "fill_file", broken)
    report = _run("--max-model-calls", "3", "--model", "unpriced", files=True, count=0)
    assert report["tasks"][0]["status"] == "error"
    assert report["model_calls"] == len(server.seen) == 1 and report["total_tokens"] == 6
    assert report["total_cost_usd"] is None and report["pricing_status"] == "unknown_price"


def test_planning_consumes_allowance_and_embeds_fall_back(server, monkeypatch):
    monkeypatch.setenv("PROVER_LEMMA_PLAN", "1")
    report = _run("--max-model-calls", "1", count=1)
    assert report["tasks"][0]["termination"] == "model_call_budget"
    assert report["model_calls"] == len(server.seen) == 1
    with llm.ModelBudget(0, None, None).task("a", lambda: False):
        assert llm.embed(["not sent"]) is None
    assert len(server.seen) == 1


@pytest.mark.parametrize("flags", [
    ("--max-model-calls", "-1"), ("--cost-budget-usd", "nan"),
    ("--cost-budget-usd", "inf"), ("--token-budget", "-1"),
])
def test_invalid_limits_fail_before_running(server, flags):
    _run(*flags, expected=2)
    assert not server.seen


def test_no_budget_preserves_default_reporting(server):
    report = _run(count=1, expected=0)
    assert len(server.seen) == 1 and report["complete"] and "budget" not in report


def test_resume_resets_the_invocation_limit(server):
    first = _run("--max-model-calls", "0", count=1)
    assert first["termination"] == "model_call_budget" and not server.seen
    resumed = _run("--max-model-calls", "1", "--resume", count=1, expected=0)
    assert resumed["complete"] and resumed["model_calls"] == len(server.seen) == 1


def test_automation_can_succeed_with_no_allowance(server, monkeypatch):
    monkeypatch.setattr(lean, "check_file", lambda path, root: ("prover_finish" in path.read_text(), ""))
    report = _run("--max-model-calls", "0", expected=0)
    assert report["complete"] and "termination" not in report
    assert not server.seen and report["model_calls"] == 0 and report["pricing_status"] == "not_used"


def test_reserved_call_shows_in_flight_and_is_not_double_counted():
    import threading

    pending, release = threading.Event(), threading.Event()
    budget = llm.ModelBudget(1, None, None)

    def delayed():
        pending.set()
        assert release.wait(5)
        return llm.LLMResponse("rfl", 4, 2, cost_usd=0.1)

    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(budget.generate, "active", lambda: False, "m", delayed)
        try:
            assert pending.wait(5)
            blocked = budget.generate("other", lambda: False, "m", lambda: pytest.fail("allowance exceeded"))
            assert blocked.termination == "model_call_budget"
            state, rows = budget.snapshot()
            assert state["in_flight"] == 1 and not state["token_usage_complete"]
            assert rows["active"]["model_calls"] == 1 and rows["active"]["cost_usd"] is None
            assert rows["other"]["model_calls"] == 0
        finally:
            release.set()
        assert future.result().content == "rfl"
    state, rows = budget.snapshot()
    assert state["in_flight"] == 0 and state["token_usage_complete"]
    assert rows["active"]["tokens"] == 6 and rows["active"]["cost_usd"] == 0.1


def test_preflight_rejects_prompt_before_any_generation(server):
    report = _run("--token-budget", "10", "--reserve-input", count=1)
    assert not server.seen and report["model_calls"] == 0 and report["total_tokens"] == 0
    assert report["budget"]["reserve_input"] and report["termination"] == "token_budget"
    reservation = report["tasks"][0]["last_reservation"]
    assert reservation["denied"] == "token_budget" and reservation["prompt_bytes"] > 10
    assert "theorem" not in json.dumps(reservation)


def test_preflight_limits_cost_and_accounts_for_usage(server):
    prompt = llm.prompt_reserve("prove", [])
    # Leave room for seven output tokens at the built-in estimate plus a small margin.
    cost = (prompt * 1.25 * 5 + 7.4 * 15) / 1_000_000
    budget = llm.ModelBudget(None, 2000, cost, reserve_input=True)
    with budget.task("a", lambda: False):
        assert llm.chat("prove", []).content == "rfl"
        assert llm.chat("prove", []).content == "rfl"
        assert llm.chat("prove", []).termination == "cost_budget"
    assert [json.loads(req.content)["max_tokens"] for req in server.seen] == [7, 4]
    assert budget.snapshot()[0]["termination"] == "cost_budget"


def test_reservation_requires_limit_and_known_price(server):
    _run("--reserve-input", expected=2)
    blocked = _run("--reserve-input", "--cost-budget-usd", "0.10", "--model", "unpriced", count=1)
    assert not server.seen and blocked["termination"] == "unknown_price"


def test_project_hint_reaches_file_workers(server, monkeypatch):
    def gaps(path, *a, notes, ask, **kw):
        assert notes == "use the identity"
        assert ask("prove", [{"role": "user", "content": notes}]) == "rfl"
        return fill.Outcome(path.read_text(), path.read_text(), [])

    monkeypatch.setattr(fill, "fill_file", gaps)
    Path("One.lean").write_text("theorem eq : True := by sorry")
    Path("tasks.json").write_text(json.dumps({"tasks": [{"id": "one", "path": "One.lean", "hint": "use the identity"}]}))
    with pytest.raises(SystemExit) as result:
        cli(["project", "tasks.json", "--fill", "--use-model", "--max-model-calls", "1"])
    assert result.value.code == 1 and len(server.seen) == 1
    assert b"use the identity" in server.seen[0].content


def test_file_sdk_shares_allowance_across_gap_workers(server, monkeypatch):
    from agent import sdk

    def gaps(path, *a, notes, ask, rounds, **kw):
        assert notes == "Unicode 𝕟" and rounds == 2
        with ThreadPoolExecutor(3) as pool:
            calls = list(pool.map(lambda _: ask("prove", []), range(4)))
        assert calls.count("rfl") == 1
        return fill.Outcome(path.read_text(), path.read_text(), [])

    monkeypatch.setattr(fill, "fill_file", gaps)
    Path("One.lean").write_text("theorem eq : True := by sorry")
    reply = sdk.fill("One.lean", use_model=True, hint="Unicode 𝕟", max_model_calls=1, max_steps=2,
                     token_budget=1000, reserve_input=True)
    assert reply["ok"], reply
    data = reply["result"]
    assert data["tokens"] == 6 and data["model_calls"] == len(server.seen) == 1
    assert data["termination"] == data["budget"]["termination"] == "model_call_budget"
    assert not data["written"] and data["budget"]["in_flight"] == 0


def test_sdk_zero_model_allowance_does_not_contact_provider(server):
    from agent import sdk

    result = sdk.prove("theorem t (n : Nat) : n = n", max_model_calls=0)
    assert result["ok"] and not server.seen
    assert result["result"]["termination"] == "model_call_budget"
    assert result["result"]["model_calls"] == 0
