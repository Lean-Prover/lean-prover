"""Exact arithmetic with polynomials, to compute what tactics have to be told.

`nlinarith` proves an inequality once it knows the right squares, and
`linear_combination` an equation once it knows the right coefficients. When
everything is a polynomial, both can be calculated instead of guessed.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from fractions import Fraction
from itertools import combinations_with_replacement
from math import lcm

Monomial = tuple[str, ...]                  # ("x", "x", "y") is x ^ 2 * y
Poly = dict[Monomial, Fraction]             # {("x", "x"): 1, (): -4} is x ^ 2 - 4

ONE: Poly = {(): Fraction(1)}
MAX_TERMS = 200                             # larger ones are not worth the time


# ---- arithmetic ----

def add(p: Poly, q: Poly, times: Fraction | int = 1) -> Poly:
    """p + times * q"""
    out = dict(p)
    for m, c in q.items():
        out[m] = out.get(m, Fraction(0)) + c * times
    return {m: c for m, c in out.items() if c}


def mul(p: Poly, q: Poly) -> Poly:
    out: Poly = {}
    for m, c in p.items():
        for n, d in q.items():
            both = tuple(sorted(m + n))
            out[both] = out.get(both, Fraction(0)) + c * d
    if len(out) > MAX_TERMS:
        raise ValueError("too many terms")
    return {m: c for m, c in out.items() if c}


def power(p: Poly, n: int) -> Poly:
    if n > 12 and set(p) != {()}:
        raise ValueError("the exponent is too large")
    if n > 2000:
        raise ValueError("the number is too large")
    if set(p) == {()}:
        return {(): p[()] ** n}
    out = ONE
    for _ in range(n):
        out = mul(out, p)
    return out


def substitute(p: Poly, variable: str, value: Poly) -> Poly:
    out: Poly = {}
    for m, c in p.items():
        rest = tuple(v for v in m if v != variable)
        out = add(out, mul({rest: c}, power(value, len(m) - len(rest))))
    return out


def degree(p: Poly) -> int:
    return max(map(len, p), default=0)


def variables(*polys: Poly) -> list[str]:
    return sorted({v for p in polys for m in p for v in m})


def constant(p: Poly) -> Fraction | None:
    """The value of a polynomial without variables."""
    return p.get((), Fraction(0)) if degree(p) == 0 else None


# ---- reading and writing ----

_TOKEN = re.compile(r"\d+(?:\.\d+)?|[^\W\d][\w'.]*|[-+*/^():|√↑]|\S")


class _Reader:
    """Reads arithmetic the way Lean prints it. Anything else that stands for a
    number (`f x`, `√x`, `2 ^ x`) counts as one variable."""

    def __init__(self, text: str, field: str) -> None:
        self.tokens, self.at, self.field = _TOKEN.findall(text), 0, field

    def peek(self) -> str:
        return self.tokens[self.at] if self.at < len(self.tokens) else ""

    def take(self) -> str:
        self.at += 1
        return self.tokens[self.at - 1]

    def expect(self, token: str) -> None:
        if self.peek() != token:
            raise ValueError(f"expected {token}")
        self.at += 1

    def sum(self) -> Poly:
        value = self.product()
        while self.peek() in ("+", "-"):
            value = add(value, times=1 if self.take() == "+" else -1, q=self.product())
        return value

    def product(self) -> Poly:
        value = self.signed()
        while self.peek() in ("*", "/"):
            if self.take() == "*":
                value = mul(value, self.signed())
            elif by := constant(self.signed()):
                value = mul(value, {(): 1 / by})
            else:
                raise ValueError("division by something that is not a number")
        return value

    def signed(self) -> Poly:
        if self.peek() == "-":
            self.take()
            return mul({(): Fraction(-1)}, self.signed())
        return self.power()

    def power(self) -> Poly:
        base = self.applied()
        if self.peek() != "^":
            return base
        self.take()
        exponent = self.signed()
        n = constant(exponent)
        if n is not None and n.denominator == 1 and n >= 0:
            return power(base, int(n))
        if (b := constant(base)) and b > 0:
            number = f"({show(base)} : {self.field})" if self.field else show(base, atom=True)
            return {(f"{number} ^ {show(exponent, atom=True)}",): Fraction(1)}
        raise ValueError("an exponent that is not a number")

    def applied(self) -> Poly:
        name = self.peek()
        if not re.match(r"[^\W\d]", name):
            return self.atom()
        self.take()
        arguments = []
        while re.match(r"[\w(√↑]", self.peek()):
            arguments.append(self.atom())
        return self.named(name, arguments)

    def named(self, name: str, arguments: list[Poly]) -> Poly:
        return {(" ".join([name, *(show(a, atom=True) for a in arguments)]),): Fraction(1)}

    def cast(self, value: Poly) -> Poly:
        return {(f"({show(value)} : {self.field})",): Fraction(1)}

    def atom(self) -> Poly:
        token = self.take() if self.peek() else ""
        if re.match(r"\d", token):
            number = Fraction(token)
            return {(): number} if number else {}
        if re.match(r"[^\W\d]", token):
            return self.named(token, [])
        if token == "(":
            value = self.sum()
            if self.peek() == ":":                  # (x : ℝ)
                while self.peek() not in (")", ""):
                    self.take()
            self.expect(")")
            return value
        if token == "√":
            return {(f"√{show(self.atom(), atom=True)}",): Fraction(1)}
        if token == "|":
            inside = self.sum()
            self.expect("|")
            return {(f"|{show(inside)}|",): Fraction(1)}
        if token == "↑" and self.field:
            return self.cast(self.atom())
        raise ValueError(f"not arithmetic: {token}")


def parse(text: str, field: str = "") -> Poly | None:
    """Read a term. `field` is the type that `↑x` stands in. None if it is not
    a polynomial."""
    reader = _Reader(text, field)
    try:
        value = reader.sum()
    except (ValueError, ZeroDivisionError, RecursionError):
        return None
    return value if reader.at == len(reader.tokens) else None


class _Evaluator(_Reader):
    """Reads a term in which `meaning(name, arguments)` says what names stand for."""

    def __init__(self, text: str, meaning: Callable[[str, list[Poly]], Poly]) -> None:
        super().__init__(text, "?")
        self.named = meaning

    def cast(self, value: Poly) -> Poly:
        return value


def evaluate(text: str, meaning: Callable[[str, list[Poly]], Poly]) -> Poly:
    """The value of a term. ValueError if it has none."""
    reader = _Evaluator(text, meaning)
    value = reader.sum()
    if reader.at != len(reader.tokens):
        raise ValueError("not arithmetic")
    return value


def relation(text: str, field: str = "") -> tuple[Poly, str, Poly] | None:
    """Read `a = b`, `a ≤ b`, `a < b`, `a ≥ b` or `a > b`; the last two are turned round."""
    sides = re.split(r"(?<!\S)([=≤<≥>])(?!\S)", text)
    if len(sides) != 3:
        return None
    left, right = parse(sides[0], field), parse(sides[2], field)
    if left is None or right is None:
        return None
    return (right, {"≥": "≤", ">": "<"}[sides[1]], left) if sides[1] in "≥>" else (left, sides[1], right)


def show(p: Poly, atom: bool = False) -> str:
    """Lean text for a polynomial; with `atom`, in parentheses if it needs them."""
    terms = []
    for m, c in sorted(p.items(), key=lambda term: -len(term[0])):
        factors = []
        for v in dict.fromkeys(m):
            name = f"({v})" if re.search(r"\s", v) and not re.fullmatch(r"\([^()]*\)", v) else v
            factors.append(name if m.count(v) == 1 else f"{name} ^ {m.count(v)}")
        if abs(c) != 1 or not factors:
            factors.insert(0, str(abs(c)) if c.denominator == 1 else f"{abs(c.numerator)} / {c.denominator}")
        terms.append(("-" if c < 0 else "+", " * ".join(factors)))
    if not terms:
        return "0"
    text = f"{'-' if terms[0][0] == '-' else ''}{terms[0][1]}" + "".join(f" {sign} {term}" for sign, term in terms[1:])
    return f"({text})" if atom and not re.fullmatch(r"[\w'.]+|\([^()]*\)", text) else text


def whole(p: Poly) -> Poly:
    """The same polynomial up to a factor, with whole coefficients."""
    size = lcm(*(c.denominator for c in p.values())) if p else 1
    return {m: c * size for m, c in p.items()}


# ---- certificates ----

def _scaled_square(p: Poly) -> Poly | None:
    result = _square_plus_constant(p)
    return result[0] if result and not result[1] else None


def _square_plus_constant(p: Poly) -> tuple[Poly, Fraction] | None:
    """Recover a positive multiple of a polynomial square by leading terms.

    Products can collide when grouping into quadratic variables. For example
    x²y² can come from either (xy)² or x² times y². Work on the expanded
    polynomial directly, retaining the exact constant remainder.
    """
    if not p or len(p) > 80 or degree(p) > 12 or degree(p) % 2:
        return None
    names = variables(p)
    if len(names) > 8:
        return None

    def order(m):
        return (len(m), *(m.count(v) for v in names))

    lead = max(p, key=order)
    scale = p[lead]
    root = lead[::2]
    if scale <= 0 or tuple(sorted(root + root)) != lead:
        return None
    form = {root: Fraction(1)}
    for _ in range(16):
        rest = add(p, mul(form, form), -scale)
        if not rest or rest.keys() == {()}:
            return form, rest.get((), Fraction(0))
        top = max(rest, key=order)
        term = list(top)
        for v in root:
            if v not in term:
                return None
            term.remove(v)
        coefficient = rest[top] / (2 * scale)
        if (tuple(term) in form or coefficient.numerator.bit_length() > 128
                or coefficient.denominator.bit_length() > 128):
            return None
        form[tuple(term)] = coefficient
    return None


def squares(p: Poly) -> tuple[list[Poly], Fraction] | None:
    """For a quadratic polynomial that has a lower bound: linear forms l and a
    number c, so that p is c plus positive multiples of the l².

    A quadratic polynomial that is never negative always has this form. Higher
    degrees are read as quadratic in products: 9x²y² - 12xy + 4 is one in xy."""
    if degree(p) > 2:
        grouped = _grouped(p)
        found = squares(grouped[0]) if grouped else None
        if not found and (square := _square_plus_constant(p)):
            return [square[0]], square[1]
        return ([{grouped[1].get(m[0], m) if m else m: c for m, c in form.items()} for form in found[0]], found[1]) if found else None
    if degree(p) != 2:
        return None
    found, rest = [], p
    while names := variables(rest):
        v = next((v for v in names if rest.get((v, v), 0) > 0), None)
        if v is None:
            return None
        lead = rest[v, v]
        form = {(v,): Fraction(1)}
        for m, c in rest.items():
            if m.count(v) == 1:
                form[tuple(x for x in m if x != v)] = c / (2 * lead)
        found.append(form)
        rest = add(rest, mul(form, form), -lead)       # v is gone
    return found, rest.get((), Fraction(0))


def _grouped(p: Poly) -> tuple[Poly, dict[str, Monomial]] | None:
    """p as a quadratic polynomial in some of its monomials, and which these are."""
    basis = {m[::2]: f"#{i}" for i, (m, c) in enumerate(sorted(p.items())) if m and c > 0 and all(m.count(v) % 2 == 0 for v in m)}
    products = {tuple(sorted(a + b)): (x, y) for (a, x), (b, y) in combinations_with_replacement(basis.items(), 2) if a != b}
    products |= {m: (x,) for m, x in basis.items()} | {tuple(sorted(m + m)): (x, x) for m, x in basis.items()} | {(): ()}
    if not set(p) <= set(products):
        return None
    return {tuple(sorted(products[m])): c for m, c in p.items()}, {x: m for m, x in basis.items()}


def quotient(p: Poly, variable: str, root: Poly) -> Poly | None:
    """p divided by (variable - root), if nothing is left over."""
    rows: dict[int, Poly] = {}
    for m, c in p.items():
        rows.setdefault(m.count(variable), {})[tuple(v for v in m if v != variable)] = c
    carry: Poly = {}
    out: Poly = {}
    for k in range(max(rows, default=0), 0, -1):
        carry = add(rows.get(k, {}), mul(carry, root))
        out = add(out, mul(carry, {(variable,) * (k - 1): Fraction(1)}))
    return None if add(rows.get(0, {}), mul(carry, root)) else out


def monomials(names: Iterable[str], up_to: int) -> list[Monomial]:
    names = sorted(names)
    return [m for d in range(up_to + 1) for m in combinations_with_replacement(names, d)]


def combination(target: Poly, given: list[tuple[Poly, int]]) -> list[Poly] | None:
    """Polynomials c with target = Σ c[i] * given[i][0], where the degree of
    c[i] is at most given[i][1]; None if there are none."""
    names = variables(target, *(p for p, _ in given))
    unknowns = [(i, m) for i, (_, up_to) in enumerate(given) for m in monomials(names, up_to)]
    if len(unknowns) > MAX_TERMS:
        return None
    # One equation for each monomial: unknown number -> coefficient; -1 is the right side.
    rows: dict[Monomial, dict[int, Fraction]] = {m: {-1: c} for m, c in target.items()}
    for k, (i, m) in enumerate(unknowns):
        for n, c in given[i][0].items():
            rows.setdefault(tuple(sorted(m + n)), {})[k] = c
    solved: dict[int, dict[int, Fraction]] = {}
    for row in rows.values():
        for k in [k for k in row if k in solved]:
            _reduce(row, k, solved[k])
        lead = next((k for k in sorted(row) if k >= 0), None)
        if lead is None:
            if row:
                return None                 # 0 = 1
            continue
        size = row[lead]
        row = {k: c / size for k, c in row.items()}
        for other in solved.values():
            if lead in other:
                _reduce(other, lead, row)
        solved[lead] = row
    out: list[Poly] = [{} for _ in given]
    for k, row in solved.items():
        if value := row.get(-1):
            i, m = unknowns[k]
            out[i][m] = value
    return out


def _reduce(row: dict[int, Fraction], k: int, by: dict[int, Fraction]) -> None:
    """Take unknown k out of a row, with the row that says what k is."""
    size = row[k]
    for j, c in by.items():
        value = row.get(j, Fraction(0)) - size * c
        if value:
            row[j] = value
        else:
            row.pop(j, None)


def roots(p: Poly) -> tuple[list[Fraction], Poly] | None:
    """The rational roots of a polynomial in one variable, each as often as it
    counts, and what is left after dividing by them."""
    names = variables(p)
    if len(names) != 1:
        return None
    n = degree(p)
    size = lcm(*(c.denominator for c in p.values()))
    row = [int(p.get((names[0],) * k, Fraction(0)) * size) for k in range(n, -1, -1)]
    found: list[Fraction] = []
    while len(row) > 1 and row[-1] == 0:
        found.append(Fraction(0))
        row.pop()
    if abs(row[-1]) > 10**7 or abs(row[0]) > 10**7:
        return None
    options = {Fraction(sign * a, b) for a in divisors(row[-1]) for b in divisors(row[0]) for sign in (1, -1)}
    for r in sorted(options):
        while len(row) > 1:
            quotient, carry = [], Fraction(0)
            for c in row:
                carry = carry * r + c
                quotient.append(carry)
            if quotient.pop():
                break
            found.append(r)
            row = quotient
    left = {(names[0],) * (len(row) - 1 - i): Fraction(c) / size for i, c in enumerate(row) if c}
    return sorted(found), left


def divisors(n: int) -> list[int]:
    n = abs(n) or 1
    small = [d for d in range(1, int(n**0.5) + 1) if n % d == 0]
    return sorted({*small, *(n // d for d in small)})
