"""Sequences: compute the terms, see the pattern (`agent/sequences.py`)."""

from __future__ import annotations

from fractions import Fraction

import pytest

from agent import sequences
from agent.sequences import number
from agent.strategies import Goal


def one(text: str) -> str:
    found = sequences.scripts(Goal(text))
    assert len(found) == 1
    return found[0]


@pytest.mark.parametrize("terms, period, first, far", [
    ([3, 5, 7, 9, 11, 13], 1, "2 * (k : ℝ) + 3", (100, 203)),
    ([1, 4, 9, 16, 25, 36, 49], 1, "(k : ℝ) ^ 2 + 2 * (k : ℝ) + 1", (9, 100)),
    ([1, 2, 3] * 4, 3, "1", (100, 2)),
    ([0, 5, 1, 5, 2, 5, 3, 5], 2, "(k : ℝ)", (20, 10)),
    ([1, Fraction(3, 7), Fraction(3, 11), Fraction(1, 5), Fraction(3, 19), Fraction(3, 23)], 1, "3 / (4 * (k : ℝ) + 3)", (6, Fraction(1, 9))),
    ([3, 7, 15, 31, 63, 127], 1, "4 * (((2 : ℝ) ^ k)) - 1", (8, 1023)),
])
def test_patterns(terms, period, first, far) -> None:
    found = sequences.pattern([number(t) for t in terms], "ℝ", "k")
    assert (found.period, found.text(0)) == (period, first)
    assert found.value(far[0]) == number(far[1])


def test_no_pattern_no_guess() -> None:
    assert sequences.pattern([number(t) for t in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29)], "ℝ", "k") is None
    assert sequences.pattern([number(t) for t in (9, 7, 5, 3, 1, 0, 0, 0)], "ℕ", "k") is None


def test_unknown_first_terms_stay_unknown() -> None:
    script = one("p q : ℝ\na : ℕ → ℝ\nh : ∀ (n : ℕ), a (n + 2) - a (n + 1) = a (n + 1) - a n\nh₁ : a 1 = p\nh₂ : a 2 = 9\n⊢ a 2010 = 8041")
    assert "have at2010 : a 2010 = -2008 * p + 18081" in script
    script = one("a : ℕ → ℝ\nh : ∀ (n : ℕ), a (n + 1) = a n + 2\n⊢ a 50 = a 0 + 100")
    assert "have at50 : a 50 = (a 0) + 100" in script


def test_rules_with_conditions() -> None:
    script = one("t : ℕ → ℚ\nh₀ : t 1 = 20\nh₁ : t 2 = 21\nh₂ : ∀ n ≥ 3, t n = (5 * t (n - 1) + 1) / (25 * t (n - 2))\n⊢ (t 2020).num = 101")
    assert "have now := h₂ (5 * k + 3) (by omega)" in script and "show 5 * k + 3 - 2 = 5 * k + 1 from by omega" in script
    assert "have at2020 : t 2020 = 101 / 525" in script


def test_remainders_repeat() -> None:
    script = one("a : ℕ\nt : ℕ → ℕ\nh₀ : t 0 = 0\nh₁ : t 1 = 1\nh₂ : ∀ n > 1, t n = t (n - 2) + t (n - 1)\nh₃ : a ≡ 5 [MOD 16]\n⊢ t a % 7 = 5")
    assert "t (16 * k + 2) % 7 = 1" in script and "a = 16 * (a / 16) + 5" in script and script.endswith("omega")


@pytest.mark.parametrize("goal", [
    "a : ℕ → ℝ\nh : ∀ (n : ℕ), a (2 * n) = a n + 1\nh₀ : a 1 = 1\n⊢ a 64 = 7",                    # not a step from one term to the next
    "a : ℕ → ℝ\nh : ∀ (n : ℕ), a (n + 1) = a n ^ 2 + 1\nh₀ : a 0 = 1\n⊢ a 9 = 1",                 # no simple formula
    "a : ℕ → ℝ\nh : ∀ (n : ℕ), a (n + 1) = a n + 1\nh₀ : a 0 = 1\n⊢ ∀ m, a m = m + 1",            # no single term
    "a : ℕ → ℝ\nh : ∀ (n : ℕ), a n = 2 * ↑n\n⊢ a 9 = 18",                                         # a formula, no recurrence
])
def test_nothing_for_other_goals(goal) -> None:
    assert sequences.scripts(Goal(goal)) == []
