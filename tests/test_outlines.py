"""Taking goals apart: `agent/outlines.py`."""

from __future__ import annotations

import pytest

from agent.outlines import cut, outlines


@pytest.mark.parametrize("text, sign, parts", [
    ("a ∧ b ∧ c", " ∧ ", ["a", "b", "c"]), ("(a ∧ b) ∨ c", " ∧ ", ["(a ∧ b) ∨ c"]), ("∃ x, p x ∧ q x", " ∧ ", ["∃ x, p x ∧ q x"]),
    ("a ∧ ∃ x, p x ∧ q x", " ∧ ", ["a", "∃ x, p x ∧ q x"]), ("{x | a ∧ b} = s", " = ", ["{x | a ∧ b}", "s"]),
])
def test_cut(text, sign, parts) -> None:
    assert cut(text, sign) == parts


@pytest.mark.parametrize("goal, first", [
    ("x : ℝ\n⊢ x ^ 2 = 4 ↔ x = 2 ∨ x = -2", "constructor\n· intro h\n  sorry\n· intro h\n  sorry"),
    ("a b : ℕ\n⊢ a ≤ a + b ∧ 0 ≤ b", "refine ⟨?_, ?_⟩\n· sorry\n· sorry"),
    ("a b : ℕ\nh : a = 1 ∧ b = 2\n⊢ a < b ∧ b < 3", "casesm* _ ∧ _\nrefine ⟨?_, ?_⟩\n· sorry\n· sorry"),
    ("⊢ ∀ (n : ℕ), 0 < n → 0 < n ∧ n ≠ 0", "intro n h\nrefine ⟨?_, ?_⟩\n· sorry\n· sorry"),
    ("⊢ IsLeast {n | 0 < n} 1", "constructor\n· sorry\n· intro x hx\n  sorry"),
    ("x : ℝ\nh : x = 1 ∨ x = 2\n⊢ x ≤ 2", "rcases h with h | h\n· sorry\n· sorry"),
    ("⊢ ¬∃ n, n = n + 1", "rintro ⟨n, h⟩\nsorry"),
    ("n : ℕ\nh : 3 ∣ n\n⊢ ¬n = 4", "obtain ⟨c, h'⟩ := h\nsorry"),
])
def test_the_natural_first_step(goal, first) -> None:
    assert outlines(goal)[0] == first


def test_names_that_are_taken_are_not_used_again() -> None:
    assert "intro h'" in outlines("h : 1 = 1\nx : ℝ\n⊢ x = 0 ↔ x ^ 2 = 0")[0]


def test_inductions() -> None:
    (plain,) = outlines("n : ℕ\n⊢ n < 2 ^ n")
    assert plain == "induction n with\n| zero =>\n    sorry\n| succ n ih =>\n    try simp only [pow_succ] at *\n    sorry"
    (later,) = outlines("n : ℕ\nh : 4 < n\n⊢ n ^ 2 < 2 ^ n")
    assert later.startswith("have start : 5 ≤ n := h\nclear h\ninduction n, start using Nat.le_induction with\n| base =>")
    # With other facts about n, an induction would need more thought.
    assert outlines("n : ℕ\nh : 4 < n\nodd : n % 2 = 1\n⊢ n ^ 2 < 2 ^ n") == []
    assert outlines("n m : ℕ\n⊢ n + m = m + n") == []


def test_a_goal_is_made_easier_first() -> None:
    goal = "m n : ℕ\nk : ℝ\nf : ℝ → ℝ\nh₂ : ∀ (x : ℝ), f x = x ^ 2 - 12 * x + k\nh₃ : f ↑m = 0\nh₄ : f ↑n = 0\n⊢ k = 35"
    assert outlines(goal)[0] == "simp only [h₂] at h₃ h₄\ntry clear h₂ f\nsorry"
    goal = "f : ℕ → ℕ → ℕ\nh : ∀ (x y : ℕ), f x y = x + y\n⊢ f 1 2 = 3"
    assert outlines(goal)[0] == "simp only [h] at ⊢\ntry clear h f\nsorry"
    # A recursion is not a formula, and a rule with a condition does not always apply.
    assert outlines("f : ℕ → ℕ\nh : ∀ (x : ℕ), f x = f (x - 1) + 1\n⊢ f 1 = 3") == []
    assert outlines("f : ℕ → ℕ\nh : ∀ x > 1, f x = x + 1\n⊢ f 1 = 3") == []


@pytest.mark.parametrize("fact, pattern", [
    ("∃ x, 2 * x ^ 2 + c ≤ 0", "⟨x, h'⟩"), ("∃ x > 0, x < c", "⟨x, hx, h'⟩"), ("∃ x y, x * y = c", "⟨x, y, h'⟩"),
    ("∃ (x : ℝ) (n : ℕ), x ^ n = c", "⟨x, n, h'⟩"), ("∃ x, ∃ y ∈ S, x < y", "⟨x, y, hy, h'⟩"), ("∃ c, c = 1", "⟨c', h'⟩"),
])
def test_what_exists_gets_a_name(fact, pattern) -> None:
    assert outlines(f"c : ℝ\nh : {fact}\n⊢ c ≤ 2")[0] == f"obtain {pattern} := h\nsorry"


def test_denominators() -> None:
    assert outlines("t : ℝ\nht : 0 < t\n⊢ 4 ≤ (t ^ 2 + 4) / t") == ["field_simp\nsorry"]
    assert outlines("t : ℝ\n⊢ t / 2 ≤ t ^ 2 + 1") == []                 # nothing to clear
