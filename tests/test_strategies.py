"""Short proofs made from the shape of a goal: `agent/strategies.py`.

That they really close goals is measured on the benchmark sets; here we check
that the right kinds of attempts are made, and that they are valid Lean.
"""

from __future__ import annotations

import re

import pytest

from agent import fill, leantool
from agent.strategies import Goal, introduce, scripts
from tests.lean_project import make_project, needs_lean

SUM = "n : ℕ\n⊢ ∑ i ∈ Finset.range (n + 1), i = n * (n + 1) / 2"


def some(goal: str, *parts: str, **options) -> bool:
    """Is there an attempt with all these parts?"""
    return any(all(p in s for p in parts) for s in scripts(goal, **options))


def test_goal_is_read_as_lean_prints_it() -> None:
    goal = Goal("a b : ℕ\nx : ℝ\nf : ℝ → ℝ\nhx : 0 < x ∧\n    x < 1\ninst✝ : Foo\n⊢ a + b =\n  b + a")
    assert goal.variables == {"a": "Nat", "b": "Nat", "x": "ℝ"}
    assert goal.facts == {"f": "ℝ → ℝ", "hx": "0 < x ∧ x < 1"}
    assert goal.target == "a + b = b + a"
    assert goal.parts[-2:] == ["0 < x", "x < 1"] and goal.split
    assert goal.used("Nat") == ["a", "b"] and goal.used("ℝ") == []


def test_names_inside_other_names_are_not_variables() -> None:
    assert Goal("n : ℕ\n⊢ fun_n n' = x.n").used("Nat") == []
    assert Goal("n : ℕ\n⊢ f n = 2").used("Nat") == ["n"]


@pytest.mark.parametrize("goal, parts", [
    (SUM, ["induction n with", "Finset.sum_range_succ"]),
    ("n : ℕ\nh : 4 ≤ n\n⊢ n ^ 2 ≤ 2 ^ n", ["Nat.le_induction", "pow_succ"]),
    ("x n : ℕ\n⊢ 1 + n * x ≤ (1 + x) ^ n", ["Nat.mul_le_mul_right (1 + x) ih"]),
    ("n : ℤ\n⊢ 3 ∣ n ^ 3 - n", ["n % 3 = 0 ∨ n % 3 = 1 ∨ n % 3 = 2", "Int.sub_emod"]),
    ("a : ℤ\n⊢ a ^ 2 % 4 = 0 ∨ a ^ 2 % 4 = 1", ["a % 4 = 3"]),
    ("a b : ℝ\n⊢ 2 * a * b ≤ a ^ 2 + b ^ 2", ["nlinarith", "sq_nonneg (a - b)"]),
    ("a b : ℝ\nh : 0 < a ∧ 0 < b\n⊢ 0 < a * b + 1", ["casesm*", "mul_pos ‹0 < a› ‹0 < b›"]),
    ("x : ℝ\nh : 0 ≤ x\n⊢ √x * √x = x", ["Real.sq_sqrt"]),
    ("x y : ℝ\nh : |x + y| = 2\n⊢ x + y ≤ 2", ["abs_cases (x + y)"]),
    ("a : ℕ\nh : a ≤ 9\nk : a * a = 49\n⊢ a = 7", ["interval_cases a"]),
    ("f : ℝ → ℝ\nh : ∀ (x : ℝ), f x = 2 * x + 1\n⊢ f 3 = 7", ["norm_num [h]"]),
    ("f : ℝ → ℝ\na : ℝ\nh : ∀ (x : ℝ), f x = a * x\nk : f 5 = 10\n⊢ a = 2", ["h 5", "linarith"]),
    ("⊢ IsLeast {a | 0 < a ∧ a % 3 = 0} 3", ["constructor", "omega"]),
    ("p q : Prop\nh : p\nk : q\n⊢ p ∧ q", ["constructor <;>"]),
    ("⊢ ∀ (x : ℝ), 0 ≤ x ^ 2", ["intro x\n", "positivity"]),
    ("⊢ ∀ x > 0, 0 < x ^ 2 + x", ["intro x hx", "positivity"]),
    ("n : ℕ\nh : 7 ∣ 2 ^ n - 1\n⊢ 3 ∣ n", ["2 ^ n % 7 = 2 ^ (n % 3) % 7", "interval_cases e0 : n % 3"]),
    ("a b : ℕ\nh : 5 / 8 * ↑b = 2 / 3 * ↑a + 7\n⊢ a = 42", ["(a : ℚ) = 42", "exact_mod_cast"]),
    ("⊢ ∃ (n : ℕ), n ^ 2 = 49", ["exact ⟨7, by"]),
    # calculated, not guessed
    ("a c : ℝ\n⊢ 2 * a * (2 + c) ≤ a ^ 2 + c ^ 2 + 4 * (1 + c)", ["nlinarith [sq_nonneg (a - c - 2)]"]),
    ("a b c : ℝ\nh : a ^ 2 + b ^ 2 + c ^ 2 = 3\n⊢ a + b + c ≤ 3", ["nlinarith [sq_nonneg (a - 1), sq_nonneg (b - 1), sq_nonneg (c - 1)]"]),
    ("x y : ℝ\nh : y = x ^ 2 - 6 * x + 13\n⊢ 4 ≤ y", ["obtain rfl : y = x ^ 2 - 6 * x + 13", "sq_nonneg (x - 3)"]),
    ("x y : ℝ\nh : x + y = 7 ∧ x * y = 12\n⊢ x = 3", ["casesm*", "obtain rfl : x = -y + 7", "(y - 3) * (y - 4) = 0"]),
    ("x : ℤ\nh : x ^ 3 - 7 * x = 6\n⊢ x ^ 2 = 9 ∨ x < 0", ["(x + 2) * (x + 1) * (x - 3) = 0", "rcases key with (k | k) | k"]),
    ("x y : ℝ\nh : x ^ 2 + y ^ 2 = 2 * x - 1\n⊢ x = 1", ["x - 1 = 0", "y = 0"]),
    ("x y z : ℤ\nh : x ^ 2 = y * z\n⊢ x - 1 ∣ y * z - 1", ["exact ⟨x + 1, by linear_combination (-1) * h⟩"]),
    ("x y : ℂ\nh : x + y = 3\n⊢ 2 * x = 6 - 2 * y", ["linear_combination (2) * h"]),
    ("x : ℝ\nh : 10 ^ x * 100 ^ (2 * x) = 1000 ^ 5\n⊢ x = 3", ["Real.log 10", "5 * x - 15 = 0"]),
    ("n : ℕ\nh : 3 ^ n = 81\n⊢ n = 4", ["Real.log_pow", "exact_mod_cast"]),
    ("S : Finset ℕ\nh : ∀ (n : ℕ), n ∈ S ↔ 0 < n ∧ n ∣ 28\n⊢ ∑ k ∈ S, k = 56",
     ["Finset.filter (fun n => 0 < n ∧ n ∣ 28) (Finset.range 29)", "Nat.le_of_dvd", "decide +kernel"]),
    ("q : ℂ\nh : q = 2 * Complex.I\n⊢ q * q = -4", ["* h", "* Complex.I_sq"]),
    ("S : Finset ℕ\nh : ∀ (n : ℕ), n ∈ S ↔ √↑n < 7 / 2 ∧ 2 < √↑n\n⊢ S.card = 8", ["fun n => 4 * n < 49 ∧ 4 < n", "h, Finset.mem_filter, Finset.mem_range, c0, c1"]),
    ("S : Finset ℕ\nh : ∀ (n : ℕ), n ∈ S ↔ n ∣ Nat.sqrt 196\n⊢ ∑ k ∈ S, k = 24", ["Finset.range 197", "n ∣ Nat.sqrt 196 := (by tauto)"]),
    ("u v : ℕ\nS : Set ℕ\nh : ∀ (n : ℕ), n ∈ S ↔ 0 < n ∧ 14 * n % 100 = 46\nh₁ : IsLeast S u\nh₂ : IsLeast (S \\ {u}) v\n⊢ u + v = 128",
     ["have is_u : u = 39", "subst is_u", "have is_v : v = 89", "(h v).1 h₂.1.1"]),
    ("a b : ℕ\nh₀ : Nat.Prime a\nh₁ : Nat.Prime b\nh₂ : Nat.Prime (a + b)\nh₃ : Nat.Prime (a - b)\n⊢ Nat.Prime (a + b)", ["have only : a = 5 ∧ b = 2", "eq_two_or_odd"]),
    ("n : ℤ\nh : n ^ 2 = 9\n⊢ n ^ 4 = 81", ["have only : n = -3 ∨ n = 3", "rcases only with rfl | rfl"]),
    ("f : ℝ → ℝ\nh₀ : ∀ x > 0, ∀ y > 0, f (x * y) = f x / y\nh₁ : f 500 = 3\n⊢ f 600 = 5 / 2", ["h₀ 500 (by norm_num) (6 / 5) (by norm_num)", "norm_num [h₁] at"]),
    ("f : ℤ → ℤ\nh₀ : ∀ (x y : ℤ), f (x + y) = f x + f y + x * y\nh₁ : f 3 = 5\n⊢ f 6 = 19", ["have use0 := h₀ 3 3"]),
    ("u v : ℕ → ℕ\nh₀ : ∀ (n : ℕ), u n = 2 * n + 2\nh₁ : ∀ (n : ℕ), v n = 2 * n + 1\n⊢ ∑ k ∈ range 9, u k = 9 + ∑ k ∈ range 9, v k", ["simp only [h₀, h₁]\ndecide +kernel"]),
    ("⊢ √((5 / √80 + √45) / √5) = 13 / 6", ["√(80 : ℝ) = 4 * √5", "√(45 : ℝ) = 3 * √5", "simp only [r80, r45] at ⊢"]),
    ("⊢ (52 + 6 * √43) ^ (3 / 2) - (52 - 6 * √43) ^ (3 / 2) = 828", ["= (√(43 : ℝ) + 3) ^ 3", "= (√(43 : ℝ) - 3) ^ 3"]),
    ("⊢ √(7 + 4 * √3) - √(7 - 4 * √3) = 2 * √3", ["= √(3 : ℝ) + 2", "= 2 - √(3 : ℝ)"]),
    ("x y : ℝ\nn : ℤ\nh₀ : x ^ 3 = -45\nh₁ : y ^ 3 = -101\nh₂ : x < ↑n\nh₃ : ↑n < y\n⊢ n = -4", ["sq_nonneg (x + y)", "lt_trans h₂ h₃"]),
    ("⊢ IsGreatest {n | 15 ^ n ∣ 942!} 233", ["pow_dvd_pow 15 (by omega : 233 + 1 ≤ n)"]),
])
def test_the_shape_decides(goal, parts) -> None:
    assert some(goal, *parts), "\n--\n".join(scripts(goal))


def test_variables_and_hypotheses_are_introduced_first() -> None:
    tactic, goal = introduce("y : ℝ\n⊢ ∀ (x : ℝ), 0 < x → x < y → x ^ 2 < y ^ 2")
    assert tactic.startswith("intro x ") and len(tactic.split()) == 4
    parsed = Goal(goal)
    assert parsed.variables == {"y": "ℝ", "x": "ℝ"} and parsed.target == "x ^ 2 < y ^ 2"
    assert sorted(parsed.facts.values()) == ["0 < x", "x < y"]
    assert introduce("n : ℕ\n⊢ n = n") == ("", "n : ℕ\n⊢ n = n")


def test_a_power_is_periodic_only_when_the_numbers_have_no_common_factor() -> None:
    assert not some("n : ℕ\n⊢ 6 ∣ 4 ^ n - 4", "4 ^ n % 6 = 4 ^ (n %")
    assert not some("n : ℕ\nh : 7 ∣ n\n⊢ 2 ^ n = 128", "2 ^ n % 7")             # not in the same statement


def test_short_names_that_mean_two_lemmas_are_written_in_full() -> None:
    attempts = scripts("n : ℕ\n⊢ 9 ∣ 10 ^ n - 1", ["sub_one_dvd_pow_sub_one"], lambda name: name.startswith("Nat."))
    assert any("_root_.sub_one_dvd_pow_sub_one" in s for s in attempts)
    assert not any("_root_." in s for s in scripts("n : ℕ\n⊢ 9 ∣ 10 ^ n - 1", ["pow_dvd_pow"], lambda name: name == "pow_dvd_pow"))


def test_no_pointless_attempts() -> None:
    assert not some("b : ℕ\nh : b * b = 81\n⊢ b = 9", "induction")
    assert not some("a b c d : ℤ\n⊢ 7 ∣ a * b * c * d", "rcases")          # 2401 cases
    assert not some("n : ℕ\nh : n ≤ 5000\n⊢ n * n ≤ 25000000", "interval_cases")
    # Many cases only for the quickest tactic.
    many = [s for s in scripts("m x : ℤ\nh₁ : 10 ≤ m ∧ m ≤ 99\nh₂ : 6 * x % m = 1\n⊢ m = 43") if "interval_cases" in s]
    assert many == ["casesm* _ ∧ _\ninterval_cases m <;> omega"]
    assert not some("x : ℝ\n⊢ x = x", "sum_range")


def test_nothing_is_calculated_that_does_not_hold() -> None:
    assert not some("a b : ℝ\n⊢ a * b ≤ a ^ 2", "obtain rfl")
    assert not some("x y : ℤ\nh : 2 * y = x\n⊢ y ∣ x + 1", "exact ⟨")
    assert not some("x y : ℤ\nh : 2 * x = 2 * y\n⊢ x = y", "linear_combination")        # 1 / 2 is no integer
    assert not some("x : ℝ\nh : 2 ^ x = 3\n⊢ 0 < x", "Real.log")                       # not powers of one number
    assert not some("x : ℝ\nh : 2 ^ x + 4 ^ x = 6\n⊢ x = 1", "Real.log")
    assert not some("S : Finset ℕ\nh : ∀ (n : ℕ), n ∈ S ↔ n < 1000000\n⊢ S.card = 1000000", "Finset.range")


def test_lemmas_are_tried_in_several_ways() -> None:
    attempts = scripts("p a : ℕ\nhp : Nat.Prime p\n⊢ a ^ p % p = a % p", lemmas=["ZMod.pow_card", "Nat.ModEq.pow"])
    assert any("Fact.mk hp" in s and "grind [ZMod.pow_card]" in s for s in attempts)
    assert any("apply Nat.ModEq.pow <;>" in s for s in attempts)


def test_lemmas_a_project_does_not_have_are_left_out() -> None:
    attempts = scripts(SUM, exists=lambda name: not name.startswith("Finset."))
    assert not any("Finset.sum_range_succ" in s and "induction" in s for s in attempts)


def test_every_kind_gets_its_turn_early() -> None:
    first = scripts(SUM, lemmas=["Finset.sum_range_id"])[:8]
    assert any("induction" in s for s in first) and any("sum_range_id" in s for s in first)
    assert len(set(scripts(SUM))) == len(scripts(SUM))


@needs_lean
def test_attempts_without_mathlib_are_valid_lean(tmp_path) -> None:
    """Core Lean lacks many of the tactics, but nothing may be a syntax error."""
    root = make_project(tmp_path / "demo")
    source = "theorem t (n a : Nat) (h : a ≤ 9 ∧ a * a = 49) : 3 ∣ n ^ 3 + 2 * n ∧ a = 7 := by\n  sorry\n"
    path = root / "Demo" / "T.lean"
    path.write_text(source, encoding="utf-8")
    project = leantool.open_project(path)
    with project.workdir() as workdir:
        session = fill.Session(project, leantool.file_setup(project, path), workdir, "T.lean")
        gap, = session.gaps(source, session.scan(source))
        core = [s for s in scripts(gap.goals[0], ["Nat.dvd_add"], lambda _: True)
                if not re.search(r"nlinarith|linarith|norm_num|positivity|interval_cases|casesm|zify|field_simp|ring|push_cast|aesop", s)]
        assert len(core) > 5
        answer = session.scan(source, tries=[[0, core]])
        for script, tried in zip(core, answer["sorries"][0]["attempts"], strict=True):
            assert "unexpected token" not in tried["error"] and "expected" not in tried["error"].split("\n")[0], (script, tried["error"])
