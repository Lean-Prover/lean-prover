from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent import research, sdk
from agent.cli.parser import _build_parser


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def plan(*tasks):
    Path("plan.json").write_text(json.dumps({"tasks": tasks}))
    return Path("plan.json")


def run(*args):
    opts = _build_parser().parse_args(["project", "plan.json", "--workers", "2", *args])
    return research.command(opts)


def read():
    return json.loads(Path("prover-project.json").read_text())["tasks"]


A = {"id": "a", "statement": "theorem a : True"}
B = {"id": "b", "statement": "theorem b : True", "depends_on": ["a"]}


def test_invalid_graphs():
    for tasks in ((A, A), (B,), ({**A, "depends_on": ["b"]}, B), ({"id": "empty"},),
                  ({**A, "statement_sha256": "wrong"},)):
        with pytest.raises(ValueError):
            research.tasks_for(plan(*tasks))


def test_revisions_propagate_and_no_changes_on_plan():
    source = plan(B, A)
    before = research.tasks_for(source)
    assert [t["status"] for t in before] == ["ready", "blocked"]
    plan(B, {**A, "statement": "theorem a : False"})
    after = research.tasks_for(source)
    assert before[1]["revision"] != after[1]["revision"]
    assert run("--plan") == 0 and not Path("prover-project.json").exists()


def test_resume_rechecks_cached_proofs(monkeypatch):
    calls = []

    def call(name, args, **kw):
        calls.append(name)
        return {"ok": True, "result": {"ok": True, "outcome": "verified", "proof": "by trivial"}}

    monkeypatch.setattr(sdk, "call", call)
    plan(B, A)
    assert run() == 0 and calls == ["prove_theorem"] * 2
    assert run("--resume") == 0 and calls[-2:] == ["validate_proof"] * 2
    assert all(t["resumed"] for t in read())
    plan(B, {**A, "hint": "test"})
    assert run("--resume") == 0 and calls[-2:] == ["prove_theorem"] * 2
    assert all(t["stale"] for t in read())


def test_failures_block_dependents(monkeypatch):
    monkeypatch.setattr(sdk, "call", lambda *a, **kw: {"ok": False, "error": "not set up"})
    plan(B, A)
    assert run() == 1
    assert [t["status"] for t in read()] == ["error", "blocked"]
    assert run("--resume", "--skip", "a") == 1
    assert [t["status"] for t in read()] == ["cancelled", "blocked"]


def test_folder_batch_skips_dot_directories():
    Path("Demo").mkdir()
    Path("Demo/A.lean").touch()
    Path("Demo/.lake").mkdir()
    Path("Demo/.lake/Ignore.lean").touch()
    assert [x["id"] for x in research.tasks_for(Path("Demo"))] == ["A.lean"]


def test_splits_separate_projects_and_duplicate_statements():
    Path("lakefile.toml").touch()
    for name in ("A.lean", "B.lean"):
        Path(name).write_text("-- " + name)
    with pytest.raises(ValueError, match="overlap"):
        research.tasks_for(plan({"id": "a", "path": "A.lean", "split": "evaluation"},
                                {"id": "b", "path": "B.lean", "split": "train"}))
    with pytest.raises(ValueError, match="overlap"):
        research.tasks_for(plan({**A, "split": "evaluation"}, {**A, "id": "more", "split": "train"}))


def test_trace_export_requires_explicit_split_and_replay(monkeypatch):
    Path("A.lean").write_text("theorem a : True := by trivial")
    proof = {"name": "a", "finished": True, "rows": [{"goals": ["True"]}, {"goals": [], "line": 1, "code": "trivial"}]}

    def call(name, args, **kw):
        if name == "proof_steps":
            return {"ok": True, "result": {"proofs": [proof]}}
        return {"ok": True, "result": {"ok": True, "replayed": True, "receipt": {"lean": "4", "packages": {}}}}

    monkeypatch.setattr(sdk, "call", call)
    plan({"id": "a", "path": "A.lean"})
    assert run("--export-traces", "private.jsonl") == 0
    assert Path("private.jsonl").read_text() == ""
    plan({"id": "a", "path": "A.lean", "split": "train"})
    assert run("--resume", "--export-traces", "train.jsonl") == 0
    row = json.loads(Path("train.jsonl").read_text())
    assert row["tactic"] == "trivial" and row["goals"] == ["True"] and "path" not in row


def test_folder_import_order_and_revisions():
    Path("Demo").mkdir()
    Path("Demo/Base.lean").write_text("def n := 2")
    Path("Demo/A.lean").write_text("/- hint -/\npublic import Demo.Base\n-- import Demo.A")
    tasks = research.tasks_for(Path("Demo"))
    assert tasks[-1]["depends_on"] == ["Base.lean"]
    Path("Demo/Base.lean").write_text("def n := 3")
    assert research.tasks_for(Path("Demo"))[-1]["revision"] != tasks[-1]["revision"]


def test_paused_then_cancel_one_and_resume(monkeypatch):
    plan(B, A)
    control = Path("control.json")
    options = ["--control", str(control), "--events", "events.jsonl"]
    control.write_text('{"pause":true}')
    assert run(*options) == 1 and all(t["status"] == "paused" for t in read())

    def call(name, args, **kw):
        control.write_text('{"cancel":["a"]}')
        kw["progress"]("attempt 1")
        return {"ok": True, "result": {"outcome": "verified", "pricing_status": "unknown_price",
                                      "cost_usd": None, "model_calls": 1}}

    monkeypatch.setattr(sdk, "call", call)
    control.write_text("{}")
    assert run("--resume", *options) == 1
    assert [t["status"] for t in read()] == ["cancelled", "blocked"]
    assert json.loads(Path("prover-project.json").read_text())["total_cost_usd"] is None
    rows = [json.loads(line) for line in Path("events.jsonl").read_text().splitlines()]
    assert [r["status"] for r in rows] == ["paused", "paused", "running", "progress", "cancelled", "blocked"]
    control.write_text('{"cancel":["not_a_task"]}')
    with pytest.raises(ValueError, match="unknown ID"):
        run("--resume", *options)


def test_resume_rechecks_file_candidate(monkeypatch):
    Path("A.lean").write_text("theorem a : True := by sorry")
    plan({"id": "a", "path": "A.lean"})
    calls = []

    def call(name, args, **kw):
        calls.append(name)
        if name == "fill_gaps":
            return {"ok": True, "result": {"source": "theorem a : True := by trivial"}}
        return {"ok": True, "result": {**args, "ok": True, "check": {"ok": True}}}

    monkeypatch.setattr(sdk, "call", call)
    assert run("--fill") == 0
    assert run("--fill", "--resume") == 0
    assert calls == ["fill_gaps", "review_patch", "review_patch"]
    assert read()[0]["resumed"]


def test_pausing_a_resume_keeps_saved_text_for_fresh_review(monkeypatch):
    plan(A)
    calls = []

    def respond(name, args, **kw):
        calls.append(name)
        return {"ok": True, "result": {"outcome": "verified", "proof": "by trivial", "ok": True}}

    monkeypatch.setattr(sdk, "call", respond)
    assert run() == 0
    Path("control.json").write_text('{"pause":true}')
    assert run("--resume", "--control", "control.json") == 1
    assert "proof" not in read()[0]
    assert run("--resume") == 0
    assert calls == ["prove_theorem", "validate_proof"]


def test_model_fill_requires_explicit_use_and_reports_metering(monkeypatch):
    plan({"id": "a", "path": "A.lean"})
    Path("A.lean").write_text("theorem a : True := by sorry")

    def call(name, args, **kw):
        if name == "fill_gaps":
            assert args["use_model"]
            return {"ok": True, "result": {"model_calls": 2, "cost_usd": None, "tokens": 9,
                                          "pricing_status": "unknown_price"}}
        return {"ok": True, "result": {"ok": False}}

    monkeypatch.setattr(sdk, "call", call)
    monkeypatch.setenv("PROVER_NO_MODEL", "1")
    with pytest.raises(ValueError, match="without --no-model"):
        run("--fill", "--use-model")
    monkeypatch.delenv("PROVER_NO_MODEL")
    assert run("--fill", "--use-model") == 1
    doc = json.loads(Path("prover-project.json").read_text())
    assert (doc["model_calls"], doc["total_tokens"], doc["total_cost_usd"]) == (2, 9, None)


def test_evaluation_suppresses_retrieval_growth_and_resume_per_worker(monkeypatch):
    from agent import retrieval

    monkeypatch.setenv("PROVER_EMBED", "1")
    calls = []

    def call(name, args, **kw):
        calls.append((name, retrieval.enabled()))
        if args["statement"] == A["statement"]:
            assert not retrieval.enabled()
            assert not retrieval.search_lemmas("True", index=[{"signature": "True"}])
            assert not retrieval.search_lemmas_embed("True", embed=pytest.fail)
            assert not retrieval.corpus_append(Path.cwd(), A["statement"], "trivial")
        else:
            assert retrieval.enabled()
        return {"ok": True, "result": {"ok": True, "outcome": "verified", "proof": "by trivial"}}

    monkeypatch.setattr(sdk, "call", call)
    plan({**A, "split": "evaluation"}, {**B, "depends_on": []})
    assert run() == run("--resume") == 0
    assert calls.count(("prove_theorem", False)) == 2
    assert calls.count(("validate_proof", True)) == 1 and retrieval.enabled()
    assert json.loads(Path("prover-project.json").read_text())["evaluation"]["outcomes"] == {"a": "verified"}


def test_decompose_and_require_parent_replay(monkeypatch):
    statement = "theorem joint (n : Nat) : n = n ∧ n + 0 = n ∧ True"
    plan({**A, "statement": statement}, B)
    allow = False

    def call(name, args, **kw):
        if name == "prove_theorem":
            assert args["statement"] != statement
            return {"ok": True, "result": {"outcome": "verified", "proof": args["statement"] + " := by\n  trivial"}}
        assert name == "validate_proof"
        assert args["statement"] == statement and args["lean_code"].count("constructor") == 2
        assert "_part" not in args["lean_code"]
        return {"ok": allow, "result": {"ok": allow}}

    monkeypatch.setattr(sdk, "call", call)
    assert run("--decompose") == 1
    assert not json.loads(Path("prover-project.json").read_text())["complete"]
    assert [t["status"] for t in read()] == ["verified"] * 3 + ["unresolved", "blocked"]
    allow = True
    assert run("--decompose", "--out", "second.json") == 0


@pytest.mark.parametrize("target", ["True → True ∧ False", "True ∨ False ∧ True", "(True ∧ True)",
                                   "True ∧ True := by sorry", "∀ x : Nat, x = x ∧ True"])
def test_decompose_does_not_split_under_binders_or_change_precedence(target):
    assert research._conjuncts({"statement": "theorem test : " + target}) == []


def test_merge_conflict_prevents_complete_status(monkeypatch):
    from agent import queue_review

    Path("A.lean").write_text("theorem a : True := by sorry")
    plan({"id": "a", "path": "A.lean"})
    monkeypatch.setattr(research, "_run", lambda *a: {"status": "verified"})

    def reject(data, *, dependents, allow_unchanged, stop):
        assert dependents and allow_unchanged and not stop()
        raise ValueError("modified importer")

    monkeypatch.setattr(queue_review, "verify", reject)
    assert run("--fill", "--check-merged") == 1
    result = json.loads(Path("prover-project.json").read_text())
    assert not result["complete"] and result["merged"]["error"] == "modified importer"
