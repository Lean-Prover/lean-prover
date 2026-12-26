"""`prover steps`: what is left to prove after every line of a proof."""

from __future__ import annotations

import json

import pytest

from agent import main, steps
from tests.lean_project import make_project, needs_lean

FILE = """\
theorem two_facts (a b : Int) (h : a + b = 0) (unused : a ≤ 7) :
    a = -b ∧ a * a = b * b := by
  have key : a = -b := by
    omega
  constructor
  · exact key
  · rw [key]; exact Int.neg_mul_neg b b

theorem broken (p q : Prop) (hp : p) : p ∧ q := by
  constructor
  · exact hp
  · assumption

theorem open' (p : Prop) : p := by
  sorry

theorem term (p : Prop) (hp : p) : p := hp

example (é : Nat) : é = é ∧ é = é := by
  refine ⟨rfl, ?_⟩
"""

TWO_FACTS = """\
theorem two_facts (a b : Int) (h : a + b = 0) (unused : a ≤ 7) :
    a = -b ∧ a * a = b * b := by
      | a b : Int
      | h : a + b = 0
      | unused : a ≤ 7
      | ⊢ a = -b ∧ a * a = b * b
  have key : a = -b := by
      | ⊢ a = -b
    omega
      | key : a = -b
      | ⊢ a = -b ∧ a * a = b * b
  constructor
      | case left
      | ⊢ a = -b
      | then: ⊢ a * a = b * b
  · exact key
      | case right
      | ⊢ a * a = b * b
  · rw [key]; exact Int.neg_mul_neg b b
      | no goals"""


def test_news_are_what_changed() -> None:
    before = ["n : Nat\nh : n < 3 ∧\n    n > 1\n⊢ n = 2"]
    assert steps.news([], before) == ["n : Nat", "h : n < 3 ∧\n    n > 1", "⊢ n = 2"]
    assert steps.news(before, ["n : Nat\nh : n < 3 ∧\n    n > 1\nk : n ≤ 2\n⊢ n = 2", "⊢ True"]) == [
        "k : n ≤ 2", "⊢ n = 2", "then: ⊢ True"]
    assert steps.news(before, []) == ["no goals"]


@pytest.fixture(scope="module")
def file(tmp_path_factory):
    path = make_project(tmp_path_factory.mktemp("steps") / "demo") / "Watch.lean"
    path.write_text(FILE, encoding="utf-8")
    return path


def _run(*argv: str) -> int:
    with pytest.raises(SystemExit) as done:
        main.cli(["steps", *argv])
    return done.value.code


@needs_lean
def test_every_proof_of_a_file(file) -> None:
    proofs = {p.name: p for p in steps.steps_of_file(file)}
    assert {name: (p.line, p.finished) for name, p in proofs.items()} == {
        "two_facts": (1, True), "broken": (9, False), "open'": (14, False), "example": (19, False)}
    assert steps.render(proofs["two_facts"]) == TWO_FACTS
    last = proofs["broken"].rows[-1]
    assert (last.line, last.code, last.goals) == (12, "  · assumption", []) and "assumption" in last.errors[0]
    assert "no goals" not in steps.render(proofs["broken"])
    assert steps.render(proofs["open'"]).endswith("a step is `sorry`.")
    assert proofs["example"].rows[-1].goals == ["é : Nat\n⊢ é = é"]


@needs_lean
def test_the_command(file, tmp_path, capsys) -> None:
    assert _run(f"{file}:two_facts") == 0
    assert capsys.readouterr().out == TWO_FACTS + "\n"
    assert _run(f"{file}:12", "--json") == 1                         # not finished
    answer = json.loads(capsys.readouterr().out)
    assert [p["name"] for p in answer] == ["broken"] and answer[0]["finished"] is False
    assert _run(f"{file}:term") == 2
    assert "no proof written with tactics for term in " in capsys.readouterr().err
    broken = file.with_name("Broken.lean")
    broken.write_text("theorem t : missing := by simp\n", encoding="utf-8")
    assert _run(str(broken)) == 1
    assert capsys.readouterr().out.startswith("theorem t : missing := by simp\n      ! Unknown identifier `missing`\n")
    broken.write_text("theorem t : := 1\n", encoding="utf-8")
    assert _run(str(broken)) == 2
    assert "The file has an error at line 1: unexpected token" in capsys.readouterr().err


@needs_lean
def test_a_proof_that_is_in_no_file(file, monkeypatch) -> None:
    monkeypatch.setenv("PROVER_LEAN_DIR", str(file.parent))
    [proof] = steps.steps_of_text(FILE.split("\n\n")[0])
    assert steps.render(proof) == TWO_FACTS and proof.finished
    with pytest.raises(steps.leantool.LeanToolError, match="no proof written with tactics here"):
        steps.steps_of_text("theorem t : True := trivial")


def test_inline_proof_keeps_its_initial_goal_and_tactic():
    text = "theorem α_test : True := by trivial"
    stop = len(text.encode())
    data = {"decl": "α_test", "start": 0, "stop": stop, "left": [],
            "steps": [{"start": stop - 7, "stop": stop, "goals": ["⊢ True"]}]}
    proof = steps._proof(text, data, [])
    assert proof.finished and len(proof.rows) == 2
    assert proof.rows[0].goals == ["⊢ True"] and proof.rows[1].code == "trivial"
    assert proof.rows[0].line == proof.rows[1].line == 1


@needs_lean
def test_tactic_premises_include_local_and_implicit_uses(file):
    path = file.with_name("Links.lean")
    path.write_text("theorem z₁ (n : Nat) : 0 + n = n := by exact Nat.zero_add n\n"
                    "theorem z₂ (n : Nat) : 0 + n = n := by\n  exact z₁ n\n"
                    "theorem z₃ (n : Nat) : 0 + n = n := by\n  simp\n")
    direct, local, implicit = steps.steps_of_file(path)
    assert not direct.rows[0].premises
    [zero] = direct.rows[-1].premises
    assert zero["name"] == "Nat.zero_add" and zero["module"].startswith("Init.") and zero["line"] > 0
    assert local.rows[-1].premises == [{"name": "z₁", "line": 1, "kind": "theorem", "module": None}]
    assert zero in implicit.rows[-1].premises
    assert len({p["name"] for p in implicit.rows[-1].premises}) == len(implicit.rows[-1].premises)
