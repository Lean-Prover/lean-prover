"""Closed forms of sums and products: add up a few terms, see the formula, prove it.

No tactic guesses that `∏ k ∈ Icc 1 n, (4 k + 4) / (4 k)` is n + 1. The first
results show it, and an induction whose every step is plain algebra proves it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING

from . import polynomials as poly
from .polynomials import Poly

if TYPE_CHECKING:
    from .strategies import Goal

POINTS = 13               # partial results that a formula has to fit
MOST = 3000               # terms of a sum that is a plain number
_NAME = r"[^\W\d][\w₀-₉']*"
_BIG = re.compile(rf"([∑∏]) ({_NAME}) ∈ (?:Finset\.)?(range|Icc|Ico|Ioc) ((?:\([^()]*\)|[\w₀-₉']+)(?: (?:\([^()]*\)|[\w₀-₉']+))?), ")
_NEXT = {"range": "Finset.{0}_range_succ", "Icc": "Finset.{0}_Icc_succ_top (by omega)"}

Basis = list[tuple[str, Callable[[int], Fraction]]]          # Lean text in terms of n, and its value


@dataclass
class Big:
    """One `∑ k ∈ range n, body` or `∏ k ∈ Icc a n, body` in a goal."""

    text: str
    sign: str
    variable: str
    kind: str
    first: int
    end: str                  # the upper end as it stands there, or for `range` the number of terms
    body: str

    def upto(self, end: str, body: str) -> str:
        where = f"Finset.range {end}" if self.kind == "range" else f"Finset.Icc {self.first} {end}"
        return f"({self.sign} {self.variable} ∈ {where}, {body})"

    def results(self, count: int = POINTS) -> list[Fraction]:
        """The sum up to n for n = 0, 1, 2, …"""
        total = Fraction(self.sign == "∏")
        out = [total] if self.kind == "range" or self.first == 1 else []
        k = self.first
        while len(out) < count:
            value = poly.constant(poly.evaluate(self.body, lambda name, given, k=k: self._meaning(name, given, k)))
            if value is None:
                raise ValueError("other variables in it")
            total = total + value if self.sign == "∑" else total * value
            if total.numerator.bit_length() > 1000:
                raise ValueError("too large")
            out.append(total)
            k += 1
        return out

    def total(self, end: int) -> Fraction:
        """What it comes to for this upper end."""
        return self.results(end + 1)[end]

    def _meaning(self, name: str, given: list[Poly], k: int) -> Poly:
        if name != self.variable or given:
            raise ValueError("not a number")
        return {(): Fraction(k)} if k else {}


def find(target: str) -> list[Big]:
    out = []
    for m in _BIG.finditer(target):
        # The body reaches as far as products do: up to the next +, -, relation or closing bracket.
        depth, end = 0, len(target)
        for i in range(m.end(), len(target)):
            c = target[i]
            depth += (c in "([{⟨") - (c in ")]}⟩")
            if depth < 0 or (depth == 0 and re.match(r" [-+=≤<≥>≠∣∧∨↔→≡] |,", target[i:])):
                end = i
                break
        bounds = re.findall(r"\([^()]*\)|[\w₀-₉']+", m[4])
        if m[3] == "range" and len(bounds) == 1:
            kind, first, last = "range", 0, bounds[0]
        elif m[3] == "Icc" and len(bounds) == 2 and bounds[0] in ("0", "1"):
            kind, first, last = "Icc", int(bounds[0]), bounds[1]
        else:
            continue
        out.append(Big(target[m.start():end], m[1], m[2], kind, first, last, target[m.end():end]))
    return out


# ---- fitting a formula ----

def _solve(rows: list[list[Fraction]]) -> list[Fraction] | None:
    """The solution of linear equations; the last number of each row is the right side."""
    rows, size = [list(r) for r in rows], len(rows[0]) - 1
    for i in range(size):
        lead = next((j for j in range(i, len(rows)) if rows[j][i]), None)
        if lead is None:
            return None
        rows[i], rows[lead] = rows[lead], rows[i]
        rows[i] = [x / rows[i][i] for x in rows[i]]
        for j, row in enumerate(rows):
            if j != i and row[i]:
                rows[j] = [a - row[i] * b for a, b in zip(row, rows[i], strict=True)]
    return None if any(row[-1] for row in rows[size:]) else [rows[i][-1] for i in range(size)]


def _powers(most: int, start: int = 0) -> Basis:
    return [("1" if k == 0 else "n" if k == 1 else f"n ^ {k}", lambda n, k=k: Fraction(n) ** k) for k in range(start, most + 1)]


def _bases() -> list[Basis]:
    out = [_powers(k) for k in range(6)]
    for r in (2, 3, 4, 5, -1, -2, 10, Fraction(1, 2), Fraction(1, 3), Fraction(2, 3), Fraction(1, 4), Fraction(1, 10)):
        shown = str(r) if r > 0 and r == int(r) else f"({r})" if r == int(r) else f"({r.numerator} / {r.denominator})"
        grows: Basis = [(f"{shown} ^ n", lambda n, r=r: Fraction(r) ** n)]
        with_n: Basis = [*grows, (f"n * {shown} ^ n", lambda n, r=r: n * Fraction(r) ** n)]
        out += [[*grows, *_powers(1)], [*with_n, *_powers(2)]]
    return out


Terms = list[tuple[str, Fraction]]


def fit(results: list[Fraction]) -> tuple[Terms, Terms] | None:
    """A short formula that gives all these results: the terms above and below the line."""
    count = range(len(results))
    for basis in _bases():
        found = _solve([[*(f(n) for _, f in basis), results[n]] for n in count])
        if found is not None:
            return _terms(basis, found), []
    # A quotient: (1 + q n) * result = p₀ + p₁ n + p₂ n ^ 2.
    for low, high in ((1, 1), (1, 2), (2, 2), (2, 3)):
        basis, under = _powers(high), _powers(low, 1)
        found = _solve([[*(f(n) for _, f in basis), *(-f(n) * results[n] for _, f in under), results[n]] for n in count])
        if found is not None and all(c >= 0 for c in found[len(basis):]):
            return _terms(basis, found), [("1", Fraction(1)), *_terms(under, found[len(basis):])]
    return None


def _terms(basis: Basis, found: list[Fraction]) -> Terms:
    return [(text, c) for (text, _), c in zip(basis, found, strict=False) if c]


def _cast(text: str, variable: str, kind: str) -> str:
    """Puts `(k : ℝ)` for a natural number k, except in exponents."""
    look = re.compile(rf"\^ (?:\((?:[^()]|\([^()]*\))*\)|\S+)|↑?(?<![\w.']){re.escape(variable)}(?![\w'])")
    return look.sub(lambda m: m[0] if m[0].startswith("^") else f"({variable} : {kind})", text)


def show(terms: Terms, n: str, kind: str) -> str:
    """`3 / 2 * (n : ℝ) ^ 2 + 1`"""
    out = []
    for text, c in reversed(terms):
        value = _cast(text, "n", kind).replace("n", n)
        number = str(c.numerator) if c.denominator == 1 else f"{c.numerator} / {c.denominator}"
        out.append(value if c == 1 else f"({number})" if text == "1" else f"({number}) * {value}")
    return " + ".join(out) or "0"


# ---- proofs ----

def scripts(goal: Goal) -> list[str]:
    """Replaces the sums and products of a goal by what they come to."""
    found = list({b.text: b for b in find(goal.target)}.values())[:3]
    if not found or all(b.body == b.variable and b.end.isdigit() for b in found):
        return []
    whole = not any("↑" in b.body or "/" in b.body for b in found) and goal.field in ("", "ℤ")
    if whole and any(" - " in b.body for b in found):
        return []                                      # that may not be a real subtraction
    kinds = ["ℚ"] if whole or goal.field == "ℤ" and "Int" in goal.variables.values() else [goal.field] if goal.field not in ("", "ℤ") else ["ℝ", "ℚ"]
    return [s for kind in kinds if (s := _replaced(goal, found, kind, lift=kinds == ["ℚ"] and goal.field != "ℚ"))]


def known(goal: Goal) -> list[str]:
    """`∑ k ∈ range 101, k` in a hypothesis is a number: say which."""
    values = {}
    for big in (b for part in goal.parts for b in find(part)):
        if big.end.isdigit() and int(big.end) <= MOST and not re.search(r"↑| - |/", big.body):
            try:
                values[big.text] = big.total(int(big.end))
            except (ValueError, ZeroDivisionError):
                continue
    if not values:
        return []
    lines = [f"have sum{i} : ({text}) = {value} := by first | rfl | decide +kernel" for i, (text, value) in enumerate(values.items())]
    rules = ", ".join(f"sum{i}" for i in range(len(values)))
    return [goal.split + "\n".join([*lines, f"simp only [{rules}] at *",
                                    "first | omega | (norm_num at *; done) | (norm_num at *; omega) | nlinarith | (simp_all; done)"])]


def _replaced(goal: Goal, found: list[Big], kind: str, *, lift: bool) -> str:
    """The closed form of every sum by induction, then the goal by algebra."""
    n = next(x for x in ("n", "m", "N", "n'") if not re.search(rf"(?<![\w.']){x}(?![\w'])", goal.all))
    lines, rules = [], []
    for big in found:
        try:
            formula = fit(big.results())
        except (ValueError, ZeroDivisionError):
            continue
        if not formula:
            continue
        above, below = formula
        body = _cast(big.body, big.variable, kind)
        says = f"{big.upto(n, body)} = " + (f"({show(above, n, kind)}) / ({show(below, n, kind)})" if below else show(above, n, kind))
        step = _NEXT[big.kind].format("sum" if big.sign == "∑" else "prod")
        lines += [f"have key{len(rules)} : ∀ {n} : ℕ, {says} := by", f"  intro {n}", f"  induction {n} with", "  | zero => norm_num",
                  f"  | succ {n} ih =>", f"    rw [{step}, ih]", "    push_cast",
                  "    first | (field_simp; ring) | (field_simp; done) | (ring_nf; done) | (norm_num [pow_succ]; ring) | grind"]
        rules.append(f"key{len(rules)}")
    if not rules:
        return ""
    rewrite = f"rw [{', '.join(rules)}]"
    thens = ("norm_num; done", "push_cast; ring", "push_cast; field_simp; ring", "push_cast; field_simp; done", "push_cast; norm_num; linarith",
             "push_cast; nlinarith", "norm_num; nlinarith")
    if lift and (v := next(iter(goal.used("Nat")), "")) and f"{v} - 1" in goal.target:
        lines += [f"rcases {v} with _ | {v}", "· simp", "simp only [Nat.add_sub_cancel]"]
    return "\n".join([*lines, *(["qify"] if lift else []), "first", *(f"| ({rewrite}; {then})" for then in thens)])
