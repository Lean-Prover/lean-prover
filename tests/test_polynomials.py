"""Exact arithmetic behind the calculated proofs: `agent/polynomials.py`."""

from __future__ import annotations

from fractions import Fraction

import pytest

from agent import polynomials as poly


def p(text: str) -> poly.Poly:
    found = poly.parse(text)
    assert found is not None, text
    return found


@pytest.mark.parametrize("text, shown", [
    ("x ^ 2 - 6 * x + 13", "x ^ 2 - 6 * x + 13"),
    ("2 * a * (2 + c) - 4 * a", "2 * a * c"),
    ("-x ^ 2", "-x ^ 2"), ("(-x) ^ 2", "x ^ 2"),
    ("2.5 + x / 2", "1 / 2 * x + 5 / 2"),
    ("x - x", "0"),
    ("(4 : ℝ) * x", "4 * x"),
    # what is not arithmetic counts as one variable
    ("f x * 3 + f (x + 1)", "3 * (f x) + (f (x + 1))"),
    ("√x * √x", "√x ^ 2"),
    ("2 ^ (n + 1) * 2 ^ (n + 1)", "(2 ^ (n + 1)) ^ 2"),
])
def test_terms_are_read_and_written(text, shown) -> None:
    assert poly.show(p(text)) == shown
    assert p(poly.show(p(text))) == p(text)


@pytest.mark.parametrize("text", ["x / y", "x ^ y", "x ^ 1000", "a ∧ b", "fun x => x", "x +", "(x", "1 / 0", "↑n", "9 ^ 9999", ""])
def test_the_rest_is_not_a_polynomial(text) -> None:
    assert poly.parse(text) is None


def test_casts_and_powers_say_where_they_live() -> None:
    assert poly.show(poly.parse("↑n + 1", "ℝ")) == "(n : ℝ) + 1"
    assert poly.show(poly.parse("4 ^ x", "ℝ")) == "((4 : ℝ) ^ x)"


def test_relations() -> None:
    assert poly.relation("x ≥ 2 * y") == (p("2 * y"), "≤", p("x"))
    assert poly.relation("x = 2")[1] == "="
    assert poly.relation("x ≤ 2 ∧ y ≤ 2") is None
    assert poly.relation("a ∣ b") is None


@pytest.mark.parametrize("text", [
    "x ^ 2 - 6 * x + 9", "a ^ 2 + b ^ 2 + c ^ 2 - a * b - b * c - c * a", "2 * x ^ 2 + 2 * x * y + y ^ 2 - 4 * x + 7",
])
def test_squares_add_up(text) -> None:
    forms, rest = poly.squares(p(text))
    assert rest >= 0
    # Positive multiples of the squares, and the constant, give the polynomial back.
    left = poly.add(p(text), {(): rest} if rest else {}, -1)
    for form in forms:
        lead = next(iter(form))
        size = left[lead * 2] / form[lead] ** 2
        assert size > 0
        left = poly.add(left, poly.mul(form, form), -size)
    assert left == {}


@pytest.mark.parametrize("text", ["x * y", "x ^ 2 - y ^ 2", "x ^ 2 + y", "x ^ 3", "5"])
def test_no_squares_for_the_rest(text) -> None:
    assert poly.squares(p(text)) is None


def test_combination_of_equations() -> None:
    target = p("x ^ 3 + y ^ 3 + z ^ 3")
    given = poly.add(p("(x - y) ^ 2 + (y - z) ^ 2 + (z - x) ^ 2"), p("x * y * z"), -1)
    quotient, times = poly.combination(target, [(p("x + y + z + 6"), 2), (given, 1)])
    assert poly.add(poly.mul(quotient, p("x + y + z + 6")), poly.mul(times, given)) == target
    assert poly.combination(p("x ^ 2"), [(p("x - 1"), 2)]) is None


def test_rational_roots() -> None:
    values, left = poly.roots(p("2 * x ^ 3 - 3 * x ^ 2 - 11 * x + 6"))
    assert values == [-2, Fraction(1, 2), 3] and left == {(): 2}
    assert poly.roots(p("x ^ 4 - 1")) == ([-1, 1], p("x ^ 2 + 1"))
    assert poly.roots(p("x ^ 3 - 6 * x ^ 2 + 9 * x"))[0] == [0, 3, 3]
    assert poly.roots(p("x ^ 2 - 2"))[0] == []
    assert poly.roots(p("x * y")) is None


def test_squares_of_products() -> None:
    forms, rest = poly.squares(p("9 * (x ^ 2 * s ^ 2) + 4 - 12 * (x * s)"))
    assert [poly.show(poly.whole(f)) for f in forms] == ["3 * s * x - 2"] and rest == 0
    forms, rest = poly.squares(p("a ^ 4 + b ^ 4 + c ^ 4 - a ^ 2 * b ^ 2 - b ^ 2 * c ^ 2 - a ^ 2 * c ^ 2"))
    assert len(forms) == 2 and rest == 0
    assert poly.squares(p("x ^ 4 - 3 * x")) is None           # x is not a product of the squares in it


def test_quotient() -> None:
    difference = p("m ^ 3 - 12 * m - n ^ 3 + 12 * n")
    assert poly.show(poly.quotient(difference, "m", p("n"))) == "m ^ 2 + m * n + n ^ 2 - 12"
    assert poly.quotient(p("m ^ 2 - 12 * m"), "m", p("n")) is None


@pytest.mark.parametrize("expression", ["3 * (x + y) ^ 4", "(x - y) ^ 6", "(x + y + 1) ^ 4",
                                        "2 * (x ^ 2 + 3 * x * y - y ^ 2 + 2) ^ 2"])
def test_scaled_squares_survive_colliding_monomials(expression):
    expanded = p(expression)
    form = poly._scaled_square(expanded)
    assert form
    first = next(iter(form))
    scale = expanded[tuple(sorted(first + first))]
    assert scale > 0 and poly.mul({(): scale}, poly.mul(form, form)) == expanded
    assert poly.squares(expanded)


def test_negative_remainder_is_never_silently_discarded():
    assert poly._scaled_square(p("(x + y) ^ 4 - 1")) is None
    assert poly._scaled_square(p("-(x + y) ^ 4")) is None


@pytest.mark.parametrize("offset", [7, -3])
def test_expanded_power_with_constant_remainder(offset):
    expanded = p(f"(x + y) ^ 4 + ({offset})")
    forms, rest = poly.squares(expanded)
    assert rest == offset and len(forms) == 1
    assert poly.add(expanded, poly.mul(forms[0], forms[0]), -1) == {(): Fraction(offset)}
