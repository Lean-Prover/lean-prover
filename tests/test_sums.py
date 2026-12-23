"""Closed forms of sums and products: `agent/sums.py`."""

from __future__ import annotations

from fractions import Fraction

import pytest

from agent import sums
from agent.strategies import Goal


def formula(results: list) -> str | None:
    found = sums.fit([Fraction(r) for r in results])
    if found is None:
        return None
    above, below = found
    return sums.show(above, "n", "ℚ") + (f" / ({sums.show(below, 'n', 'ℚ')})" if below else "")


@pytest.mark.parametrize("value, expected", [
    (lambda n: n, "(n : ℚ)"), (lambda n: n * n - 3, "(n : ℚ) ^ 2 + (-3)"), (lambda n: 2**n - 1, "(-1) + 2 ^ n"),
    (lambda n: Fraction(n * (n + 1), 2), "(1 / 2) * (n : ℚ) ^ 2 + (1 / 2) * (n : ℚ)"),
    (lambda n: Fraction(n, n + 1), "(n : ℚ) / ((n : ℚ) + 1)"), (lambda n: 7, "(7)"), (lambda n: 0, "0"),
    (lambda n: (n - 2) * 3**n + 1, None), (lambda n: n**n, None),
])
def test_a_formula_from_the_first_results(value, expected) -> None:
    shown = formula([value(n) for n in range(sums.POINTS)])
    if expected is None and shown is not None:              # found, but then it has to be right
        text = shown.replace("(n : ℚ)", "n").replace("^", "**")
        assert all(eval(text, {"n": Fraction(n)}) == value(n) for n in range(20))
    else:
        assert shown == expected


def test_what_belongs_to_a_sum() -> None:
    two = sums.find("(∑ i ∈ range (n + 1), i) ^ 2 = ∑ i ∈ range (n + 1), i ^ 3")
    assert [(b.body, b.end) for b in two] == [("i", "(n + 1)"), ("i ^ 3", "(n + 1)")]
    (one,) = sums.find("∏ k ∈ Finset.Icc 1 501, (4 * ↑k + 4) / (4 * ↑k) = 502")
    assert (one.sign, one.first, one.end, one.body) == ("∏", 1, "501", "(4 * ↑k + 4) / (4 * ↑k)")
    assert one.results()[:4] == [1, 2, 3, 4]
    assert sums.find("∑ x ∈ S, x = 3") == [] and sums.find("∑ k ∈ Ico 1 n, k = 3") == []


def test_exponents_are_not_cast() -> None:
    (s, *_) = sums.scripts(Goal("⊢ ∑ k ∈ range 10, (1 / 2) ^ (k + 1) * ↑k = 1013 / 1024"))
    assert "(1 / 2) ^ (k + 1) * (k : ℝ)" in s


def test_natural_numbers_go_through_a_field() -> None:
    (s,) = sums.scripts(Goal("n : ℕ\n⊢ (∑ i ∈ range (n + 1), i) ^ 2 = ∑ i ∈ range (n + 1), i ^ 3"))
    assert "∀ m : ℕ, (∑ i ∈ Finset.range m, (i : ℚ)) = " in s and "\nqify\n" in s and "rw [key0, key1]" in s
    (s,) = sums.scripts(Goal("n : ℕ\n⊢ ∑ i ∈ range n, i = n * (n - 1) / 2"))
    assert "rcases n with _ | n" in s
    # `2 * k - 1` is 0 for k = 0, so the formula for real subtraction would be wrong.
    assert sums.scripts(Goal("n : ℕ\n⊢ ∑ k ∈ range n, (2 * k - 1) = n ^ 2")) == []


def test_nothing_for_sums_without_a_pattern() -> None:
    assert sums.scripts(Goal("a : ℕ → ℝ\n⊢ ∑ k ∈ range 10, a k = 3")) == []
    assert sums.scripts(Goal("⊢ ∑ k ∈ Finset.Icc 1 10, 1 / (k : ℝ) < 3")) == []


def test_sums_in_hypotheses_are_numbers() -> None:
    (s,) = sums.known(Goal("x : ℕ\nh₀ : 1 ≤ x ∧ x ≤ 100\nh₁ : 77 ∣ ∑ k ∈ range 101, k - x\n⊢ x = 45"))
    assert "have sum0 : (∑ k ∈ range 101, k) = 5050 := by first | rfl" in s and "simp only [sum0] at *" in s
    for fact in ("x = ∑ k ∈ range n, k", "x = ∑ k ∈ range 10, (n + k)", "x = ∑ k ∈ range 10, (7 - k)", "x = ∑ k ∈ range 10 ^ 9, k"):
        assert sums.known(Goal(f"x n : ℕ\nh : {fact}\n⊢ x = 45")) == [], fact
