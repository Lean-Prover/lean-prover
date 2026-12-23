"""Conditions on small numbers: `agent/rules.py`."""

from __future__ import annotations

import pytest

from agent import rules


@pytest.mark.parametrize("text, values, kind, holds", [
    ("0 < n ∧ 14 * n % 100 = 46", {"n": 39}, "ℕ", True),
    ("a - b = 0", {"a": 3, "b": 4}, "ℕ", True),                 # subtraction stops at 0
    ("a - b = 0", {"a": 3, "b": 4}, "ℤ", False),
    ("a / 2 = 1", {"a": 3}, "ℕ", True),                         # division rounds down
    ("(↑a : ℝ) / 2 = 3 / 2", {"a": 3}, "ℕ", True),              # but not in a field
    ("¬a = b → a = 7", {"a": 3, "b": 3}, "ℕ", True),
    ("(a + b) * 2 = 14 ∧ (a = 3 ∨ a = 5)", {"a": 3, "b": 4}, "ℕ", True),
    ("Nat.Prime (a + 1) ↔ Even a", {"a": 9}, "ℕ", True),
    ("a ∣ 28", {"a": 7}, "ℕ", True), ("0 ∣ a", {"a": 7}, "ℕ", False),
    ("a ≡ 3 [MOD 7]", {"a": 10}, "ℕ", True),
    ("a.gcd 12 = 4 ∧ Nat.lcm a 6 = 24 ∧ 5! = 120", {"a": 8}, "ℕ", True),
    ("n ^ 2 = 9", {"n": -3}, "ℤ", True),
])
def test_conditions(text, values, kind, holds) -> None:
    rule = rules.read(text, kind)
    assert rule is not None and rule.holds(values) is holds and rule.names == frozenset(values)


@pytest.mark.parametrize("text", ["a + b", "Real.sin a = 1", "∀ x, x = x", "a = ", "a < b < c", "s ⊆ t", ""])
def test_the_rest_is_not_a_condition(text) -> None:
    assert rules.read(text) is None


def test_least_and_values() -> None:
    assert rules.least("0 < n ∧ 14 * n % 100 = 46", "n") == 39
    assert rules.least("0 < n ∧ 14 * n % 100 = 46", "n", but=(39,)) == 89
    assert rules.least("n < 0", "n") is None and rules.least("n < m", "n") is None
    assert rules.value("Nat.sqrt 196") == 14 and rules.value("n + 1") is None


def test_solutions() -> None:
    primes = ["Nat.Prime a", "Nat.Prime b", "Nat.Prime (a + b)", "Nat.Prime (a - b)", "f a = 3"]
    assert rules.solutions(primes, {"a": "ℕ", "b": "ℕ"}) == [{"a": 5, "b": 2}]
    assert rules.solutions(["n ^ 2 = 9"], {"n": "ℤ"}) == [{"n": -3}, {"n": 3}]
    assert rules.solutions(["n < 100"], {"n": "ℕ"}) is None                 # too many
    assert rules.solutions(["a = 3"], {"a": "ℕ", "b": "ℕ"}) is None         # nothing about b


def test_absolute_values() -> None:
    rule = rules.read("|x + 4| < 9", "ℤ")
    assert [x for x in range(-20, 20) if rule.holds({"x": x})] == list(range(-12, 5))
