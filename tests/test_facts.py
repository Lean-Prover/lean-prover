"""Facts that a goal needs but does not mention: `agent/facts.py`."""

from __future__ import annotations

import pytest

from agent import calculated, facts
from agent.strategies import Goal


def scripts(goal: str) -> list[str]:
    return [s for family in facts.families(Goal(goal)) for s in family]


def test_the_inverse_of_a_function() -> None:
    (s,) = scripts("σ : ℝ ≃ ℝ\nh₀ : ∀ (x : ℝ), σ.toFun x = 4 * x ^ 3 + 1\n⊢ σ.invFun 33 = 2")
    assert "σ.invFun (σ.toFun x) = x := σ.left_inv" in s
    assert ":= h₀ 2" in s and ":= h₀ 33" in s            # σ 2 = 33 gives the value of the inverse at 33
    (s,) = scripts("e : ℕ ≃ ℕ\nh : e 3 = 5\n⊢ e.symm 5 = 3")
    assert "e.symm (e x) = x := e.symm_apply_apply" in s


def test_bounds_for_constants() -> None:
    first = scripts("f : ℝ → ℝ\nh : ∀ x ≥ 4, f x = √x\nh₁ : ∀ (x : ℝ), 0 ≤ x ∧ x < 4 → f x = 2\n⊢ f π = 2")[0]
    assert "Real.pi_gt_d6" in first and ":= h₁ Real.pi" in first
    assert not first.startswith("casesm")                  # this ∧ belongs to a rule: there is nothing to split
    assert "Real.exp_one_lt_d9" in scripts("⊢ rexp 1 < 3")[0]
    assert "Real.log_two_gt_d9" in scripts("⊢ 0.6 < Real.log 2")[0]
    assert scripts("pint : ℝ\n⊢ pint = pint") == []


def test_remainders_that_are_given() -> None:
    first, second, *_ = scripts("x y : ℤ\nh₀ : x % 19 = 4\nh₁ : y % 19 = 7\n⊢ (x + 1) ^ 2 * (y + 5) ^ 3 % 19 = 13")
    assert first == "simp [pow_succ, Int.mul_emod, Int.add_emod, Int.sub_emod, h₀, h₁]"
    assert "∃ q, x = 19 * q + 4" in second and second.endswith("ring_nf\nomega")
    assert scripts("x : ℤ\nh₀ : x % 19 = 4\n⊢ x < 5") == []


@pytest.mark.parametrize("goal, rest, says", [
    ("n : ℕ\n⊢ (n + 7).gcd (2 * n + 1) ≤ 13", 13, "2 * (n + 7) - 1 * (2 * n + 1) = 13"),
    ("n : ℕ\n⊢ (21 * n + 4).gcd (14 * n + 3) = 1", 1, "3 * (14 * n + 3) - 2 * (21 * n + 4) = 1"),
])
def test_euclid(goal, rest, says) -> None:
    (s,) = scripts(goal)
    assert f"∣ {rest} := by" in s and f"show {says} by omega" in s


def test_a_prime_modulus_is_a_field() -> None:
    assert "ZMod.natCast_eq_natCast_iff'" in scripts("p a : ℕ\nhp : Nat.Prime p\n⊢ a ^ p % p = a % p")[0]
    wilson = scripts("p : ℕ\nhp : Nat.Prime p\n⊢ (p - 1)! % p = p - 1")[0]
    assert "have small : p - 1 < p" in wilson and "ZMod.wilsons_lemma" in wilson
    assert scripts("p a : ℕ\n⊢ a ^ p % p = a % p") == []


def test_a_prime_divides_a_factor() -> None:
    first, *_ = scripts("n : ℤ\np : ℕ\nh₀ : Nat.Prime p\n⊢ ↑p ∣ n ↔ n ^ 2 % ↑p = 0")
    assert first.startswith("simp [← Int.dvd_iff_emod_eq_zero, ") and "(Nat.prime_iff_prime_int.1 h₀).dvd_pow_iff_dvd" in first
    assert scripts("n : ℤ\np : ℕ\nh₀ : Nat.Prime p\n⊢ 2 ≤ p ^ 2") == []


def test_equations_with_few_solutions() -> None:
    (s,) = scripts("x y : ℕ\nh₀ : 0 < x ∧ 0 < y\nh₁ : x * y + (x + y) = 71\nh₂ : x ^ 2 * y + x * y ^ 2 = 880\n⊢ x ^ 2 + y ^ 2 = 146")
    assert "have most_x : x ≤ 71" in s and "interval_cases y" in s
    (s,) = scripts("x y : ℕ\nh : x ^ 2 + y ^ 2 = 25\n⊢ x ≤ 5")
    assert "have most_x : x ≤ 5" in s
    # One equation can say what the other number is.
    (s,) = scripts("a b : ℕ\nh : 63 = a + b\nha : Nat.Prime a\nhb : Nat.Prime b\n⊢ a * b = 122")
    assert "have most_a : a ≤ 63" in s and "obtain rfl : b = 63 - 1 * a := by omega\ninterval_cases a <;>" in s
    # Not over ℤ, not with a minus sign, and not when there is far too much to go through.
    for goal in ("x y : ℤ\nh : x + y = 9\n⊢ x ≤ 9", "x y : ℕ\nh : x - y = 9\n⊢ x ≤ 9", "x y : ℕ\nh : x + y = 90000\n⊢ x ≤ 90000"):
        assert scripts(goal) == []


def test_numbers_that_are_rounded() -> None:
    (s,) = scripts("⊢ ⌈√27⌉ - ⌊√26⌋ = 1")
    assert "⌈(√27 : ℝ)⌉ = 6 := Int.ceil_eq_iff.2" in s and "⌊(√26 : ℝ)⌋ = 5 := Int.floor_eq_iff.2" in s
    s = scripts("h : ⌊2 * Real.pi⌋₊ = n\n⊢ ⌊-Real.pi⌋ + ⌈√25⌉ = 1")[-1]
    assert "= 6 := (Nat.floor_eq_iff (by linarith)).2" in s and "⌊(-Real.pi : ℝ)⌋ = -4" in s and "⌈(√25 : ℝ)⌉ = 5" in s
    assert "at h ⊢" in s
    assert scripts("x : ℝ\n⊢ ⌊x⌋ ≤ x") == []


def test_finite_types_are_computed() -> None:
    assert scripts("x : ZMod 7\nh : x ^ 2 = 2\n⊢ x = 3 ∨ x = 4") == ["decide +revert +kernel"]
    assert scripts("x y : ZMod 31\nh₀ : x = 3⁻¹\nh₁ : y = x⁻¹\n⊢ y = 3")[0] == "subst_vars\ndecide +kernel"
    assert "decide +revert +kernel" not in scripts("a b c : ZMod 101\n⊢ a + b + c = c + b + a")      # a million cases


def calculated_scripts(goal: str, family) -> list[str]:
    return family(Goal(goal))


@pytest.mark.parametrize("goal, script", [
    ("n k : ℤ\nh : n = 2 * k + 1\n⊢ ∃ m, n ^ 2 = 4 * m + 1", "obtain rfl : n = 2 * k + 1 := by linarith\nexact ⟨k ^ 2 + k, by ring⟩"),
    ("n k : ℕ\nh : n = 2 * k + 1\n⊢ Odd (n ^ 2)", "obtain rfl : n = 2 * k + 1 := by linarith\nexact ⟨2 * k ^ 2 + 2 * k, by ring⟩"),
    ("n k m : ℕ\nh : n = k + k\n⊢ Even (n * m)", "obtain rfl : n = 2 * k := by linarith\nexact ⟨k * m, by ring⟩"),
    ("a b d : ℤ\nh : b = a * d\n⊢ a ∣ b ^ 2 - a", "obtain rfl : b = a * d := by linarith\nexact ⟨a * d ^ 2 - 1, by ring⟩"),
    ("x : ℝ\n⊢ ∃ y, 2 * y + x = 3", "exact ⟨-1 / 2 * x + 3 / 2, by ring⟩"),
])
def test_witnesses_found_by_division(goal, script) -> None:
    assert calculated_scripts(goal, calculated._quotients) == [script]


@pytest.mark.parametrize("goal", [
    "n : ℤ\n⊢ ∃ m, n = 2 * m", "a b : ℕ\n⊢ ∃ c, a = b + c", "a b : ℕ\nh : b = a - 1\n⊢ ∃ c, a - b = c", "a b : ℤ\n⊢ a ∣ b", "n : ℕ\n⊢ ∃ p, p > n ∧ p = 2",
])
def test_no_witness(goal) -> None:
    assert calculated_scripts(goal, calculated._quotients) == []


def test_identities_with_sine_cosine_and_roots() -> None:
    (s,) = calculated_scripts("x : ℝ\n⊢ (Real.sin x + Real.cos x) ^ 2 = 1 + 2 * Real.sin x * Real.cos x", calculated._certificates)
    assert s == "linear_combination (1) * Real.sin_sq_add_cos_sq x"
    (s,) = calculated_scripts("x : ℝ\nh : 0 ≤ x\n⊢ (√x + 1) * (√x - 1) = x - 1", calculated._certificates)
    assert s.startswith("linear_combination (1) * Real.sq_sqrt (show (0 : ℝ) ≤ x by")


def test_sets_of_integers() -> None:
    (s,) = calculated_scripts("s : Finset ℤ\nh : ∀ (x : ℤ), x ∈ s ↔ |x + 4| < 9\n⊢ s.card = 17", calculated._integers)
    assert "s = Finset.Icc (-12) 4" in s
    (s,) = calculated_scripts("s : Finset ℤ\nh : ∀ (x : ℤ), x ∈ s ↔ x ^ 2 < 10 ∧ x ≠ 0\n⊢ s.card = 6", calculated._integers)
    assert "Finset.filter (fun x : ℤ => x ^ 2 < 10 ∧ x ≠ 0) (Finset.Icc (-3) 3)" in s
    assert calculated_scripts("s : Finset ℤ\nh : ∀ (x : ℤ), x ∈ s ↔ 0 < x\n⊢ s.card = 6", calculated._integers) == []


def test_the_zeros_of_a_function() -> None:
    (s,) = calculated_scripts("f : ℝ → ℝ\nh₀ : ∀ (x : ℝ), f x = x ^ 2 - 5 * x + 6\nh₁ : Fintype ↑(f ⁻¹' {0})\n⊢ ∑ x ∈ (f ⁻¹' {0}).toFinset, x = 5",
                              calculated._zero_sets)
    assert "(f ⁻¹' {0}).toFinset = {2, 3}" in s and "(y - (2)) * (y - (3)) = 0" in s
