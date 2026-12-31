"""Provider identity and pricing from the proof loop through public reports."""

from __future__ import annotations

import json
from argparse import Namespace
from types import SimpleNamespace

import pytest

from agent import llm, main, mcp, models, prover_loop, race
from agent.cli import bench
from agent.provider_config import ProviderConfig, save_provider_settings
from agent.session_stats import calculate_session_stats
from agent.session_usage import collect_session_usage


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch, scripted_audit):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("PROVER_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("PROVER_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("PROVER_MODEL", "alias")
    monkeypatch.setenv("PROVER_PROVIDER", "gateway")
    for key in ("PROVER_NO_MODEL", "PROVER_PROVIDERS_PATH", "PROVER_LEMMA_PLAN"):
        monkeypatch.delenv(key, raising=False)
    save_provider_settings([ProviderConfig(name="gateway", kind="anthropic", api_key="private-key",
                                          base_url="https://example.org:8020/private/path?key=private-query",
                                          headers={"X-Tenant": "private-header"})])


def test_unknown_and_explicit_zero_prices(monkeypatch):
    assert llm.estimate_cost(100, 10, "alias") is None
    assert llm.estimate_cost(100, 10, "gpt-4o-local") is None
    assert llm.estimate_cost(100, 10, "gpt-4o-2025-01-01") == llm.estimate_cost(100, 10, "gpt-4o")
    models.save_store("alias", [models.ModelProfile("alias", provider="gateway", cost_in=0, cost_out=0)])
    assert llm.estimate_cost(100, 10, "alias") == 0
    monkeypatch.setenv("PROVER_PROVIDER", "ollama")
    assert llm.estimate_cost(100, 10, "alias") is None


def test_partial_or_missing_usage_cannot_be_priced():
    for usage in (None, SimpleNamespace(total_tokens=48), SimpleNamespace(prompt_tokens=12, total_tokens=15)):
        reply = llm._openai_reply("rfl", usage)
        assert llm.response_cost(reply, "gpt-4o") == {
            "pricing_status": "unknown_usage", "cost_usd": None, "model_calls": 1,
        }


@pytest.mark.parametrize(("reply", "status"), [
    (llm.LLMResponse("rfl", 7, 3, 10), "unknown_price"),
    (llm.LLMResponse("rfl"), "unknown_usage"),
    (llm.LLMResponse("rfl", 7, 3, 10, cost_usd=0), "estimated"),
])
def test_metering_reaches_sessions_mcp_and_ask(reply, status, monkeypatch, capsys):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: reply)
    monkeypatch.setattr(prover_loop.lean, "check_file", lambda p, *_: ("rfl" in p.read_text(), ""))
    statement = "theorem probe : (2 : Nat) + 1 = 3 := by sorry"
    result = prover_loop.prove(statement, max_steps=1, skip_hammers=True, goal_feedback=False, verbose=False)
    assert result.proved and result.pricing_status == status and result.model_calls == 1
    assert result.estimated_cost_usd == reply.cost_usd
    assert calculate_session_stats(result.trace).estimated_cost == reply.cost_usd
    assert collect_session_usage(result.trace).total_cost == reply.cost_usd
    monkeypatch.setattr(main, "prove", lambda *a, **k: result)
    monkeypatch.setattr("agent.cli.prove._warn_model_mismatch", lambda: None)
    args = main._build_parser().parse_args(["ask", statement])
    assert args.fn(args) == 0
    output = capsys.readouterr()
    if status != "estimated":
        assert "cost=unknown" in output.err and "$0.000000" not in output.err
    for public in [mcp._result_json(result, statement), json.loads(output.out),
                   *(r for r in result.trace if r["event"] in ("llm_response", "result"))]:
        assert public["pricing_status"] == status and public["model_calls"] == 1
        assert public["cost_usd"] == reply.cost_usd
        assert public["model"] == "alias" and public["provider"] == {
            "name": "gateway", "kind": "anthropic", "origin": "https://example.org:8020"}
        assert "private" not in json.dumps(public)


def test_race_totals_do_not_hide_an_unpriced_attempt(monkeypatch):
    def prove(statement, model_name=None, **kwargs):
        if not model_name:
            return prover_loop.Result(statement, False, 0, 0)
        assert models.provider_for_model(model_name).name == "ollama"
        return prover_loop.Result(statement, model_name == "a", 1, 1, model=model_name, model_calls=1,
                                  pricing_status="estimated" if model_name == "a" else "unknown_price",
                                  total_tokens=5, estimated_cost_usd=0.02 if model_name == "a" else None)

    with models.provider_scope("ollama"):
        result = race.race(prove, "target", ["a", "b"], verbose=False)
    assert result.proved and result.total_tokens == 10 and result.model_calls == 2
    assert result.pricing_status == "partial" and result.estimated_cost_usd is None


def test_automation_cost_is_known():
    assert llm.cost_summary([]) == {"pricing_status": "not_used", "model_calls": 0, "total_cost_usd": 0}
    assert llm.cost_summary([{"pricing_status": "not_used", "cost_usd": 0, "model_calls": 0},
                             {"pricing_status": "estimated", "cost_usd": 0, "model_calls": 1}]) == {
        "pricing_status": "estimated", "model_calls": 1, "total_cost_usd": 0,
    }


def test_bench_reports_and_resume_keep_unknown_costs(tmp_path, monkeypatch, capsys, scripted_audit):
    def simulate(statement, **kwargs):
        assert models.provider_for_model("alias").name == "ollama"
        unknown = kwargs["problem_id"] == "a"
        proof = prover_loop.HEADER + statement + " := by trivial"
        return prover_loop.Result(
            statement, True, 1, 0.1, proof=proof, check=scripted_audit(statement, proof),
            model="alias" if unknown else "other", model_calls=1,
            provider=llm.provider_for_run("alias").public_info(),
            pricing_status="unknown_usage" if unknown else "estimated", total_tokens=0 if unknown else 10,
            estimated_cost_usd=None if unknown else 0.01)

    monkeypatch.setattr(main, "prove_best_of", simulate)
    monkeypatch.setattr(bench, "_warn_model_mismatch", lambda: None)
    source = tmp_path / "input.json"
    source.write_text(json.dumps([{"id": i, "difficulty": "easy", "statement": f"theorem {i} : True"}
                                  for i in ["a", "b"]]))
    full, compact = tmp_path / "full.json", tmp_path / "compact.json"
    for start in [1, 2]:
        args = Namespace(problems=str(source), max_steps=1, no_goal_feedback=True, no_record=True,
                         no_hammers=True, n_attempts=1, full_file=False, adaptive=False, parallel=2,
                         start=start, report=str(full), results=str(compact))
        with models.provider_scope("ollama"):
            assert bench.cmd_bench(args) == 0
        out = capsys.readouterr().out
        assert "estimated cost: unknown" in out and "Proved without a model: 0" in out
        for report in [full, compact]:
            data = json.loads(report.read_text())
            assert data["total_cost_usd"] is None and data["pricing_status"] == "partial"
            assert data["model_calls"] == 2 and data["model"] == "mixed"
            assert data["models"] == ["alias", "other"] and data["provider"]["name"] == "ollama"
            a, b = data["results"]
            assert a["proved"] and b["proved"]
            assert a["cost_usd"] is None and a["pricing_status"] == "unknown_usage"
            assert b["cost_usd"] == 0.01 and b["pricing_status"] == "estimated"
            assert a["provider"] == b["provider"] == data["provider"]
