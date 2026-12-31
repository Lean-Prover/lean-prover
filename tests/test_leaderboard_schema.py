"""leaderboard.json schema validation — keeps the public site from breaking."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REQUIRED_TOP_LEVEL = {"name", "score", "total", "tiers", "max_steps", "date"}
REQUIRED_TIER = {"proved", "total"}
ALLOWED_TIER_NAMES = {"trivial", "easy", "medium", "hard"}


@pytest.fixture(params=["recorded", "local"])
def board(request, monkeypatch, tmp_path, scripted_benchmark):
    """A board written by `prover leaderboard --run`, and your own if you have one.

    leaderboard.json is generated and not in git, so a fresh clone has none.
    """
    if request.param == "local":
        local = Path("leaderboard.json")
        if not local.exists():
            pytest.skip("no local leaderboard.json")
        return json.loads(local.read_text())

    import argparse

    from agent import main as main_mod

    problems = tmp_path / "problems.json"
    problems.write_text(json.dumps([
        {"id": f"p{i}", "difficulty": tier,
         "statement": f"theorem p{i} : True := by\n  sorry"}
        for i, tier in enumerate(["trivial", "easy", "easy", "medium", "hard"])]))

    def fake_prove_one(pd, *_args, **_kwargs):
        return scripted_benchmark(pd, proved=pd["difficulty"] != "hard"), 0, 0.0

    monkeypatch.setattr(main_mod, "_prove_one", fake_prove_one)
    monkeypatch.setattr(main_mod, "BOARD_FILE", str(tmp_path / "leaderboard.json"))
    for name in ("model-a", "model-b", "model-a"):  # a second run replaces the first
        args = argparse.Namespace(run=True, problems=str(problems), max_steps=0,
                                  name=name, set="nope")
        assert main_mod._leaderboard_run(args) == 0
    return json.loads(Path(main_mod.BOARD_FILE).read_text())


def test_board_is_a_list(board) -> None:
    assert isinstance(board, list)


def test_entries_have_required_fields(board) -> None:
    for entry in board:
        missing = REQUIRED_TOP_LEVEL - set(entry)
        assert not missing, f"entry {entry.get('name')!r} missing fields: {missing}"


def test_scores_are_consistent(board) -> None:
    for entry in board:
        tier_sum = sum(t["proved"] for t in entry["tiers"].values())
        assert entry["score"] == tier_sum, (
            f"{entry['name']}: score {entry['score']} != tier sum {tier_sum}"
        )
        total_sum = sum(t["total"] for t in entry["tiers"].values())
        assert entry["total"] == total_sum, (
            f"{entry['name']}: total {entry['total']} != tier total sum {total_sum}"
        )


def test_tier_proved_within_total(board) -> None:
    for entry in board:
        for tier, counts in entry["tiers"].items():
            assert set(counts) >= REQUIRED_TIER, f"{entry['name']}/{tier} shape"
            assert 0 <= counts["proved"] <= counts["total"], (
                f"{entry['name']}/{tier}: proved {counts['proved']} out of range"
            )
        assert set(entry["tiers"]) <= ALLOWED_TIER_NAMES, (
            f"{entry['name']} has unknown tier names"
        )


def test_names_unique(board) -> None:
    names = [entry["name"] for entry in board]
    assert len(names) == len(set(names)), "duplicate leaderboard entries"


def test_valid_step_budget(board) -> None:
    for entry in board:
        steps = entry["max_steps"]
        assert type(steps) is int and steps >= 0
        if "model_mode" in entry:
            assert entry["model_mode"] == ("disabled" if steps == 0 else "enabled")


# ---- result versioning / comparability (agent.main bench + leaderboard) ----

def _entry(name="m", schema=1, solver="prove_best_of", steps=20,
           sha="abc123", toolchain="tc", hashes=None, score=5,
           result_version=1):
    return {
        "name": name, "schema_version": schema, "solver": solver,
        "max_steps": steps, "problems_sha256": sha, "toolchain": toolchain,
        "score": score, "total": 10, "date": "2026-01-01",
        "result_version": result_version,
        "statement_hashes": hashes or {},
        "tiers": {"hard": {"proved": score, "total": 10}},
    }


def _cfg(**over):
    cfg = {
        "max_steps": 20, "solver": "prove_best_of",
        "problems_sha256": "abc123", "toolchain": "tc",
        "statement_hashes": {},
    }
    cfg.update(over)
    return cfg


def test_upsert_supersedes_same_name_config() -> None:
    from agent import main as main_mod

    cfg = _cfg()
    old = _entry(name="m", score=3)
    new = _entry(name="m", score=9, result_version=2)
    out = main_mod._upsert_board([old], new, cfg)
    assert [e["name"] for e in out] == ["m"], "older run of same name+config replaced"
    assert out[0]["score"] == 9


def test_upsert_keeps_distinct_names() -> None:
    from agent import main as main_mod

    cfg = _cfg()
    a = _entry(name="a", score=9)
    b = _entry(name="b", score=5)
    out = main_mod._upsert_board([a], b, cfg)
    assert sorted(e["name"] for e in out) == ["a", "b"]
    assert out[0]["name"] == "a"  # ranked by score descending


def test_entry_reasons_flags_mismatched_config() -> None:
    from agent import main as main_mod

    assert main_mod._entry_reasons(_entry(), _cfg()) == []
    # wrong max_steps + wrong problems_sha256
    reasons = main_mod._entry_reasons(_entry(steps=6, sha="other"), _cfg())
    assert any("max_steps" in r for r in reasons)
    assert any("problems_sha256" in r for r in reasons)
    # wrong solver
    reasons = main_mod._entry_reasons(_entry(solver="prove"), _cfg())
    assert any("solver" in r for r in reasons)


def test_entry_reasons_flags_schema_version() -> None:
    from agent import main as main_mod

    reasons = main_mod._entry_reasons(_entry(schema=0), _cfg())
    assert any("schema_version" in r for r in reasons)


def test_entry_reasons_flags_statement_drift() -> None:
    from agent import main as main_mod

    cfg = _cfg(statement_hashes={"a": "newhash"})
    reasons = main_mod._entry_reasons(_entry(hashes={"a": "oldhash"}), cfg)
    assert any("drifted" in r for r in reasons)


def test_leaderboard_run_records_versioned_entry(monkeypatch, tmp_path, scripted_benchmark) -> None:
    import argparse
    import json

    from agent import main as main_mod

    p = tmp_path / "problems.json"
    p.write_text(json.dumps(
        [{"id": "t1", "difficulty": "easy",
          "statement": "theorem t1 : True := by\n  sorry"}]))
    calls = []

    def fake_prove_one(pd, ms, idx, total, *a, **k):
        calls.append((pd["id"], ms))
        return scripted_benchmark(pd), 0, 0.0

    monkeypatch.setattr(main_mod, "_prove_one", fake_prove_one)
    monkeypatch.setattr(main_mod, "load_board", list)
    boardf = tmp_path / "lb.json"
    monkeypatch.setattr(main_mod, "BOARD_FILE", str(boardf))
    args = argparse.Namespace(run=True, problems=str(p), max_steps=20,
                              name="m", set="nope")
    assert main_mod._leaderboard_run(args) == 0
    assert calls == [("t1", 20)]
    board = json.loads(boardf.read_text())
    assert len(board) == 1
    e = board[0]
    assert e["schema_version"] == main_mod.SCHEMA_VERSION
    assert e["solver"] == main_mod.LEADERBOARD_SOLVER
    assert e["result_version"] == 1
    assert e["name"] == "m"


def test_cmd_bench_refuses_drifted_frozen_set(monkeypatch, tmp_path, capsys) -> None:
    import argparse
    import json

    from agent import main as main_mod

    p = tmp_path / "problems.json"
    p.write_text(json.dumps(
        [{"id": "t1", "difficulty": "hard", "statement": "s"}]))
    sets = tmp_path / "sets"
    sets.mkdir()
    (sets / "core.toml").write_text('problems = [{ id = "t1", revision = 2 }]\n')
    args = argparse.Namespace(problems=str(p), set="core", max_steps=20, start=1,
                              parallel=1, no_goal_feedback=False, no_record=False,
                              no_hammers=False, n_attempts=1, full_file=False,
                              adaptive=False, validate=False, report=None)
    assert main_mod.cmd_bench(args) == 1
    assert "refusing to run" in capsys.readouterr().err


def test_prove_one_uses_prove_best_of_and_stamps_hash(monkeypatch) -> None:
    from types import SimpleNamespace

    from agent import main as main_mod
    from agent.problems import statement_hash

    called = {"best": 0, "plain": 0}

    def fake_best(*a, **k):
        called["best"] += 1
        return SimpleNamespace(proved=True, steps=3, seconds=1.0,
                               total_tokens=10, total_prompt_tokens=5,
                               total_completion_tokens=5,
                               estimated_cost_usd=0.001,
                               session_path=None, trace=[], attempts=[[]])

    def fake_plain(*a, **k):
        called["plain"] += 1
        return fake_best(*a, **k)

    monkeypatch.setattr(main_mod, "prove_best_of", fake_best)
    monkeypatch.setattr(main_mod, "prove", fake_plain)
    res, _tok, _cost = main_mod._prove_one(
        {"id": "t1", "difficulty": "easy", "statement": "theorem t : True := by\n  sorry"},
        20, 1, 1)
    assert called["best"] == 1 and called["plain"] == 0, "bench/leaderboard worker uses prove_best_of"
    assert res["statement_hash"] == statement_hash("theorem t : True := by\n  sorry")


def test_write_results_is_compact_and_stamped(tmp_path, scripted_audit) -> None:
    """bench --results emits a web-friendly per-problem doc, no trace/attempts."""
    import argparse

    from agent.cli.bench import write_results
    from agent.cli.leaderboard import LEADERBOARD_SOLVER

    args = argparse.Namespace(max_steps=20, problems="benchmark/problems.json")
    results = [
        {"id": "p1", "difficulty": "easy", "statement": "theorem x : True := by trivial",
         "proved": True, "steps": 3, "seconds": 1.5, "tokens": 120,
         "trace": ["x"], "attempts": [1], "proof": "theorem x : True := by trivial"},
        {"id": "p2", "difficulty": "hard", "statement": "theorem y : False := by sorry",
         "proved": False, "steps": 5, "seconds": 2.0, "tokens": 200,
         "trace": ["y"], "attempts": [1], "proof": "rejected by the audit"},
    ]
    prov = {"benchmark_commit": "abc", "toolchain": "v4.33.0",
            "problems_sha256": "deadbeef"}
    out = tmp_path / "results.json"
    first = results[0]
    first.update(check=scripted_audit(first["statement"], first["proof"]), outcome="verified", verified=True)
    first["check"]["receipt"] = {"sha256": {"/private/path": "not public"}}
    write_results(str(out), results, args, prov)

    doc = json.loads(out.read_text())
    assert doc["schema_version"] == 1
    assert doc["max_steps"] == 20
    assert doc["solver"] == LEADERBOARD_SOLVER
    assert doc["provenance"]["benchmark_commit"] == "abc"
    assert [r["id"] for r in doc["results"]] == ["p1", "p2"]
    entry = doc["results"][0]
    assert entry["proved"] is True and entry["difficulty"] == "easy"
    assert entry["steps"] == 3 and entry["seconds"] == 1.5 and entry["tokens"] == 120
    # web page only needs these fields; the heavy report fields stay out
    assert "trace" not in entry and "attempts" not in entry
    assert entry["proof"].endswith("trivial") and "proof" not in doc["results"][1]
    assert entry["check"]["replayed"] and entry["verified"]
    assert "/private/" not in out.read_text() and "scripted.lean" not in out.read_text()
    for change in ({"proof": "changed"}, {"statement": "different"}, {"verification": "skipped"},
                   {"check": None}, {"verified": False}, {"false": "claim"}):
        write_results(str(out), [{**first, **change}], args, prov)
        altered = json.loads(out.read_text())
        assert not altered["complete"]
        row = altered["results"][0]
        assert not row["proved"] and row["outcome"] == "unaudited" and "proof" not in row


def test_no_model_export_cannot_select_a_provider_or_invent_a_refutation(tmp_path, monkeypatch):
    import argparse

    from agent.cli import bench

    monkeypatch.setattr(bench.llm, "model", lambda: 1 / 0)
    out = tmp_path / "results.json"
    bench.write_results(str(out), [{"id": "t", "proved": False, "outcome": "refuted", "false": "claim",
                                   "statement": "theorem t : True"}], argparse.Namespace(max_steps=0))
    data = json.loads(out.read_text())
    assert not data["complete"] and data["model"] == "no model"
    assert data["results"][0]["outcome"] == "unaudited"


@pytest.fixture
def synthetic_run(tmp_path, monkeypatch, scripted_benchmark):
    """A named, synthetic development exercise with no model or external process."""
    from argparse import Namespace

    from agent import llm, main
    from agent.cli import leaderboard

    source = tmp_path / "problems.json"
    source.write_text(json.dumps([{"id": name, "difficulty": "easy", "statement": f"theorem {name} : True := by sorry"}
                                  for name in ("t", "u")]))
    board = tmp_path / "leaderboard.json"
    results = tmp_path / "results.json"
    args = Namespace(problems=str(source), max_steps=0, name=None, results=str(results), set=None)
    monkeypatch.setattr(main, "BOARD_FILE", str(board))
    monkeypatch.setattr(llm, "model", lambda: pytest.fail("model selected"))
    monkeypatch.setattr(leaderboard, "_warn_model_mismatch", lambda: pytest.fail("provider probe"))
    monkeypatch.setenv("PROVER_MODEL", "private-default")
    monkeypatch.setenv("PROVER_STEPS_EASY", "3")

    def run(alter=lambda rows: None):
        def finish(tasks, max_steps, **kwargs):
            assert max_steps == 0
            rows = [scripted_benchmark(task, proved=i == 0) for i, task in enumerate(tasks)]
            alter(rows)
            return rows, 0, 0.0

        monkeypatch.setattr(main, "_run_problems", finish)
        return main._leaderboard_run(args)

    return run, args, source, board, results


@pytest.mark.parametrize("disabled", [False, True])
def test_no_model_board_and_export_share_the_actual_budget(synthetic_run, monkeypatch, disabled):
    run, args, _, board, results = synthetic_run
    if disabled:
        monkeypatch.setenv("PROVER_NO_MODEL", "1")
        args.max_steps = 12
    assert run() == 0
    entry, = json.loads(board.read_text())
    report = json.loads(results.read_text())
    assert entry["name"] == report["model"] == "no model"
    assert entry["max_steps"] == report["max_steps"] == 0
    assert entry["model_mode"] == "disabled"
    assert entry["model_calls"] == entry["total_tokens"] == 0
    assert entry["pricing_status"] == "not_used" and entry["total_cost_usd"] == 0
    assert "private-default" not in board.read_text() + results.read_text()
    assert entry["settings"] == report["settings"]
    assert entry["settings"]["routes"]["easy"] == {"max_steps": 0, "model": "", "provider": None}
    assert entry["score"] == entry["unresolved"] == 1 and entry["refuted"] == 0
    assert entry["complete"] is report["complete"] is True
    assert [row["proved"] for row in report["results"]] == [True, False]
    args.name = "local trial"
    assert run() == 0
    assert json.loads(results.read_text())["model"] == "no model"


@pytest.mark.parametrize("change", [
    {"proof": "different"}, {"check": None}, {"verified": False}, {"outcome": "unresolved"},
    {"statement": "theorem t : False"}, {"id": "missing"}, {"statement_hash": "other"},
    {"verification": "skipped"}, {"verification": "illustrated"}, {"model_calls": 1},
    {"attempt_usage": [{"model": "secret-model", "model_calls": 1}]},
    {"tokens": 3}, {"model": "private-default"}, {"difficulty": "medium"}, {"proved": 1},
])
def test_board_preserves_outputs_if_claim_or_identity_disagrees(synthetic_run, change):
    run, _, _, board, results = synthetic_run
    assert run() == 0
    before = board.read_bytes(), results.read_bytes()
    assert run(lambda rows: rows[0].update(change)) != 0
    assert (board.read_bytes(), results.read_bytes()) == before


def test_board_requires_all_tasks_once_and_unchanged_inputs(synthetic_run):
    run, _, source, board, results = synthetic_run
    for alter in [lambda rows: rows[0].clear(), lambda rows: rows.__setitem__(0, None),
                  lambda rows: rows.pop(), lambda rows: rows.append(rows[0]), lambda rows: rows.reverse(),
                  lambda rows: rows[1].update(outcome="cancelled"), lambda rows: rows[1].update(outcome="refuted"),
                  lambda rows: rows[1].update(outcome="unavailable"), lambda rows: rows[1].update(outcome="timed_out"),
                  lambda rows: source.write_text(source.read_text().replace("True", "False"))]:
        assert run(alter) != 0
        assert not results.exists() and not board.exists()


def test_board_checks_paths_and_budget_before_solving(synthetic_run, monkeypatch):
    from agent import main
    from agent.cli import leaderboard

    _, args, source, board, results = synthetic_run
    before = source.read_bytes()
    monkeypatch.setattr(main, "_run_problems", lambda *a, **kw: pytest.fail("solver launched"))
    for path in [source, board]:
        args.results = str(path)
        assert leaderboard._leaderboard_run(args) != 0
    args.results = str(results)
    args.max_steps = -1
    assert leaderboard._leaderboard_run(args) != 0
    args.max_steps = 0
    monkeypatch.setattr(main, "BOARD_FILE", str(source))
    assert leaderboard._leaderboard_run(args) != 0
    assert source.read_bytes() == before and not board.exists() and not results.exists()


def test_comparable_scores_need_every_statement_and_matching_conditions():
    from agent import main

    cfg = _cfg(statement_hashes={"a": "aaa", "b": "bbb"}, settings={"profile": "kernel"})
    entry = dict(_entry(hashes=cfg["statement_hashes"]), settings=cfg["settings"])
    assert main._entry_reasons(entry, cfg) == []
    for change in [{"statement_hashes": {}}, {"statement_hashes": {"a": "aaa"}},
                   {"settings": {"profile": "historical"}}, {"settings": None}]:
        assert main._entry_reasons({**entry, **change}, cfg)


def test_automation_steps_are_independent_of_inference_budget(synthetic_run, scripted_benchmark, monkeypatch):
    from argparse import Namespace

    from agent import main
    from agent.cli import bench

    _, args, source, board, results = synthetic_run
    opts = vars(args) | {"report": str(board), "start": 1, "n_attempts": 1, "parallel": 1, "no_hammers": False,
                         "full_file": False, "no_record": True, "adaptive": False, "no_goal_feedback": False}

    monkeypatch.setattr(main, "_prove_one", lambda p, *a: (scripted_benchmark(p), 0, 0.0))
    assert bench.cmd_bench(Namespace(**opts)) == 0
    assert bench.cmd_bench(Namespace(**(opts | {"start": 2}))) == 0
    assert json.loads(board.read_text())["score"] == 2
    compact = json.loads(results.read_text())
    assert compact["model_calls"] == 0 and compact["complete"]
    assert [r["steps"] for r in compact["results"]] == [1, 1]
    assert len(json.loads(source.read_text())) == 2


@pytest.mark.parametrize(("failure", "expected"), [
    ("(failed to launch: missing lake)", "unavailable"),
    ("(process group killed: timeout after 60s)", "timed_out"),
])
def test_unavailable_tools_do_not_make_a_complete_zero_score(tmp_path, monkeypatch, capsys, failure, expected):
    from agent import lean, main

    monkeypatch.setenv("PROVER_AUTOMATION", "0")
    monkeypatch.setenv("PROVER_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(lean, "check_file", lambda *a: (False, failure))
    monkeypatch.chdir(tmp_path)
    inputs = tmp_path / "problems.json"
    inputs.write_text(json.dumps([{"id": "t", "difficulty": "easy", "statement": "theorem t : True := by sorry"}]))
    for command, extra, code in [("bench", ["--report", "raw.json", "--validate"], 2), ("leaderboard", ["--run"], 1)]:
        with pytest.raises(SystemExit) as stop:
            main.cli([command, *extra, "--no-model", "--offline", "--problems", str(inputs),
                      "--results", command + "-results.json"])
        out = capsys.readouterr()
        assert stop.value.code == code, out
        assert "score:" not in out.out.lower()
        if command == "bench":
            assert "No score. 1 unjudged" in out.out
    assert not (tmp_path / "leaderboard.json").exists()
    assert not (tmp_path / "leaderboard-results.json").exists()
    for filename in ("raw.json", "bench-results.json"):
        doc = json.loads((tmp_path / filename).read_text())
        assert doc["max_steps"] == 0 and doc["model_calls"] == 0
        assert not doc["complete"] and doc["results"][0]["outcome"] == expected
        assert (doc["score"], doc["refuted"], doc["unresolved"], doc["unjudged"]) == (0, 0, 0, 1)
        assert doc["status"] == "incomplete" and doc["remaining"] == doc["total_tokens"] == 0


@pytest.mark.parametrize(("key", "before", "after"), [
    ("PROVER_AUTOMATION", "1", "0"), ("PROVER_SEARCH", "", "1"),
    ("PROVER_SEARCH_DEPTH", "3", "3,4"), ("PROVER_SEARCH_BUDGET", "1000", "1200"),
])
def test_board_separates_search_conditions(synthetic_run, monkeypatch, key, before, after):
    run, _, _, board, results = synthetic_run
    if key in ("PROVER_SEARCH_DEPTH", "PROVER_SEARCH_BUDGET"):
        monkeypatch.setenv("PROVER_SEARCH", "1")
    monkeypatch.setenv(key, before)
    assert run() == 0
    first = board.read_bytes(), results.read_bytes()
    assert run(lambda rows: monkeypatch.setenv(key, after)) != 0
    assert first == (board.read_bytes(), results.read_bytes())
    assert run() == 0
    saved = json.loads(board.read_text())
    assert len(saved) == 2 and saved[0]["settings"]["search"] != saved[1]["settings"]["search"]


def test_board_handles_unavailable_inputs_without_losing_history(synthetic_run, capsys):
    from agent.cli import leaderboard

    run, args, source, board, results = synthetic_run
    assert run() == 0
    first = board.read_bytes(), results.read_bytes()
    source.unlink()
    capsys.readouterr()
    assert leaderboard._leaderboard_show(args) != 0
    assert "cannot compare" in capsys.readouterr().err.lower()
    assert run() != 0
    assert first == (board.read_bytes(), results.read_bytes())


@pytest.mark.parametrize("change", [
    {"total": 3}, {"score": 0}, {"refuted": 1}, {"unresolved": 2}, {"complete": False},
    {"model_mode": "enabled"}, {"total_tokens": 10}, {"model_calls": 1}, {"total_cost_usd": 0.1},
    {"tiers": {"hard": {"total": 2, "proved": 1}}}, {"tiers": {"easy": {"total": 2, "proved": 2}}},
    {"tiers": {"easy": {"total": 3, "proved": 1}}}, {"tiers": {"easy": {"total": 2, "proved": True}}},
])
def test_inconsistent_history_is_neither_ranked_nor_replaced(synthetic_run, capsys, change):
    from agent.cli import leaderboard

    run, args, _, board, _ = synthetic_run
    assert run() == 0
    prior = json.loads(board.read_text())[0] | change
    board.write_text(json.dumps([prior]))
    capsys.readouterr()
    assert leaderboard._leaderboard_show(args) == 0
    assert "Not ranked" in capsys.readouterr().out
    assert run() == 0
    records = json.loads(board.read_text())
    assert len(records) == 2 and prior in records


@pytest.mark.parametrize("contents", ['[null]', '[{"name":"a","total":2,"score":"one"}]',
                                      '[{"name":"a","total":2,"score":0,"score":1}]'])
def test_malformed_leaderboard_stays_intact(synthetic_run, capsys, contents):
    from agent.cli import leaderboard

    run, args, _, board, _ = synthetic_run
    board.write_text(contents)
    assert leaderboard._leaderboard_show(args) != 0
    assert run() != 0
    assert board.read_text() == contents
