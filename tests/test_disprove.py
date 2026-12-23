"""`prover disprove`: what it prints has to stand on its own."""

from __future__ import annotations

import subprocess

import pytest

from agent import disprove
from tests.lean_project import make_project, needs_lean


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
    # Lean takes every one of them as it stands.
    (project / "Printed.lean").write_text("\n\n".join(v.lean_proof() for v in found.values()), encoding="utf-8")
    checked = subprocess.run(["lake", "env", "lean", "Printed.lean"], cwd=project, capture_output=True, text=True,
                             timeout=300, check=False)
    assert checked.returncode == 0, checked.stdout
    # What stays open can still be handed to a model, hypotheses included.
    assert found["open_question"].text == "unknown"
    assert disprove.negation(found["open_question"]) == (
        "theorem prover_negation : ¬ (∀ (f : Nat → Nat), (∀ (x : Nat), f (f x) = x) → ∃ y, f y > 10 ^ 90) := by")
