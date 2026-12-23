"""Using a lemma that seems to fit: `agent/citing.py`."""

from __future__ import annotations

import pytest

from agent import citing
from agent.strategies import Goal

SIGNATURES = {
    "Nat.sum_four_squares": "Nat.sum_four_squares (n : ℕ) : ∃ a b c d, a ^ 2 + b ^ 2 + c ^ 2 + d ^ 2 = n",
    "one_add_mul_le_pow": "one_add_mul_le_pow {R : Type u_1} [Ring R] [LinearOrder R] {a : R} (H : -2 ≤ a) (n : ℕ) : 1 + ↑n * a ≤ (1 + a) ^ n",
    "Nat.gcd_mul_right": "Nat.gcd_mul_right (m n k : ℕ) : (m * n).gcd (k * n) = m.gcd k * n",
    "Nat.Prime.sq_add_sq": "Nat.Prime.sq_add_sq {p : ℕ} [Fact (Nat.Prime p)] (hp : p % 4 ≠ 3) : ∃ a b, a ^ 2 + b ^ 2 = p",
    "Nat.sum_range_mul_choose": "Nat.sum_range_mul_choose (n : ℕ) : ∑ i ∈ Finset.range (n + 1), i * n.choose i = n * 2 ^ (n - 1)",
}


def scripts(goal: str, *lemmas: str, exists=lambda _: False) -> list[str]:
    return citing.scripts(Goal(goal), list(lemmas), SIGNATURES, exists)


@pytest.mark.parametrize("signature, given, says", [
    ("t : 1 = 1", [], "1 = 1"),
    ("t {a b : ℕ} (h : a < b) : b > a", [("{", "a", "ℕ"), ("{", "b", "ℕ"), ("(", "h", "a < b")], "b > a"),
    ("t [Ring R] (f : (ℕ → ℕ) → ℕ) : f id = f id", [("[", "", "Ring R"), ("(", "f", "(ℕ → ℕ) → ℕ")], "f id = f id"),
    ("", [], ""),
])
def test_binders(signature, given, says) -> None:
    assert citing.binders(signature) == (given, says)


def test_a_lemma_is_stated_for_the_variables_of_the_goal() -> None:
    first = scripts("n : ℕ\n⊢ ∃ a b c d, n = a ^ 2 + b ^ 2 + c ^ 2 + d ^ 2", "Nat.sum_four_squares")[0]
    assert "have use0 := Nat.sum_four_squares n" in first and "obtain ⟨a, b, c, d, h⟩ := use0" in first
    # In every order, when it is not clear which variable goes where.
    swapped = scripts("a b c : ℕ\n⊢ (a * c).gcd (b * c) = c * a.gcd b", "Nat.gcd_mul_right")[0]
    assert "| have use0 := Nat.gcd_mul_right a c b" in swapped and "have use1 := Nat.gcd_mul_right a c b" in swapped


def test_a_natural_number_is_lifted_to_a_ring_that_has_what_the_lemma_needs() -> None:
    first = scripts("x n : ℕ\n⊢ 1 + n * x ≤ (1 + x) ^ n", "one_add_mul_le_pow")[0]
    assert "one_add_mul_le_pow (a := (x : ℤ))" in first and "linarith" in first


def test_a_prime_becomes_an_instance() -> None:
    first = scripts("p : ℕ\nhp : Nat.Prime p\nh : p % 4 = 1\n⊢ ∃ a b, p = a ^ 2 + b ^ 2", "Nat.Prime.sq_add_sq")[0]
    assert first.startswith("haveI := Fact.mk hp\n") and "(p := p)" in first


def test_sums_over_other_index_sets() -> None:
    found = scripts("n : ℕ\nh₀ : 0 < n\n⊢ ∑ k ∈ Finset.Icc 1 n, k * n.choose k = n * 2 ^ (n - 1)", "Nat.sum_range_mul_choose")
    assert any("Finset.sum_subset" in s for s in found)


def test_a_short_name_that_can_mean_two_lemmas() -> None:
    goal = "a b : ℕ\n⊢ a + b = b + a"
    assert "grind [_root_.add_comm]" in scripts(goal, "add_comm", exists={"Nat.add_comm"}.__contains__)
    assert "_root_" not in "\n".join(scripts(goal, "add_comm"))


def test_nothing_without_lemmas() -> None:
    assert scripts("n : ℕ\n⊢ n = n") == []
