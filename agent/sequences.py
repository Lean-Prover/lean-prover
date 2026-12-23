"""Sequences given by a recurrence: compute the terms, see the pattern, prove it.

`a (n + 2) - a (n + 1) = a (n + 1) - a n` says little about `a 2010`, and no
tactic guesses what to prove by induction. The terms show it: they repeat, or
grow by the same amount each time. Lean then checks the induction.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from itertools import pairwise
from math import gcd, lcm
from typing import TYPE_CHECKING

from . import polynomials as poly
from . import sums
from .polynomials import Poly

if TYPE_CHECKING:
    from .strategies import Goal

MAX_PERIOD = 12
MAX_REMAINDERS = 60           # the longest period of remainders worth writing out
TERMS = 80
_NAME = r"[^\W\d][\w₀-₉']*"


def number(value: Fraction | int) -> Poly:
    return {(): Fraction(value)} if value else {}


@dataclass
class Sequence:
    """`rule : ∀ n ≥ first, left = right` relates a (n + low), …, a (n + high)."""

    name: str
    kind: str                 # its values are in ℕ, ℤ, ℚ, ℝ or ℂ
    rule: str
    guards: int               # conditions on n to prove when the rule is used
    variable: str
    first: int
    left: str
    right: str
    offsets: dict[str, int]   # how the rule writes an index, and what it adds to n
    start: int = 0
    known: tuple[str, ...] = ()        # hypotheses about single terms

    @property
    def high(self) -> int:
        return max(self.offsets.values())

    @property
    def order(self) -> int:
        return self.high - min(self.offsets.values())

    def terms(self, values: dict[int, Poly], modulus: int = 0) -> list[Poly]:
        """Terms from `start` on, for as long as they can be computed."""
        table = {i: values.get(i, {(f"{self.name} {i}",): Fraction(1)}) for i in range(self.start, self.start + self.order)}
        for i in range(self.start + self.order, self.start + (4 * MAX_REMAINDERS if modulus else TERMS)):
            try:
                table[i] = self._next(i, table, modulus)
            except (ValueError, KeyError, ZeroDivisionError):
                break
        return list(table.values())

    def _next(self, i: int, table: dict[int, Poly], modulus: int) -> Poly:
        n = i - self.high

        def meaning(name: str, arguments: list[Poly]) -> Poly:
            if name == self.variable and not arguments:
                return number(n)
            if name == self.name and len(arguments) == 1:
                index = poly.constant(arguments[0])
                return {("?",): Fraction(1)} if index == i else table[int(index)]
            if arguments:
                raise ValueError("another function")
            return {(name,): Fraction(1)}

        rest = poly.add(poly.evaluate(self.left, meaning), poly.evaluate(self.right, meaning), -1)
        times = rest.pop(("?",), Fraction(0))
        if not times or any("?" in m for m in rest):
            raise ValueError("the next term is not determined")
        value = poly.mul(number(-1 / times), rest)
        if self.kind in ("ℕ", "ℤ") and any(c.denominator > 1 for c in value.values()):
            raise ValueError("a division that leaves a remainder")
        if modulus:
            return number((poly.constant(value) or Fraction(0)) % modulus)
        if any(max(abs(c.numerator), c.denominator) > 10**60 for c in value.values()):
            raise ValueError("too large to show a pattern")
        return value


# ---- reading ----

def find(goal: Goal) -> list[tuple[Sequence, dict[int, Poly]]]:
    """The sequences of a goal, with the terms that hypotheses give."""
    found = []
    names = {name: m[1] for name, kind in goal.facts.items() if (m := re.fullmatch(r"ℕ → ([ℕℤℚℝℂ])", kind))}
    for name, kind in names.items():
        for fact, text in goal.facts.items():
            for part in [text] if text in goal.parts else [p for p in goal.parts if p in text and p.startswith("∀")]:
                seq = _read(name, kind, fact if part == text else f"‹{part}›", part)
                if seq:
                    values, seq.known = _values(goal, name)
                    seq.start = _start(seq, values)
                    found.append((seq, values))
    return found


def _read(name: str, kind: str, rule: str, text: str) -> Sequence | None:
    m = re.match(rf"∀ \(?({_NAME})(?: : ℕ\))?(?: ([≥>]) (\d+))?, ", text)
    if not m:
        return None
    n, body = m[1], text[m.end():]
    first, guards = (int(m[3]) + (m[2] == ">"), 1) if m[2] else (0, 0)
    while g := re.match(rf"(?:(\d+) ([≤<]) {n}|{n} ([≥>]) (\d+)) → ", body):
        first, guards = max(first, int(g[1] or g[4]) + ((g[2] or g[3]) in "<>")), guards + 1
        body = body[g.end():]
    sides = body.split(" = ")
    offsets = {}
    for index in re.findall(rf"(?<![\w.']){re.escape(name)} (\([^()]*\)|[\w₀-₉'↑]+)", body):
        at = re.fullmatch(rf"\(?{n}(?: ([+-]) (\d+))?\)?", index)
        if not at:
            return None
        offsets[index.strip("()")] = int((at[1] or "") + (at[2] or "0"))
    if len(sides) != 2 or len(set(offsets.values())) < 2 or re.search(r"[∧∨∑∏∃∀¬→↔]", body):
        return None
    return Sequence(name, kind, rule, guards, n, first, *sides, offsets)


def _values(goal: Goal, name: str) -> tuple[dict[int, Poly], tuple[str, ...]]:
    """`h : a 1 = 7` gives {1: 7}."""
    values, facts = {}, []
    for fact, text in goal.facts.items():
        for part in [text] if text in goal.parts else text.split(" ∧ "):
            sides = poly.relation(part, goal.field)
            if not sides or sides[1] != "=":
                continue
            for one, other in ((sides[0], sides[2]), (sides[2], sides[0])):
                m = re.fullmatch(rf"{re.escape(name)} (\d+)", next(iter(one), ("",))[0]) if len(one) == 1 and all(len(x) == 1 for x in one) else None
                if m and set(one.values()) == {1} and not any(v.startswith(f"{name} ") for x in other for v in x):
                    values[int(m[1])] = other
                    facts.append(fact if part == text else f"‹{part}›")
                    break
    return values, tuple(dict.fromkeys(facts))


def _start(seq: Sequence, values: dict[int, Poly]) -> int:
    """The first index from which on enough terms are given to compute the others."""
    first = max(0, seq.first + min(seq.offsets.values()))
    return next((i for i in range(first, first + 5) if all(i + j in values for j in range(seq.order))), first)


# ---- patterns ----

@dataclass
class Pattern:
    """`text(i)` is the value of a (period * k + start + i), and `value(i)` that of a (start + i)."""

    period: int
    text: Callable[[int], str]
    value: Callable[[int], Poly]
    below: Callable[[int], str] | None = None         # what `text(i)` divides by


def _polynomial(values: list[Poly], most: int) -> list[Poly] | None:
    """The coefficients c with values[k] = c₀ + c₁ (k choose 1) + c₂ (k choose 2) + …"""
    row, out = values, []
    for _ in range(most + 1):
        out.append(row[0])
        row = [poly.add(b, a, -1) for a, b in pairwise(row)]
        if len(row) < 2:
            return None
        if not any(row):
            return out
    return None


def _at(coefficients: list[Poly], x: Poly) -> Poly:
    total, choose = {}, poly.ONE
    for i, c in enumerate(coefficients):
        total = poly.add(total, poly.mul(c, choose))
        choose = poly.mul(poly.mul(choose, poly.add(x, number(-i))), number(Fraction(1, i + 1)))
    return total


def pattern(terms: list[Poly], kind: str, k: str) -> Pattern | None:
    """What the terms have in common: they repeat, or are given by a short formula."""
    k = k if kind == "ℕ" else f"({k} : {kind})"
    step: Poly = {(k,): Fraction(1)}

    def fits(p: Poly) -> bool:         # no subtraction in ℕ, no fractions in ℕ and ℤ
        return kind not in ("ℕ", "ℤ") or all(c.denominator == 1 and (c > 0 or kind == "ℤ") for c in p.values())

    for period in range(1, MAX_PERIOD + 1):
        if len(terms) < 4 * period:
            break
        classes = [_polynomial(terms[j::period], 3 if period == 1 else 1) for j in range(period)]
        if None in classes:
            continue

        def form(i: int, x: Poly, period: int = period, classes: list = classes) -> Poly:
            return _at(classes[i % period], poly.add(x, number(i // period)))

        if all(fits(form(i, step)) for i in range(2 * period)):
            return Pattern(period, lambda i, form=form: poly.show(form(i, step)), lambda i, form=form: form(i, {}))
    numbers = [poly.constant(t) for t in terms]
    if len(terms) < 5 or None in numbers or kind in ("ℕ", "ℤ"):
        return None
    if all(numbers) and (inverse := _polynomial([number(1 / x) for x in numbers], 1)):
        parts = [c for p in inverse for c in p.values()]
        top = Fraction(lcm(*(c.denominator for c in parts)), gcd(*(c.numerator for c in parts)))

        def below(i: int, x: Poly) -> Poly:
            return poly.mul(number(top), _at(inverse, poly.add(x, number(i))))

        return Pattern(1, lambda i: f"{poly.show(number(top), atom=True)} / ({poly.show(below(i, step))})",
                       lambda i: number(top / poly.constant(below(i, {}))), lambda i: poly.show(below(i, step)))
    steps = [b - a for a, b in pairwise(numbers)]
    ratio = steps[1] / steps[0] if steps[0] else Fraction(0)
    if ratio in (0, 1) or any(b != a * ratio for a, b in pairwise(steps)):
        return None
    size = steps[0] / (ratio - 1)
    power = f"({poly.show(number(ratio))} : {kind}) ^ {k.strip('()').split(' ')[0]}"
    return Pattern(1, lambda i: poly.show(poly.add(number(numbers[0] - size), {(f"({power})",): size * ratio**i})),
                   lambda i: number(numbers[0] - size + size * ratio**i))


# ---- proofs ----

def _part(i: int, count: int) -> str:
    """How to reach the i-th of `count` facts joined with ∧."""
    return "" if count == 1 else ".2" * i + (".1" if i < count - 1 else "")


def _joined(numbers: range) -> str:
    return "⟨" + ", ".join(f"val{i}" for i in numbers) + "⟩" if len(numbers) > 1 else f"val{numbers[0]}"


def _take(numbers: range, proof: str) -> str:
    """Names the facts that a proof of their conjunction gives."""
    return f"{'obtain' if len(numbers) > 1 else 'have'} {_joined(numbers)} := {proof}"


class _Induction:
    """Proves `says(i)`, a statement about a (period * k + start + i), for every k."""

    def __init__(self, seq: Sequence, period: int, k: str, says: Callable[[int], str], close: str) -> None:
        self.seq, self.period, self.k, self.says, self.close = seq, period, k, says, close

    def index(self, i: int, k: str = "") -> str:
        base = k or self.k
        base = base if self.period == 1 else f"{self.period} * ({k})" if k else f"{self.period} * {self.k}"
        return f"{base} + {self.seq.start + i}" if self.seq.start + i else base

    def rule(self, i: int) -> str:
        """What the recurrence says about the i-th term, its indices written as everywhere else here."""
        seq, n = self.seq, self.index(i - self.seq.high)
        name, variable = re.escape(seq.name), re.escape(seq.variable)
        text = re.sub(rf"(?<![\w.']){name} (\([^()]*\)|{variable}(?![\w₀-₉'.]))",
                      lambda m: f"{seq.name} ({self.index(i - seq.high + seq.offsets[m[1].strip('()')])})", f"{seq.left} = {seq.right}")
        return re.sub(rf"(?<![\w.']){variable}(?![\w₀-₉'])", f"({n})", text)

    def lines(self) -> list[str]:
        order, period, k, seq = self.seq.order, self.period, self.k, self.seq
        given = [f"{self.says(i)}" for i in range(order)]
        new = range(order, order + period)
        out = [f"have step : ∀ {k} : ℕ, {' → '.join(given)} → ({' ∧ '.join(self.says(i) for i in new)}) := by",
               f"  intro {k} {' '.join(f'val{i}' for i in range(order))}"]
        for i in new:
            n = self.index(i - seq.high)
            shapes = {(n + at[len(seq.variable):], self.index(i - seq.high + add)) for at, add in seq.offsets.items()}
            same = ", ".join(f"show {a} = {b} from by omega" for a, b in sorted(shapes) if a != b)
            use = f"{seq.rule} ({n}){' (by omega)' * seq.guards}"
            # `n + 5 - 1` is `n + 4` by definition: much faster than one `omega` for each index.
            out += [f"  have val{i} : {self.says(i)} := by",
                    "    first", f"    | have now : {self.rule(i)} := {use}",
                    f"    | (have now := {use}; try simp only [{same}] at now)" if same else f"    | have now := {use}",
                    self.close.format(before=", ".join(before := [f"val{j}" for j in range(i - order, i)]), facts=" ".join(before))]
        out.append(f"  exact {_joined(new)}")
        holes = "⟨" + ", ".join(["?_"] * order) + "⟩" if order > 1 else "?_"
        base = f"norm_num [{', '.join(seq.known)}]" if seq.known else "norm_num"
        out += [f"have key : ∀ {k} : ℕ, {' ∧ '.join(given)} := by", f"  intro {k}", f"  induction {k} with",
                f"  | zero => refine {holes} <;> {base}",
                f"  | succ {k} ih =>",
                f"    {_take(range(order), 'ih')}",
                f"    {_take(new, ' '.join(['step', k, *(f'val{i}' for i in range(order))]))}",
                f"    refine {holes}"]
        for j in range(order):
            a, b = self.index(j, f"{k} + 1"), self.index(j + period)
            same = f"show {a} = {b} from by first | rfl | omega, " if a != b else ""
            out.append(f"    · simp only [{same}val{j + period}]\n      try (push_cast; ring)")
        return out

    def at(self, i: int, k: str) -> str:
        """The proof of `says(i)` for one k, with i < period."""
        order = self.seq.order
        if i < order:
            return f"(key {k}){_part(i, order)}"
        given = " ".join(f"(key {k}){_part(j, order)}" for j in range(order))
        return f"(step {k} {given}){_part(i - order, self.period)}"


def _free(goal: Goal, name: str = "k") -> str:
    while re.search(rf"(?<![\w.']){name}(?![\w'])", goal.all) or name in goal.facts or name in goal.variables:
        name += "'"
    return name


def scripts(goal: Goal) -> list[str]:
    """Proofs by the pattern of a sequence, for goals about single terms."""
    out = []
    for seq, values in find(goal)[:3]:
        out += [s for s in (_by_formula(goal, seq, values), _by_remainders(goal, seq, values), _for_all(goal, seq, values)) if s]
    return out


def _indices(goal: Goal, seq: Sequence) -> list[int]:
    found = re.findall(rf"(?<![\w.']){re.escape(seq.name)} (\d+)(?![\w.'])", goal.all)
    return [n for n in dict.fromkeys(map(int, found)) if n >= seq.start + seq.order][:8]


def _by_formula(goal: Goal, seq: Sequence, values: dict[int, Poly]) -> str | None:
    wanted, k = _indices(goal, seq), _free(goal)
    if not wanted:
        return None
    shape = pattern(seq.terms(values), seq.kind, k)
    if not shape:
        return None
    index = _Induction(seq, shape.period, k, lambda i: "", "").index
    close = ("    simp only [{before}] at now\n    push_cast at now ⊢\n"
             "    first | (refine now.trans ?_; norm_num; done) | linarith | (rw [now]; norm_num; done) | (rw [now]; field_simp; ring; done)")
    if shape.below:
        size = range(seq.order + 1)
        close = "\n".join([*(f"    have pos{i} : (0 : {seq.kind}) < {shape.below(i)} := by positivity" for i in size), close])
        close += f" | (clear * - now {' '.join(f'pos{i}' for i in size)}; grind)"
    proof = _Induction(seq, shape.period, k, lambda i: f"{seq.name} ({index(i)}) = {shape.text(i)}", close)
    lines, names = proof.lines(), []
    for n in wanted:
        turn, i = divmod(n - seq.start, shape.period)
        names.append(f"at{n}")
        lines.append(f"have at{n} : {seq.name} {n} = {poly.show(shape.value(n - seq.start))} := by\n  have now := {proof.at(i, str(turn))}\n"
                     "  first | exact now | (norm_num at now ⊢; linarith) | (norm_num at now ⊢; exact now)")
    used = ", ".join(names)
    lines.append(f"first\n| linarith\n| (simp only [{used}]; norm_num; done)\n| (simp only [{used}]; decide +kernel)\n"
                 f"| (norm_num [{used}] at *; linarith)\n| (simp only [{used}] at *; norm_num at *; nlinarith)")
    return goal.split + "\n".join(lines)


def _for_all(goal: Goal, seq: Sequence, values: dict[int, Poly]) -> str | None:
    """`u n = 2 ^ (n + 1) - (n + 2)` for every n. In ℕ that is proved without
    the subtraction: `u n + (n + 2) = 2 * 2 ^ n` goes through an induction."""
    places = re.findall(rf"(?<![\w.']){re.escape(seq.name)} (\([^()]+\)|[^\W\d][\w₀-₉']*)", goal.target)
    numbers = [poly.constant(t) for t in seq.terms(values)[:sums.POINTS]]
    if not places or goal.target.startswith(("∀", "∃")) or seq.start or seq.order > 2 or seq.kind == "ℂ" or None in numbers or len(numbers) < sums.POINTS:
        return None
    found = sums.fit(numbers)
    if not found or found[1]:
        return None
    k, size = _free(goal), lcm(*(c.denominator for _, c in found[0]))
    whole = seq.kind in ("ℕ", "ℤ")
    plus = [(x, c * size) for x, c in found[0] if c > 0] if whole else found[0]
    minus = [(x, -c * size) for x, c in found[0] if c < 0] if whole else []

    def says(n: str) -> str:
        left = f"{f'{size} * ' if whole and size > 1 else ''}{seq.name} {n}{f' + ({sums.show(minus, n, seq.kind)})' if minus else ''}"
        return f"{left} = {sums.show(plus, n, seq.kind)}"

    both = seq.order == 2                    # then the induction needs two terms in a row
    claim = f"{says(k)} ∧ {says(f'({k} + 1)')}" if both else says(k)
    index = k if seq.high == seq.order else f"({k} + {seq.order - seq.high})"
    first, split = f"norm_num [{', '.join(seq.known)}]" if seq.known else "norm_num", "    obtain ⟨old, ih⟩ := ih\n    refine ⟨ih, ?_⟩"
    at = "now ih old" if both else "now ih"
    lines = [f"have key : ∀ {k} : ℕ, {claim} := by", f"  intro {k}", f"  induction {k} with",
             f"  | zero => {'constructor <;> ' if both else ''}{first}", f"  | succ {k} ih =>",
             f"    have now := {seq.rule} {index}{' (by omega)' * seq.guards}", *([split] if both else []), "    first",
             "    | (simp only [pow_succ] at *; omega)", f"    | (ring_nf at {at} ⊢; omega)", f"    | (push_cast; ring_nf at {at} ⊢; linarith)",
             f"    | (rw [now, ih]; push_cast; {'simp only [old]; ' if both else ''}ring)", "    | (push_cast at *; nlinarith)"]
    lines += [f"have at{i} := {f'(key {place}).1' if both else f'key {place}'}" for i, place in enumerate(dict.fromkeys(places))]
    ends = ("omega", "(simp only [pow_succ] at *; omega)", "linarith", "(simp only [pow_succ] at *; push_cast at *; linarith)", "nlinarith", "grind")
    return goal.split + "\n".join([*lines, "first", *(f"| {end}" for end in ends)])


def _by_remainders(goal: Goal, seq: Sequence, values: dict[int, Poly]) -> str | None:
    """`t n % 7` repeats when `t` is given by sums of earlier terms."""
    moduli = [int(a or b) for a, b in re.findall(rf"{re.escape(seq.name)} [^%]*% (\d+)|(?<![\w.])(\d+) ∣[^∣]*{re.escape(seq.name)} ", goal.target)]
    if not moduli or seq.kind not in ("ℕ", "ℤ") or not 1 < moduli[0] <= 1000 or not all(
            seq.start + i in values and poly.constant(values[seq.start + i]) is not None for i in range(seq.order)):
        return None
    m, order = moduli[0], seq.order
    terms = [int(poly.constant(t)) % m for t in seq.terms({i: number(poly.constant(v) % m) for i, v in values.items()
                                                           if poly.constant(v) is not None}, m)]
    period = next((p for p in range(1, MAX_REMAINDERS + 1) if len(terms) > 2 * p + order and terms[p:2 * p + order] == terms[:p + order]), None)
    if period is None or seq.start:
        return None
    k = _free(goal)
    index = _Induction(seq, period, k, lambda i: "", "").index
    # `omega` gets slow when it has to look at every earlier term.
    close = "    clear * - now {facts}\n    omega"
    proof = _Induction(seq, period, k, lambda i: f"{seq.name} ({index(i)}) % {m} = {terms[i % period]}", close)
    lines, count = proof.lines(), 0
    for name in dict.fromkeys(re.findall(rf"(?<![\w.']){re.escape(seq.name)} ([\w₀-₉']+)", goal.target)):
        if name.isdigit():
            turn, i = divmod(int(name), period)
            lines.append(f"have at{name} : {seq.name} {name} % {m} = {terms[i]} := {proof.at(i, str(turn))}")
            count += 1
            continue
        for part in goal.parts:
            rest = re.fullmatch(rf"{re.escape(name)} (?:≡ (\d+) \[MOD (\d+)\]|% (\d+) = (\d+))", part)
            if not rest or int(rest[2] or rest[3]) % period:
                continue
            i = int(rest[1] or rest[4]) % period
            at = f"{period} * ({name} / {period})" + (f" + {i}" if i else "")
            lines.append(f"have at_{name} : {seq.name} {name} % {m} = {terms[i]} := by\n"
                         f"  have same : {name} = {at} := by\n    simp only [Nat.ModEq] at *\n    omega\n"
                         f"  rw [same]\n  exact {proof.at(i, f'({name} / {period})')}")
            count += 1
            break
    return goal.split + "\n".join([*lines, "omega"]) if count else None
