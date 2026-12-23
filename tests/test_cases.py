"""Equations that leave a few cases: `agent/cases.py`."""

from __future__ import annotations

import pytest

from agent import cases
from agent.strategies import Goal


def scripts(goal: str) -> list[str]:
    return [s for family in cases.families(Goal(goal)) for s in family]


def derived(goal: str) -> str:
    return "\n".join(cases.derived(Goal(goal)))


def test_a_product_that_is_known() -> None:
    (s,) = scripts("x y : ℤ\nh₀ : 0 < y\nh₁ : y < x\nh₂ : x + y + x * y = 80\n⊢ x = 26")
    assert "(x + 1) ∣ (81 : ℤ) := ⟨y + 1, by linear_combination (-1) * zero⟩" in s
    assert "Nat.divisors 81 = {1, 3, 9, 27, 81}" in s
    assert "x = 26" in s and "x = -28" in s and "obtain rfl : y = 2 := by omega" in s
    # Natural numbers are not negative, so there are half as many cases, and they need casts.
    (s,) = scripts("a b : ℕ\nh : 2 * a * b + a = 21\n⊢ b ≤ 10")
    assert "have only : a = 1 ∨ a = 3 ∨ a = 7 ∨ a = 21 := by omega" in s and "(2 * (a : ℤ)) ∣ (42 : ℤ)" in s


@pytest.mark.parametrize("fact", [
    "a * b = b + a * b",             # not a product with a known value
    "a * (b - 3) = 450",             # `-` stops at 0
    "a * b * b = 12", "a * b = 0", "a * b = 30030000", "a + b = 12", "a * b < 12",
])
def test_no_known_product(fact) -> None:
    assert scripts(f"a b : ℕ\nh : {fact}\n⊢ a < 100") == []


def test_unknown_exponents_are_small() -> None:
    (s,) = scripts("x y : ℕ\nh : 2 ^ x * 3 ^ y = 1296\n⊢ x + y = 8")
    assert "have most_x : x ≤ 10" in s and "2 ^ 11 ≤ 2 ^ x" in s and "have most_y : y ≤ 6" in s
    assert "interval_cases y <;> interval_cases x" in s
    assert scripts("x y : ℕ\nh : 2 ^ x - 3 ^ y = 5\n⊢ x = 3") == []          # both may be large
    assert scripts("x y : ℕ\nh : 2 ^ x = 3 ^ y\n⊢ x = 0") == []


def test_two_roots_of_one_polynomial() -> None:
    s = derived("m n : ℕ\nk : ℝ\nh₀ : Nat.Prime m\nh₁ : ↑m ^ 2 - 12 * ↑m + k = 0\nh₂ : ↑n ^ 2 - 12 * ↑n + k = 0\nh₃ : m ≠ n\n⊢ k = 35")
    assert "mul_eq_zero.1 key).resolve_left (sub_ne_zero.2" in s
    assert "have whole0 : 12 = m + n" in s or "have whole0 : m + n = 12" in s
    s = derived("a b : ℝ\nh₁ : a ^ 2 - 5 * a = 3\nh₂ : b ^ 2 - 5 * b = 3\nh₃ : a ≠ b\n⊢ a + b = 5")
    assert "a + b - 5 = 0" in s and "whole" not in s
    assert "two0" not in derived("a b : ℝ\nh₁ : a ^ 2 - 5 * a = 3\nh₂ : b ^ 2 - 4 * b = 3\nh₃ : a ≠ b\n⊢ a + b = 5")


def test_variables_whose_value_is_determined() -> None:
    s = derived("x y : ℝ\nh₀ : 0 < x ∧ 0 < y\nh₁ : y ^ 3 = 1\nh₂ : 6 * x ^ 2 = 2 * (6 * y ^ 2)\n⊢ x ^ 3 = 2 * √2")
    assert "have is_y : y = 1" in s and "have is_x : x = √2" in s        # y is needed to find x
    assert "is_x : x = -√5" in derived("x : ℝ\nh₀ : x < 0\nh₁ : x ^ 2 = 5\n⊢ x ^ 3 < 0")
    # x² = 4 has two solutions, and only an inequality can tell which one it is.
    assert "is_x : x = 2" in derived("x : ℝ\nh₀ : 1 < x\nh₁ : x ^ 2 = 4\n⊢ x ^ 3 = 8")
    assert derived("x : ℝ\nh₁ : x ^ 2 = 4\n⊢ x ^ 4 = 16") == ""
    assert derived("x : ℝ\nh₁ : x ^ 2 = 5\n⊢ x ^ 4 = 25") == ""


def test_other_facts() -> None:
    assert "0 < Real.sin x := Real.sin_pos_of_pos_of_lt_pi" in derived("x : ℝ\nh : 0 < x ∧ x < Real.pi\n⊢ 0 < x * Real.sin x")
    assert derived("x : ℝ\nh : 0 < x\n⊢ 0 < x * Real.sin x") == ""
    s = derived("f : ℂ → ℂ\nh : ∀ (x : ℂ), f (x / 3) = x ^ 2 + x + 1\n⊢ f 1 = 13")
    assert "have rule_f : ∀ x : ℂ, f x = 9 * x ^ 2 + 3 * x + 1" in s and "h (3 * x)" in s
    assert derived("f : ℝ → ℝ\nh : ∀ (x : ℝ), f x = x + 1\nh₂ : ∀ (x : ℝ), f (2 * x) = 2 * x + 1\n⊢ f 1 = 2") == ""


def test_no_solution_modulo_a_small_number() -> None:
    (s,) = scripts("k m : ℕ\nh : 4 * k + 2 = m ^ 2\n⊢ False")
    assert "∃ q r, r < 4 ∧ m = 4 * q + r" in s and s.endswith("interval_cases r0 <;> (try ring_nf at key) <;> omega")
    (s,) = scripts("x y z : ℤ\nh : x ^ 2 + y ^ 2 = 4 * z + 3\n⊢ x = 1")
    assert s.startswith("exfalso") and "0 ≤ r ∧ r < 4 ∧ y = 4 * q + r" in s
    assert scripts("x y z : ℤ\nh : x ^ 2 + y ^ 2 = 4 * z + 1\n⊢ x = 1") == []           # 0 + 1 = 1
    assert scripts("x y z : ℤ\nh : x ^ 2 + y ^ 2 = z + 3\n⊢ x = 1") == []               # z can be anything
