"""Equations that leave a few cases, and facts that follow from equations.

`x * y + x + y = 80` is `(x + 1) * (y + 1) = 81`, so `x + 1` divides 81. In
`2 ^ x * 3 ^ y = 1296` no power is larger than 1296. Two different roots of
`x ^ 2 - 12 * x + k` have the sum 12. Which cases there are is computed; that
there are no others is for Lean to check.
"""

from __future__ import annotations

import re
from fractions import Fraction
from itertools import product
from math import isqrt, prod
from typing import TYPE_CHECKING

from . import polynomials as poly
from . import rules
from .calculated import _System
from .polynomials import Poly

if TYPE_CHECKING:
    from .strategies import Goal

_NAME = r"[^\W\d][\w₀-₉']*"
_CLOSE = "first | omega | (norm_num at *; done) | (norm_num at *; omega) | (norm_num at *; linarith) | (simp_all; done) | (simp_all; omega) | nlinarith"
MAX_DIVIDED = 20_000          # `decide` finds the divisors of numbers up to here quickly
MAX_RESIDUES = 100


def families(goal: Goal) -> list[list[str]]:
    return [family(goal) for family in (_products, _powers, _impossible)]


def _sum(p: Poly, goal: Goal, field: str) -> str:
    """Lean text for p in a field, where whole numbers need a cast."""
    whole = {v for v, k in goal.variables.items() if k == "Nat" or (k == "Int" and field != "ℤ")}
    return poly.show({tuple(f"({v} : {field})" if v in whole else v for v in m): c for m, c in p.items()})


# ---- products ----

def _products(goal: Goal) -> list[str]:
    """`a * x * y + b * x + c * y = d` is `(a * x + c) * (a * y + b) = a * d + b * c`."""
    for part in goal.parts:
        found = poly.relation(part, "ℤ")
        e = poly.add(found[0], found[2], -1) if found and found[1] == "=" else {}
        names = poly.variables(e)
        kinds = {goal.variables.get(v) for v in names}
        if len(names) != 2 or kinds not in ({"Nat"}, {"Int"}) or any(c.denominator > 1 for c in e.values()):
            continue
        whole = kinds == {"Nat"}
        x, y = names
        if not {(x, y)} <= set(e) <= {(x, y), (x,), (y,), ()} or (whole and " - " in part):
            continue
        a, b, c, d = (int(e.get(m, 0)) for m in ((x, y), (x,), (y,), ()))
        size = b * c - a * d
        if not 0 < abs(size) <= MAX_DIVIDED:
            continue
        cases: dict[int, int | None] = {}
        for t in poly.divisors(size):
            for one in (t, -t):
                (value, left), (other, left2) = divmod(one - c, a), divmod(size // one - b, a)
                if not left and (value >= 0 or not whole):
                    cases[value] = other if not left2 and (other >= 0 or not whole) else None
        if not cases or len(cases) > 40:
            continue
        first, second = _sum({(x,): Fraction(a), (): Fraction(c)} if c else {(x,): Fraction(a)}, goal, "ℤ"), {(y,): Fraction(a), (): Fraction(b)}
        lines = [f"have zero : {_sum(e, goal, 'ℤ')} = 0 := by",
                 (f"  first | linarith | (have same := congrArg (Nat.cast : ℕ → ℤ) (‹{part}› : {part}); push_cast at same; linarith)"
                  if whole else "  linarith"),
                 (f"have part : ({first}) ∣ ({size} : ℤ) := ⟨{_sum({m: k for m, k in second.items() if k}, goal, 'ℤ')}, by"
                  f" linear_combination ({-a}) * zero⟩"),
                 f"have small : ({first}).natAbs ∈ Nat.divisors {abs(size)} := Nat.mem_divisors.2 ⟨Int.natAbs_dvd_natAbs.2 part, by norm_num⟩",
                 f"rw [show Nat.divisors {abs(size)} = {{{', '.join(map(str, poly.divisors(size)))}}} by decide +kernel] at small",
                 "simp only [Finset.mem_insert, Finset.mem_singleton] at small",
                 f"have only : {' ∨ '.join(f'{x} = {v}' for v in cases)} := by omega",
                 f"rcases only with {' | '.join(['rfl'] * len(cases))}" if len(cases) > 1 else "subst only"]
        for other in cases.values():
            lines.append("· omega" if other is None else f"· obtain rfl : {y} = {other} := by omega\n  {_CLOSE}")
        return [goal.split + "\n".join(lines)]
    return []


# ---- powers ----

def _powers(goal: Goal) -> list[str]:
    """`2 ^ x * 3 ^ y = 1296`: every power is at most 1296, so x and y are small."""
    most: dict[str, int] = {}
    lines = []
    for part in goal.parts:
        sides = part.split(" = ")
        for left, right in (sides, sides[::-1]) if len(sides) == 2 else ():
            total = rules.value(right)
            found = [(int(k), v) for k, v in re.findall(rf"(?<![\w.'])(\d+) \^ ({_NAME})", left) if goal.variables.get(v) == "Nat" and int(k) > 1]
            if not total or re.search(r"[-/%↑]", left):
                continue
            for k, v in found:
                limit = next(n for n in range(200) if k ** (n + 1) > total)
                if v in most:
                    continue
                most[v] = limit
                others = [f"  have pos{i} : 0 < {j} ^ {w} := by positivity" for i, (j, w) in enumerate(found) if (j, w) != (k, v)]
                lines += [f"have most_{v} : {v} ≤ {limit} := by", "  by_contra! far",
                          f"  have big : {k} ^ {limit + 1} ≤ {k} ^ {v} := Nat.pow_le_pow_right (by norm_num) far", *others,
                          "  first | omega | nlinarith | (have all := Nat.le_of_dvd (by norm_num) (Dvd.intro _ ‹" + part + "›); omega)"]
    if not most or len(most) > 3 or prod(n + 1 for n in most.values()) > 2000:
        return []
    each = " <;> ".join(f"interval_cases {v}" for v in sorted(most, key=most.__getitem__))
    return [goal.split + "\n".join([*lines, f"{each} <;> first | omega | (simp_all; done) | (norm_num at *; done) | (norm_num at *; omega)"])]


# ---- no case at all ----

def _impossible(goal: Goal) -> list[str]:
    """`4 * k + 2 = m ^ 2` has no solution, because it has none modulo 4."""
    for part in goal.parts:
        found = poly.relation(part, "ℤ")
        e = poly.add(found[0], found[2], -1) if found and found[1] == "=" else {}
        kinds = {goal.variables.get(v) for v in poly.variables(e)}
        if kinds not in ({"Nat"}, {"Int"}) or any(c.denominator > 1 for c in e.values()) or (kinds == {"Nat"} and " - " in part):
            continue
        # The others only occur as c * v. They do not matter for a modulus that divides c.
        names = [v for v in poly.variables(e) if any(v in m and len(m) > 1 for m in e)]
        n = next((n for n in range(2, 17) if names and n ** len(names) <= MAX_RESIDUES and _no_solution(e, names, n)), None)
        if n is None:
            continue
        low = "0 ≤ r ∧ " if kinds == {"Int"} else ""
        lines = [f"obtain ⟨q{i}, r{i}, {f'low{i}, ' * bool(low)}lt{i}, rfl⟩ : ∃ q r, {low}r < {n} ∧ {v} = {n} * q + r := "
                 f"⟨{v} / {n}, {v} % {n}, by omega, {'by omega, ' * bool(low)}by omega⟩" for i, v in enumerate(names)]
        each = " <;> ".join(f"interval_cases r{i}" for i in range(len(names)))
        return [goal.split + "\n".join(["exfalso", f"have key := ‹{part}›", *lines, f"{each} <;> (try ring_nf at key) <;> omega"])]
    return []


def _no_solution(e: Poly, names: list[str], n: int) -> bool:
    """Whether e = 0 fails modulo n, whatever the variables are."""
    if any(c % n for m, c in e.items() if m and not set(m) <= set(names)):
        return False
    rows = [(int(c), [names.index(v) for v in m]) for m, c in e.items() if set(m) <= set(names)]
    return all(sum(c * prod(at[i] for i in m) for c, m in rows) % n for at in product(range(n), repeat=len(names)))


# ---- what follows from the equations ----

def derived(goal: Goal) -> list[str]:
    """Lines that add facts to a goal: which value a variable has, what two
    roots of a polynomial have in common, that a sine is positive."""
    lines = [*_plain_rules(goal), *_sines(goal)]
    if goal.field not in ("", "ℂ"):
        try:
            system = _System(goal)
            found = [*_values(goal, system), *_two_roots(goal, system)]
        except ValueError:             # it grows too large
            found = []
        if found:
            lines = [*system.steps, *found, *lines]
    return lines


def _allowed(goal: Goal, v: str, value: Fraction) -> bool:
    """Whether `v = value` agrees with every inequality about v alone."""
    for part in goal.parts:
        sides = [poly.parse(side, goal.field) for side in re.split(r" [≠≤<≥>] ", part)]
        sign = re.search(r" ([≠≤<≥>]) ", part)
        if not sign or len(sides) != 2 or None in sides or set(poly.variables(*sides)) != {v}:
            continue
        a, b = (poly.substitute(side, v, {(): value} if value else {}).get((), Fraction(0)) for side in sides)
        if not {"≠": a != b, "≤": a <= b, "<": a < b, "≥": a >= b, ">": a > b}[sign[1]]:
            return False
    return True


def _values(goal: Goal, system: _System) -> list[str]:
    """`y ^ 3 = 1` means y = 1, and `x ^ 2 = 2` with x > 0 means x = √2."""
    lines: list[str] = []
    for _ in range(4):
        for e in system.equations:
            names = poly.variables(e)
            if len(names) != 1 or poly.degree(e) < 2 or goal.variables.get(names[0]) != system.kind or not (found := poly.roots(e)):
                continue
            v, (values, left) = names[0], found
            fit = [r for r in dict.fromkeys(values) if _allowed(goal, v, r)]
            square = _square_root(goal, v, left) if not values and system.goal.field == "ℝ" else None
            if square:
                lines += square[0]
                value = square[1]
            elif len(fit) == 1 and (proof := _only_root(system, v, values, left)):
                value = {(): fit[0]} if fit[0] else {}
                lines += [f"have is_{v} : {v} = {poly.show(value)} := by", *proof, f"subst is_{v}"]
            else:
                continue
            system.equations = [poly.substitute(x, v, value) for x in system.equations if x is not e]
            break
        else:
            break
    return lines


def _only_root(system: _System, v: str, values: list[Fraction], left: Poly) -> list[str] | None:
    factors = [poly.show({(v,): Fraction(1), (): -r} if r else {(v,): Fraction(1)}) for r in dict.fromkeys(values)]
    product = " * ".join(f"({f}) ^ {n}" if (n := values.count(r)) > 1 else f"({f})" for f, r in zip(factors, dict.fromkeys(values), strict=True))
    hints = f"sq_nonneg {v}"
    if poly.degree(left):
        definite = poly.squares(left) or poly.squares(poly.mul({(): Fraction(-1)}, left))
        if not definite or definite[1] <= 0:
            return None                               # it has other roots
        hints = ", ".join(f"sq_nonneg ({poly.show(poly.whole(f))})" for f in definite[0])
        product += f" * ({poly.show(left)})"
    return [f"  have key : {product} = 0 := by {'linarith' if len(left) == 1 else 'nlinarith'}",
            "  simp only [_root_.mul_eq_zero, pow_eq_zero_iff, ne_eq, OfNat.ofNat_ne_zero, not_false_eq_true, or_assoc] at key",
            f"  casesm* _ ∨ _ <;> first | linarith | (exfalso; nlinarith [{hints}])"
            if len(set(values)) + bool(poly.degree(left)) > 1 else "  linarith"]


def _square_root(goal: Goal, v: str, e: Poly) -> tuple[list[str], Poly] | None:
    """`x ^ 2 = c` for a c that is not a square."""
    square = -e.get((), Fraction(0)) / e[v, v] if set(e) == {(v, v), ()} else Fraction(0)
    if square <= 0 or square.denominator > 1 or isqrt(int(square)) ** 2 == square:
        return None
    n = int(square)
    if not (positive := _allowed(goal, v, Fraction(1, 10**9))) and not _allowed(goal, v, Fraction(-1, 10**9)):
        return None
    if _allowed(goal, v, Fraction(-(10**6))) == _allowed(goal, v, Fraction(10**6)):
        return None                                   # nothing is said about its sign
    value, size = (f"√{n}", v) if positive else (f"-√{n}", f"(-{v})")
    lines = [f"have is_{v} : {v} = {value} := by",
             f"  have root : √({n} : ℝ) = {size} := by\n    rw [Real.sqrt_eq_iff_mul_self_eq (by norm_num) (by linarith)]\n    nlinarith",
             "  linarith", f"have root{n} : √({n} : ℝ) ^ 2 = {n} := Real.sq_sqrt (by norm_num)", f"subst is_{v}"]
    return lines, {(f"√{n}",): Fraction(1 if positive else -1)}


def _two_roots(goal: Goal, system: _System) -> list[str]:
    """For a ≠ b with p(a) = p(b): p(a) - p(b) is a multiple of a - b, and the other factor is zero."""
    lines: list[str] = []
    equations = system.equations[:6]
    pairs = [*equations, *(poly.add(e, f, -1) for i, e in enumerate(equations) for f in equations[i + 1:])]
    for part in dict.fromkeys(goal.parts):
        names = re.fullmatch(rf"({_NAME}) ≠ ({_NAME})", part)
        if not names:
            continue
        shown = [v if goal.variables.get(v) == system.kind else f"({v} : {goal.field})" for v in names.groups()]
        for p in pairs:
            other = poly.quotient(p, shown[0], {(shown[1],): Fraction(1)}) if p else None
            if not other or not poly.degree(other):
                continue
            i = len(lines)
            lines.append(f"have two{i} : {poly.show(other)} = 0 := by\n"
                         f"  have key : ({shown[0]} - {shown[1]}) * ({poly.show(other)}) = 0 := by linarith\n"
                         f"  exact (_root_.mul_eq_zero.1 key).resolve_left (sub_ne_zero.2 (by first | assumption | exact_mod_cast ‹{part}›))")
            lines += _in_whole_numbers(goal, other, i)
            break
    return lines


def _in_whole_numbers(goal: Goal, p: Poly, i: int) -> list[str]:
    """`(m : ℝ) + n - 12 = 0` once more as `m + n = 12`, which `omega` understands."""
    casts = {v: re.fullmatch(rf"\(({_NAME}) : [ℤℚℝ]\)", v) for v in poly.variables(p)}
    if not all(casts.values()) or any(c.denominator > 1 for c in p.values()):
        return []
    plain = [{tuple(casts[v][1] for v in m): abs(c) for m, c in p.items() if (c > 0) == up} for up in (True, False)]
    there = [{m: abs(c) for m, c in p.items() if (c > 0) == up} for up in (True, False)]
    return [(f"have whole{i} : {poly.show(plain[0])} = {poly.show(plain[1])} := by\n"
             f"  have same : {poly.show(there[0])} = ({poly.show(there[1])} : {goal.field}) := by linarith\n  exact_mod_cast same")]


def _plain_rules(goal: Goal) -> list[str]:
    """`f (x / 3) = x ^ 2 + x + 1` for every x means `f y = 9 * y ^ 2 + 3 * y + 1` for every y."""
    lines = []
    for name, text in goal.facts.items():
        m = re.fullmatch(rf"∀ \(?({_NAME})(?: : [^()]+\))?, ({_NAME}) \(([^()]+)\) = (.+)", text)
        kind = re.match(r"([ℚℝℂ]) → ", goal.facts.get(m[2], "")) if m else None
        inner, rest = (poly.parse(side, goal.field) for side in m.group(3, 4)) if kind else (None, None)
        if not inner or rest is None or poly.degree(inner) != 1 or poly.variables(inner) != [m[1]] or not set(poly.variables(rest)) <= {m[1]}:
            continue
        if any(re.match(rf"∀ \(?({_NAME})(?: : [^()]+\))?, {re.escape(m[2])} \1 = ", s) for s in goal.facts.values()):
            continue                                  # there is a plain rule already
        size = inner[m[1],]
        back: Poly = {k: c for k, c in (((m[1],), 1 / size), ((), -inner.get((), Fraction(0)) / size)) if c}
        at_back = re.sub(rf"(?<![\w.]){re.escape(m[1])}(?![\w])", f"({poly.show(back)})", m[3])
        lines.append(f"have rule_{m[2]} : ∀ {m[1]} : {kind[1]}, {m[2]} {m[1]} = {poly.show(poly.substitute(rest, m[1], back))} := by\n"
                     f"  intro {m[1]}\n  have now := {name} ({poly.show(back)})\n"
                     f"  rw [show {at_back} = {m[1]} by ring] at now\n  rw [now]\n  ring")
    return lines


def _sines(goal: Goal) -> list[str]:
    lines = []
    for sin, x in dict.fromkeys(re.findall(rf"((?:Real\.)?sin) ({_NAME})", goal.all)):
        above = next((part for part in goal.parts if re.fullmatch(rf"{re.escape(x)} < (?:Real\.pi|π)", part)), None)
        if above and f"0 < {x}" in goal.parts:
            lines.append(f"have pos_{x} : 0 < {sin} {x} := Real.sin_pos_of_pos_of_lt_pi ‹0 < {x}› ‹{above}›")
    return lines
