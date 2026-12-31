"""`prover disprove`: what it prints has to stand on its own."""

from __future__ import annotations

import subprocess

import pytest

from agent import check, disprove, leantool
from agent.fill import Gap
from tests.lean_project import make_project, needs_lean
from tests.test_check_contract import declaration


@pytest.mark.parametrize(("given", "theorem"), [
    ("n * n < 20", "example : n * n < 20 := by sorry\n"),
    ("(n : ℕ) : n < 5", "example (n : ℕ) : n < 5 := by sorry\n"),
    ("∀ n : ℕ, n < 5", "example : ∀ n : ℕ, n < 5 := by sorry\n"),
    ("theorem t (n : ℕ) : n < 5 := by omega", "theorem t (n : ℕ) : n < 5 := by sorry\n"),
    ("lemma t : 1 = 2 := sorry", "lemma t : 1 = 2 := by sorry\n"),
])
def test_statements_may_be_written_in_several_ways(given: str, theorem: str) -> None:
    assert disprove.as_theorem(given) == theorem


FILE = """\
set_option autoImplicit true

example : n * n < 20 := by sorry

variable (k : Nat)

theorem from_variable : k < 7 := by sorry

theorem both (m : Nat) (h : 2 < m) : m + k < 5 := sorry

theorem inside (p q : Prop) : p ∨ q → q ∧ True := by
  intro h
  constructor
  · sorry
  · trivial

theorem no_name : ∀ _ : Nat, 1 = 2 := by
  intro
  sorry

theorem open_question (f : Nat → Nat) (h : ∀ x, f (f x) = x) : ∃ y, f y > 10 ^ 90 := by sorry
"""


@needs_lean
def test_a_refutation_is_a_complete_example(tmp_path) -> None:
    project = make_project(tmp_path / "demo")
    (project / "Cases.lean").write_text(FILE, encoding="utf-8")
    found = {v.gap.decl: v for v in disprove.disprove_file(project / "Cases.lean")}
    shown = {name: v.lean_proof().splitlines()[0] for name, v in found.items() if v.lean_proof()}
    assert shown["_example"] == "example : ¬ (∀ {n : Nat}, n * n < 20) :="
    assert shown["from_variable"] == "example : ¬ (∀ (k : Nat), k < 7) :="
    assert shown["both"] == "example : ¬ (∀ (k m : Nat), 2 < m → m + k < 5) :="
    assert shown["inside"] == "example : ¬ (∀ (p q : Prop), p ∨ q → q) :="
    assert all(v.text == "unknown" and v.as_dict()["scope"] == "goal" for v in found.values())
    assert found["inside"].as_dict()["candidate"] and not found["inside"].as_dict()["refuted"]
    # Lean takes every one of them as it stands.
    (project / "Printed.lean").write_text("\n\n".join(v.lean_proof() for v in found.values()), encoding="utf-8")
    checked = subprocess.run(["lake", "env", "lean", "Printed.lean"], cwd=project, capture_output=True, text=True,
                             timeout=300, check=False)
    assert checked.returncode == 0, checked.stdout
    # What stays open can still be handed to a model, hypotheses included.
    assert found["open_question"].text == "unknown"
    assert disprove.negation(found["open_question"]) == (
        "theorem prover_negation : ¬ (∀ (f : Nat → Nat), (∀ (x : Nat), f (f x) = x) → ∃ y, f y > 10 ^ 90) := by")


@pytest.mark.parametrize("mode", ["exact", "wrong", "local", "universe", "missing", "two", "private", "renamed"])
def test_only_the_original_elaborated_negation_is_eligible(mode):
    expected = {"text": "not (A → B)", "used": ["here"] if mode == "local" else []}
    positive = declaration(negation=None if mode == "missing" else expected, levels=int(mode == "universe"))
    claim = declaration("other" if mode == "renamed" else "prover_negation",
                        type={"text": "not B", "used": []} if mode == "wrong" else expected, private=mode == "private")
    original, negative = check.Module({"t": positive}, []), check.Module({claim["name"]: claim}, [])
    if mode == "two":
        original.constants["b"] = declaration("b")
    assert disprove.matches_negation(original, negative) == (mode == "exact")


def test_a_goal_is_only_a_hint_even_when_it_can_be_closed():
    gap = Gap(0, 0, 5, 1, True, "t", ["⊢ False"], True, solution="contradiction")
    verdict = disprove.Verdict(gap)
    assert verdict.as_dict()["closed_by"] == "contradiction" and verdict.text == "unknown"
    gap.solution, gap.refutation = None, {"values": [], "lean": "example : ¬ False := by simp"}
    result = verdict.as_dict()
    assert not result["refuted"] and result["candidate"] and result["proof"] is None
    assert result["scope"] == "goal" and not disprove.is_refuted("False", gap.refutation)


@pytest.mark.parametrize("mode", ["exact", "mismatch", "no_checker", "silent", "rejected", "axiom", "moved"])
def test_refutation_reuses_the_checker_and_binds_both_sources(tmp_path, monkeypatch, mode, capsys):
    """Scripted module inspection and kernel process. This tests decisions only."""
    from agent.check import PIN

    (tmp_path / "lean-toolchain").write_text(PIN)
    (tmp_path / "lean").write_text("scripted Lean")
    project = leantool.Project(tmp_path, {}, str(tmp_path / "lean"))
    monkeypatch.setattr(leantool, "open_project", lambda _: project)
    calls = []

    def compile_file(_project, source, _setup, module, folder, _timeout):
        (folder / (module + ".olean")).write_bytes(source.read_bytes())
        return leantool.Compiled(True, [])

    def inspect(_project, request, folder, timeout, extra_path):
        expected = {"text": "not False", "used": []}
        if request["negate"]:
            entry = declaration(negation=expected, hole=True, axioms=["sorryAx"])
        else:
            entry = declaration("prover_negation", type={"text": "not True", "used": []} if mode == "mismatch" else expected,
                                axioms=["unreviewed"] if mode == "axiom" else [])
        return {"constants": [entry], "axioms": entry["axioms"]}

    def run(_project, args, timeout, extra_path=None):
        if args == ["--version"]:
            return 0, "Lean (version 4.33.0, scripted)", ""
        calls.append(args)
        if mode == "moved":
            (tmp_path / "lean-toolchain").write_text("changed")
        if mode == "silent":
            return 0, "", ""
        error = "leanchecker found a problem in ProverTarget\n" if mode == "rejected" else ""
        return int(mode == "rejected"), "replaying ProverTarget\n", error

    if mode != "no_checker":
        checker = tmp_path / "leanchecker"
        checker.write_text("scripted process")
        checker.chmod(0o700)
    monkeypatch.setattr(leantool, "compile_file", compile_file)
    monkeypatch.setattr(leantool, "call", inspect)
    monkeypatch.setattr(leantool.Project, "run", run)
    monkeypatch.delenv("PROVER_COMPARATOR", raising=False)
    proposal = {"statement": "False", "proof": "by simp", "values": []}
    if mode == "moved":
        with pytest.raises(leantool.LeanToolError, match="changed"):
            disprove.replay(tmp_path, "False", proposal, "")
        return
    result = disprove.replay(tmp_path, "False", proposal, "")
    assert bool(calls) == (mode in {"exact", "rejected", "silent"})
    if mode != "exact":
        assert result is None
        return
    assert disprove.is_refuted("False", result)
    assert not disprove.is_refuted("True", result)
    from agent import acp, loop, main, mcp
    from agent.prover_loop import Result

    run = Result(statement="False", proved=False, steps=0, seconds=0.1, refutation=result)
    assert mcp.proof_outcome(run) == "refuted"
    assert mcp._result_json(run, "True")["outcome"] == "unresolved"
    monkeypatch.setattr(main, "prove", lambda *a, **k: run)
    monkeypatch.setattr("agent.cli.prove._warn_model_mismatch", lambda: None)
    args = main._build_parser().parse_args(["prove", "False"])
    assert args.fn(args) == 1
    output = capsys.readouterr().out
    assert "Refuted by kernel replay" in output and result["lean"] in output
    chunks = []
    monkeypatch.setattr(loop, "prove", lambda *a, **k: run)
    monkeypatch.setattr(acp, "_agent_chunk", lambda sid, mid, text: chunks.append(text))
    assert acp._handle_prompt("session", "False", {}) == "end_turn"
    assert chunks[-1] == "REFUTED\n\n" + result["lean"]
    from agent.cli import bench

    statement = "theorem t : False"
    receipt = disprove.replay(tmp_path, statement, proposal, bench.HEADER)
    task = {"id": "t", "difficulty": "easy", "statement": statement}
    row = {**task, "statement_hash": bench.statement_hash(statement), "statement_sha256": bench.digest(statement),
           "tokens": 0, "proved": False, "verified": False, "outcome": "refuted",
           "refutation_check": receipt, "false": "untrusted witness"}
    before = len(calls)
    saved = bench._resume_row(row, task, tmp_path)
    assert saved["false"] == "verified negation" and len(calls) == before + 1
    shown = bench._public_row(saved)
    assert not shown["proved"] and shown["outcome"] == "refuted"
    assert shown["refutation"]["check"]["replayed"] and "receipt" not in shown["refutation"]["check"]
    changed = {**row, "refutation_check": {**receipt, "original": "True"}}
    assert bench._public_row(changed)["outcome"] == "unaudited"
    with pytest.raises(ValueError, match="negation receipt"):
        bench._resume_row(changed, task, tmp_path)
    checker.unlink()
    with pytest.raises(ValueError, match="did not replay"):
        bench._resume_row(row, task, tmp_path)
    for field in ("lean", "original", "negation_spec"):
        assert not disprove.is_refuted("False", {**result, field: result[field] + " "})
    for key, value in (("replayed", False), ("targets", ["different"]), ("partial", True)):
        assert not disprove.is_refuted("False", {**result, "check": {**result["check"], key: value}})


@needs_lean
def test_kernel_refutation_of_the_whole_statement_only(tmp_path, monkeypatch):
    project = make_project(tmp_path / "demo")
    monkeypatch.setattr(leantool, "bundled_root", lambda: project)
    monkeypatch.setattr(disprove, "HEADER", "open Nat\n\n")
    statement = "theorem t (n : Nat) : n < 5 := by"
    item = disprove.disprove_statement(statement).as_dict()
    assert item["verdict"] == "false" and item["scope"] == "theorem"
    assert disprove.is_refuted(statement, item["evidence"])
    assert disprove.replay(project, "True", {"statement": "False", "proof": "by simp"}, "") is None
