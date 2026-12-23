"""Proofs whose numbers are computed first: squares, coefficients, roots, values.

A tactic such as `nlinarith` closes a goal once it is told the right squares.
What to tell it follows from the goal by exact arithmetic, so it does not have
to be guessed. Lean checks the result like any other proof.
"""

from __future__ import annotations

import re
from fractions import Fraction
from math import gcd, isqrt, prod
from typing import TYPE_CHECKING

from . import polynomials as poly
from . import rules
from .polynomials import Poly

if TYPE_CHECKING:
    from .strategies import Goal

# ---- polynomials ----

def inside(text: str, symbol: str) -> list[str]:
    """What stands under every `√` or between every pair of `|`."""
    if symbol == "|":
        return list(dict.fromkeys(re.findall(r"\|([^|∣]+)\|", text)))
    found = []
    for m in re.finditer(r"√(\()?", text):
        if not m[1]:
            found.append(re.match(r"[\w.]+", text[m.end():])[0] if re.match(r"[\w.]+", text[m.end():]) else "")
            continue
        depth, end = 1, m.end()
        while end < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[end], 0)
            end += 1
        found.append(text[m.end():end - 1])
    return [x for x in dict.fromkeys(found) if x]


_FINISH = "first | linarith | (norm_num at *; done) | nlinarith | (simp_all; done)"


class _System:
    """The equations and inequalities of a goal, as polynomials.

    Equations that say what a variable is are used up: `steps` puts its value
    in everywhere, and the others no longer mention it."""

    def __init__(self, goal: Goal, kind: str = "") -> None:
        self.goal, self.steps = goal, []
        self.values: list[tuple[str, Poly]] = []
        self.kind = kind or ("Int" if goal.field == "ℤ" else goal.field)      # of the variables that live there
        self.target = poly.relation(goal.target, goal.field)
        found = [r for part in goal.parts if (r := poly.relation(part, goal.field)) and not (kind == "Nat" and " - " in part)]
        self.equations = [poly.add(a, b, -1) for a, sign, b in found if sign == "="]
        self.bounds = [poly.add(b, a, -1) for a, sign, b in found if sign != "="]      # each ≥ 0
        self.rest = poly.add(self.target[2], self.target[0], -1) if self.target else {}
        for _ in range(4):
            if not self._use_one():
                break

    def _use_one(self) -> bool:
        for e in self.equations:
            for v in poly.variables(e):
                if (v,) not in e or sum(v in m for m in e) > 1 or self.goal.variables.get(v) != self.kind:
                    continue
                value = poly.mul({(): -1 / e[v,]}, {m: c for m, c in e.items() if m != (v,)})
                if self.goal.field == "ℤ" and any(c.denominator > 1 or (c < 0 and self.kind == "Nat") for c in value.values()):
                    continue
                self.steps.append(f"obtain rfl : {v} = {poly.show(value)} := by linarith")
                self.values.append((v, value))
                self.equations = [poly.substitute(x, v, value) for x in self.equations if x is not e]
                self.bounds = [poly.substitute(x, v, value) for x in self.bounds]
                self.rest = poly.substitute(self.rest, v, value)
                return True
        return False

    def reduced(self, p: Poly) -> Poly:
        """p with the values put in that the steps found."""
        for v, value in self.values:
            p = poly.substitute(p, v, value)
        return p

    def script(self, *lines: str) -> str:
        return self.goal.split + "\n".join([*self.steps, *lines])

    def show(self, p: Poly) -> str:
        """In the field where the goal lives: a natural number needs a cast."""
        cast = {v: f"({v} : {self.goal.field})" for v, k in self.goal.variables.items() if k == "Nat"}
        return poly.show({tuple(cast.get(v, v) for v in m): c for m, c in p.items()})


def families(goal: Goal) -> list[list[str]]:
    return [family(goal) for family in (_polynomials, _quotients, _exponents, _members, _integers, _least, _solutions, _zero_sets, _roots, _instances, _formulas,
                                        _contradiction)]


def _polynomials(goal: Goal) -> list[str]:
    """Squares and coefficients."""
    if not goal.field:
        return []
    try:
        system = _System(goal)
        return [*_sum_of_squares(system), *_certificates(goal), *_zeros(system)]
    except ValueError:                 # it grows too large
        return []


def _sum_of_squares(system: _System) -> list[str]:
    """For `p ≤ q` with q - p quadratic: the squares it consists of."""
    if not system.target or system.target[1] == "=" or system.goal.field == "ℂ":
        return []
    if poly.degree(system.rest) < 2 and system.steps and not system.equations:
        return [system.script("linarith")]
    # What the hypotheses give is taken off first, in case the rest is not a sum of squares.
    pairs = [poly.mul(a, b) for i, a in enumerate(system.bounds[:5]) for b in system.bounds[i:5]]
    sizes = [Fraction(n, 2) for n in (1, 2, 4, 6, 8, 12)]
    given = [(e, sign * size) for e in system.equations[:4] for size in sizes for sign in (1, -1)]
    given += [(bound, size) for bound in [*system.bounds, *pairs] for size in sizes]
    for fact, size in [({}, 1), *given]:
        found = poly.squares(poly.add(system.rest, fact, -size))
        if found and found[1] >= 0:
            hints = ", ".join(f"sq_nonneg ({system.show(poly.whole(form))})" for form in found[0])
            return [system.script(f"nlinarith [{hints}]")]
    return []


def _certificates(goal: Goal) -> list[str]:
    """`p = q` or `d ∣ p` as a combination of the equations at hand."""
    facts = [(f if s in goal.parts else f"‹{part}›", poly.add(r[0], r[2], -1))
             for f, s in goal.facts.items() for part in ([s] if s in goal.parts else [p.strip() for p in s.split("∧")])
             if part in goal.parts and (r := poly.relation(part, goal.field)) and r[1] == "="][:6]
    if "Complex.I" in goal.all:
        facts.append(("Complex.I_sq", {("Complex.I", "Complex.I"): Fraction(1), (): Fraction(1)}))
    for x in list(dict.fromkeys(re.findall(r"(?<![\w'])(?:sin|cos) ([\w₀-₉']+|\([^()]*\))", goal.all)))[:3] if goal.field == "ℝ" else ():
        real = "Real." if "Real." in goal.all else ""
        if (one := poly.parse(f"{real}sin {x} ^ 2 + {real}cos {x} ^ 2 - 1", "ℝ")):
            facts.append((f"Real.sin_sq_add_cos_sq {x}", one))
    for x in inside(goal.all, "√")[:3] if goal.field == "ℝ" else ():
        if (one := poly.parse(f"√({x}) ^ 2 - ({x})", "ℝ")):
            facts.append((f"Real.sq_sqrt (show (0 : ℝ) ≤ {x} by first | positivity | linarith)", one))
    divides = re.fullmatch(r"(.+) ∣ (.+)", goal.target)
    witness = _linear_in(goal) if "Nat" not in goal.variables.values() else None
    if witness:
        divisor, target = witness
        free = [(divisor, max(2, poly.degree(target) - poly.degree(divisor)))]
        divides = True
    elif divides:
        sides = [poly.parse(side, goal.field) for side in divides.groups()]
        if None in sides or goal.field != "ℤ" or "Nat" in goal.variables.values():
            return []
        divisor, target = sides
        free = [(divisor, max(0, poly.degree(target) - poly.degree(divisor)))]
    else:
        target = poly.relation(goal.target, goal.field)
        if not target or target[1] != "=" or not facts or "Nat" in goal.variables.values():
            return []
        target, free = poly.add(target[0], target[2], -1), []
    for up_to in (0, 1, 2):
        found = poly.combination(target, [*free, *((p, up_to) for _, p in facts)])
        if found is None or (goal.field == "ℤ" and any(c.denominator > 1 for p in found for c in p.values())):
            continue
        used = " + ".join(f"({poly.show(c)}) * {name}" for c, (name, _) in zip(found[len(free):], facts, strict=True) if c)
        proof = f"linear_combination {used}" if used else "ring"
        return [f"{goal.split}exact ⟨{poly.show(found[0])}, by {proof}⟩" if divides else f"{goal.split}{proof}"]
    return []


def _linear_in(goal: Goal) -> tuple[Poly, Poly] | None:
    """For `∃ d, b ^ 2 = a ^ 2 * d`: a² and b², so that the first divides the second."""
    target = re.sub(r"^Even (\S+|\(.+\))$", r"∃ r', \1 = r' + r'", re.sub(r"^Odd (\S+|\(.+\))$", r"∃ r', \1 = 2 * r' + 1", goal.target))
    m = re.fullmatch(r"∃ ([\w₀-₉']+), ([^∧∨∃∀]+)", target)
    found = poly.relation(m[2], goal.field) if m else None
    if not found or found[1] != "=" or not goal.field:
        return None
    e, d = poly.add(found[0], found[2], -1), m[1]
    if any(n.count(d) > 1 for n in e) or not (by := {tuple(v for v in n if v != d): c for n, c in e.items() if d in n}):
        return None
    return by, {n: -c for n, c in e.items() if d not in n}


def _quotients(goal: Goal) -> list[str]:
    """`∃ m, n ^ 2 = 4 * m + 1` with n = 2 * k + 1, `Odd (n ^ 2)` or `a ∣ b`:
    a division, once the variables that are known are put in."""
    whole = "Nat" in goal.variables.values()
    if goal.field in ("", "ℂ") or (whole and (" - " in goal.target or set(goal.variables.values()) != {"Nat"})):
        return []
    divides = re.fullmatch(r"([^∀∃]+) ∣ ([^∀∃]+)", goal.target)
    pair = [poly.parse(side, goal.field) for side in divides.groups()] if divides else _linear_in(goal)
    if not pair or None in pair:
        return []
    try:
        system = _System(goal, "Nat" if whole else "")
        divisor, target = (system.reduced(p) for p in pair)
        found = poly.combination(target, [(divisor, max(0, poly.degree(target) - poly.degree(divisor)))]) if divisor else None
    except ValueError:                 # it grows too large
        return []
    if found is None or (goal.field == "ℤ" and any(c.denominator > 1 or (whole and c < 0) for c in found[0].values())):
        return []
    return [system.script(f"exact ⟨{poly.show(found[0])}, by ring⟩")]


def _zeros(system: _System) -> list[str]:
    """Equations that have few solutions: a product, or a sum of squares, that is zero."""
    out = []
    if system.goal.field == "ℂ":
        return []
    for e in system.equations[:4]:
        for p in (e, poly.mul({(): Fraction(-1)}, e)):
            found = poly.squares(p) if len(poly.variables(p)) > 1 else None
            if found and found[1] == 0:
                forms = [system.show(poly.whole(form)) for form in found[0]]
                hints = ", ".join(f"sq_nonneg ({form})" for form in forms)
                zero = [f"have k{i} : {form} = 0 := pow_eq_zero_iff two_ne_zero |>.mp (by nlinarith [{hints}] : ({form}) ^ 2 = 0)"
                        for i, form in enumerate(forms)]
                out.append(system.script(*zero, "first | linarith | nlinarith | (constructor <;> linarith)"))
        found = poly.roots(e) if e else None
        v = next(iter(poly.variables(e)), "")
        if not found or not found[0] or system.goal.variables.get(v) != system.kind:
            continue
        values, left = found
        factors = [f"({poly.show({(v,): Fraction(1), (): -r} if r else {(v,): Fraction(1)})})" for r in values]
        cases = [f"· obtain rfl : {v} = {poly.show({(): r} if r else {})} := by linarith\n  {_FINISH}" for r in values]
        if poly.degree(left):
            factors.append(f"({poly.show(left)})")
            square = poly.squares(left) or poly.squares(poly.mul({(): Fraction(-1)}, left))
            hints = ", ".join(f"sq_nonneg ({poly.show(poly.whole(f))})" for f in square[0]) if square else f"sq_nonneg {v}"
            cases.append(f"· nlinarith [{hints}]")
        pattern = "k"
        for _ in factors[1:]:
            pattern = f"({pattern}) | k" if "|" in pattern else f"{pattern} | k"
        split = [f"simp only [_root_.mul_eq_zero] at key\nrcases key with {pattern}"] if len(factors) > 1 else ["have k := key"]
        out.append(system.script(f"have key : {' * '.join(factors)} = 0 := by nlinarith", *split, *cases))
    return out


# ---- unknown exponents ----

def _root(numbers: list[Fraction]) -> tuple[int, list[int]] | None:
    """The base g and exponents with numbers[i] = g ^ exponents[i]."""
    shapes = []
    for number in numbers:
        shape: dict[int, int] = {}
        for part, sign in ((number.numerator, 1), (number.denominator, -1)):
            p = 2
            while part > 1 and p < 10_000:
                while part % p == 0:
                    shape[p] = shape.get(p, 0) + sign
                    part //= p
                p += 1
            if part > 1:
                return None
        shapes.append(shape)
    first = next((s for s in shapes if s), None)
    if first is None:
        return None
    size = gcd(*first.values())
    base = {p: k // size for p, k in first.items()}
    if min(base.values()) < 0:
        base = {p: -k for p, k in base.items()}
    if min(base.values()) < 0:
        return None
    lead = next(iter(base))
    powers = [s.get(lead, 0) // base[lead] for s in shapes]
    if any({p: k * n for p, k in base.items() if n} != s for s, n in zip(shapes, powers, strict=True)):
        return None
    return prod(p**k for p, k in base.items()), powers


def _log_of(number: Fraction, g: int, k: int) -> str:
    """Proves `Real.log number = k * Real.log g`."""
    if number == g:
        return "ring"
    return f"rw [show ({poly.show({(): number})} : ℝ) = {g} ^ ({k} : ℤ) by norm_num, Real.log_zpow] <;> norm_num"


def _exponents(goal: Goal) -> list[str]:
    """`4 ^ x = 8 * 2 ^ y`: take logarithms, and an equation between the exponents is left."""
    field = "ℝ"
    lines, count = [], 0
    for part in goal.parts:
        if "^" not in part or not (found := poly.relation(part, field)) or found[1] != "=":
            continue
        difference = poly.add(found[0], found[2], -1)
        if len(difference) != 2:
            continue
        (one, a), (two, b) = difference.items()
        if a * b > 0:
            continue
        # one = size * two, each a product of powers with known bases
        size, powers = -b / a, []
        for name in (*one, *two):
            m = re.fullmatch(r"\((\d+(?: / \d+)?) : ℝ\) \^ (.+)", name)
            exponent = poly.parse(m[2], field) if m else None
            if not m or exponent is None:
                break
            powers.append((name, Fraction(m[1].replace(" ", "")), m[2], exponent))
        else:
            root = _root([size, *(base for _, base, _, _ in powers)])
            if not powers or root is None:
                continue
            g, (extra, *ks) = root
            i, count = count, count + 1
            whole = {v for v, k in goal.variables.items() if k in ("Nat", "Int")}
            log, total, logs = f"Real.log {g}", {(): Fraction(-extra)} if extra else {}, []
            for j, ((name, base, text, exponent), k) in enumerate(zip(powers, ks, strict=True)):
                exponent = {tuple(f"({v} : ℝ)" if v in whole else v for v in m): c for m, c in exponent.items()}
                value = poly.mul({(): Fraction(k)}, exponent)
                total = poly.add(total, value, 1 if j < len(one) else -1)
                number = poly.show({(): base})
                logs += [f"have b{i}_{j} : Real.log ({number} : ℝ) = {k} * {log} := by\n  {_log_of(base, g, k)}",
                         (f"have l{i}_{j} : Real.log ({name}) = ({poly.show(value)}) * {log} := by\n"
                         f"  have := Real.log_rpow (show (0 : ℝ) < {number} by norm_num) ({text})\n"
                         f"  first | linear_combination this + ({poly.show(exponent)}) * b{i}_{j}\n"
                         f"        | linear_combination Real.log_pow (n := {text.replace('↑', '')}) (x := {number}) + ({poly.show(exponent)}) * b{i}_{j}")]
            number = f"({poly.show({(): size})} : ℝ)"
            left = " * ".join(f"({name})" for name in one) or "1"
            right = " * ".join([number, *(f"({name})" for name in two)])
            splits = ", ".join(["Real.log_mul (by positivity) (by positivity)"] * (max(len(one), 1) + len(two) - 1))
            lines += [(f"have e{i} : {left} = {right} := by\n  first | linarith | (norm_num at *; linarith)"
                      f" | (have := ‹{part}›; push_cast at *; exact_mod_cast (by linarith : _ = _))"),
                      *logs,
                      f"have s{i} : Real.log {number} = {extra} * {log} := by\n  {_log_of(size, g, extra)}",
                      f"have t{i} := congrArg Real.log e{i}",
                      *([f"rw [{splits}] at t{i}"] if splits else []),
                      f"simp only [{', '.join(f'l{i}_{j}' for j in range(len(powers)))}, s{i}, Real.log_one] at t{i}",
                      f"have g{i} : 0 < {log} := Real.log_pos (by norm_num)",
                      (f"have key{i} : {poly.show(total)} = 0 :=\n"
                      f"  (_root_.mul_eq_zero.mp (by linarith : ({poly.show(total)}) * {log} = 0)).resolve_right g{i}.ne'")]
    if not lines:
        return []
    keys = ", ".join(f"key{i}" for i in range(count))
    m = re.fullmatch(r"([\w₀-₉']+) = (.+)", goal.target)
    if m and goal.variables.get(m[1]) in ("Nat", "Int"):
        finish = f"have : ({m[1]} : ℝ) = {m[2]} := by linarith\nexact_mod_cast this"
    else:
        finish = f"first | linarith | nlinarith [{keys}] | (norm_num; linarith)"
    return [goal.split + "\n".join([*lines, finish])]


# ---- sets given by a rule ----

def _without_roots(rule: str, n: str) -> tuple[list[str], str]:
    """`√↑n < 7 / 2` says that `4 * n < 49`: proofs of that, and the rule in natural numbers."""
    lines = []
    for m in list(re.finditer(rf"(?:(\d+)(?: / (\d+))? ([<≤]) )?√↑{n}(?: ([<≤]) (\d+)(?: / (\d+))?)?", rule)):
        below, by, sign, sign2, above, by2 = m.groups()
        if bool(sign) == bool(sign2):
            continue
        p, q = int(below or above) ** 2, int(by or by2 or 1) ** 2
        times = f"{q} * {n}" if q > 1 else n
        lemma = {("<", True): "Real.lt_sqrt (by norm_num)", ("≤", True): "Real.le_sqrt' (by norm_num)",
                 ("<", False): "Real.sqrt_lt' (by norm_num)", ("≤", False): "Real.sqrt_le_left (by norm_num)"}[sign or sign2, bool(sign)]
        whole = f"{p} {sign} {times}" if sign else f"{times} {sign2} {p}"
        real = f"(({p} : ℕ) : ℝ) {sign} ({times} : ℕ)" if sign else f"(({times} : ℕ) : ℝ) {sign2} ({p} : ℕ)"
        lines.append(f"  have c{len(lines)} : {m[0].replace(f'√↑{n}', f'√({n} : ℝ)')} ↔ {whole} := by\n    rw [{lemma}]\n"
                     f"    constructor <;> intro h\n"
                     f"    · have g : {real} := (by push_cast; linarith)\n      exact_mod_cast g\n"
                     f"    · have g : {real} := (by exact_mod_cast h)\n      push_cast at g\n      linarith\n")
        rule = rule.replace(m[0], whole)
    return lines, rule


def _integers(goal: Goal) -> list[str]:
    """`∀ x, x ∈ s ↔ |x + 4| < 9` for a set of integers: which these are is found by trying."""
    for name, fact in goal.facts.items():
        m = re.fullmatch(r"∀ \(?([\w₀-₉']+)(?: : ℤ\)?)?, \1 ∈ ([\w₀-₉']+) ↔ (.+)", fact)
        if not m or not goal.wants(m[2]) or goal.facts.get(m[2]) != "Finset ℤ":
            continue
        x, s, rule = m.groups()
        size = 3 * max((int(n) for n in re.findall(r"(?<![\w.])\d+(?![\w.])", rule)), default=0) + 10
        test = rules.read(rule, "ℤ")
        if size > 5000 or not test or test.names != {x}:
            continue
        try:
            found = [n for n in range(-size, size + 1) if test.holds({x: n})]
        except ValueError:
            continue
        if not found or found[0] == -size or found[-1] == size:
            continue                                   # it may go on
        low, high = found[0], found[-1]
        inside = f"Finset.Icc ({low}) {high}" if len(found) == high - low + 1 else f"Finset.filter (fun {x} : ℤ => {rule}) (Finset.Icc ({low}) {high})"
        return [(f"have same : {s} = {inside} := by\n  ext {x}\n  simp only [{name}, Finset.mem_filter, Finset.mem_Icc, abs_lt, abs_le, lt_abs, le_abs]\n"
                 f"  first | omega | (constructor <;> intro h <;> first | omega | (constructor <;> nlinarith) | nlinarith | grind) | grind\n"
                 f"rw [same]\n{close}") for close in ("first | rfl | decide +kernel | simp",)]
    return []


def _members(goal: Goal) -> list[str]:
    """`∀ n, n ∈ S ↔ …`: go through the numbers the rule allows."""
    out = []
    for name, fact in goal.facts.items():
        m = re.fullmatch(r"∀ \(?([\w₀-₉']+)(?: : ℕ\)?)?, \1 ∈ ([\w₀-₉']+) ↔ (.+)", fact)
        if not m or not goal.wants(m[2]):
            continue
        n, s, rule = m.groups()
        lines, rule = _without_roots(rule, n)
        divided = {x: v for x in re.findall(rf"(?<![\w.]){n} ∣ ([^∧∨¬→↔()]+?)(?= [∧∨→↔]|\)|$)", rule) if (v := rules.value(x))}
        size = max([*divided.values(), *(int(x) for x in re.findall(r"(?<![\w.])\d+(?![\w.])", rule))], default=0) + 1
        if not 1 < size <= 20_000:
            continue
        # Why the numbers are small: they divide one, or two remainders by them are the same.
        divides = [(f" | (have d : {n} ∣ {x} := (by tauto); have := Nat.le_of_dvd (by decide +kernel) d; "
                    f"have : {x} < {size} := (by decide +kernel); omega)") for x in divided]
        small = "; ".join(f"have := Nat.mod_eq_of_lt (by omega : {x} < {n})" for x in dict.fromkeys(re.findall(r"(?<![\w.])\d+", rule)))
        bound = (f"first | omega | nlinarith{''.join(divides)}"
                 f" | (by_contra far; push_neg at far; simp only [Nat.ModEq] at h; {small}; omega)")
        used = "".join(f", c{i}" for i in range(len(lines)))
        start = (f"have same : {s} = Finset.filter (fun {n} => {rule}) (Finset.range {size}) := by\n  ext {n}\n{''.join(lines)}"
                 f"  rw [{name}, Finset.mem_filter, Finset.mem_range{used}]\n  refine ⟨fun h => ⟨?_, h⟩, fun h => h.2⟩\n  · {bound}\nrw [same]")
        out += [f"{start}\n{close}" for close in ("decide +kernel", "rfl", "simp +decide [Finset.sum_filter, Finset.sum_range_succ]")]
    return out


_RULE = r"∀ \(?([\w₀-₉']+)(?: : ℕ\)?)?, \1 ∈ ([\w₀-₉']+) ↔ (.+)"


def _least(goal: Goal) -> list[str]:
    """`IsLeast S u`: say which number u is, then use it."""
    named = {m[2]: (m[1], m[3], f) for f, s in goal.facts.items() if (m := re.fullmatch(_RULE, s))}
    lines, values = [], {}
    for fact, text in goal.facts.items():
        m = re.fullmatch(r"IsLeast \(?(?:([\w₀-₉']+)|\{([\w₀-₉']+) \| (.+?)\})(?: \\ \{([\w₀-₉']+)\})?\)? ([\w₀-₉']+)", text)
        if not m or goal.variables.get(m[5]) != "Nat" or (m[1] and m[1] not in named) or (m[4] and m[4] not in values):
            continue
        n, rule, by = named[m[1]] if m[1] else (m[2], m[3], "")
        u, at = m[5], f"{fact}.1.1" if m[4] else f"{fact}.1"
        value = rules.least(rule, n, but=(values[m[4]],) if m[4] else ())
        if value is None or value > 400:
            continue
        values[u] = value
        member = f"({by} {value}).2 (by decide +kernel)" if by else "(by simp only [Set.mem_setOf_eq]; decide +kernel)"
        lines += [f"have is_{u} : {u} = {value} := by",
                  f"  have now := {f'({by} {u}).1 {at}' if by else at}", *([f"  have other := {fact}.1.2"] if m[4] else []),
                  f"  have most : {u} ≤ {value} := {fact}.2 {f'⟨{member}, by decide⟩' if m[4] else f'({member})'}",
                  *([] if by else ["  simp only [Set.mem_setOf_eq] at now"]),
                  f"  interval_cases {u} <;> first | rfl | omega | (simp at *; done) | simp_all",
                  f"subst is_{u}"]
    return ["\n".join([*lines, "first | rfl | norm_num | omega | decide +kernel | simp_all"])] if lines else []


# ---- values ----

def _solutions(goal: Goal) -> list[str]:
    """Hypotheses that hold for one or two small values only: name these, and compute."""
    kinds = {v: "ℕ" if k == "Nat" else "ℤ" for v, k in goal.variables.items() if k in ("Nat", "Int")}
    found = rules.solutions(goal.parts, kinds, 2) if kinds and goal.facts else None
    if not found:
        return []
    claim = " ∨ ".join(" ∧ ".join(f"{v} = {n}" for v, n in s.items()) for s in found)
    lines = []
    for i, part in enumerate(goal.parts):            # what omega should know about primes
        if m := re.fullmatch(r"(?:Nat\.)?Prime (.+)", part):
            lines += [f"have big{i} := (‹{part}› : {part}).two_le", f"have odd{i} := (‹{part}› : {part}).eq_two_or_odd",
                      (f"have three{i} : {m[1]} = 3 ∨ {m[1]} % 3 ≠ 0 := by\n  by_cases d : {m[1]} % 3 = 0\n"
                      f"  · exact Or.inl (((‹{part}› : {part}).eq_one_or_self_of_dvd 3 (Nat.dvd_of_mod_eq_zero d)).resolve_left (by norm_num)).symm\n"
                      "  · exact Or.inr d")]
    most = {v: max(abs(s[v]) for s in found) for v in kinds}
    bounds = [f"have most_{v} : {v} ≤ {n} := by nlinarith" for v, n in most.items() if n <= 60]
    each = " <;> ".join(f"interval_cases {v}" for v in list(most)[:2])
    pattern = " | ".join("⟨" + ", ".join(["rfl"] * len(kinds)) + "⟩" if len(kinds) > 1 else "rfl" for _ in found)
    finish = [f"rcases only with {pattern} <;> first | rfl | (norm_num; done) | decide +kernel | omega | (norm_num at *; linarith) | simp_all"]
    proofs = ["  first | omega | (constructor <;> nlinarith) | nlinarith | grind"]
    if bounds and kinds[next(iter(kinds))] == "ℕ" and max(most.values()) <= 60:
        proofs.append("\n".join(f"  {line}" for line in bounds) + f"\n  {each} <;> first | omega | simp_all")
    return [goal.split + "\n".join([*lines, f"have only : {claim} := by\n{proof}", *finish]) for proof in proofs]


def _zero_sets(goal: Goal) -> list[str]:
    """`(f ⁻¹' {0}).toFinset` for a polynomial f is the set of its roots."""
    out = []
    for f, value in dict.fromkeys(re.findall(r"\(([\w₀-₉']+) ⁻¹' \{(-?\d+)\}\)\.toFinset", goal.target)):
        rule = next(((name, m[1], m[2]) for name, s in goal.facts.items()
                     if (m := re.fullmatch(rf"∀ \(?([\w₀-₉']+)(?: : [^()]+\))?, {re.escape(f)} \1 = (.+)", s))), None)
        p = poly.parse(rule[2], goal.field) if rule else None
        found = poly.roots(poly.add(p, {(): Fraction(int(value))}, -1)) if p and set(poly.variables(p)) == {rule[1]} else None
        if not found or poly.degree(found[1]) or not found[0]:
            continue                                  # it has other roots as well
        where, lead = sorted(set(found[0])), found[1][()]
        inside = "{" + ", ".join(str(r) for r in where) + "}"
        factors = " * ".join(f"(y - ({r}))" + (f" ^ {k}" if (k := found[0].count(r)) > 1 else "") for r in where)
        cases = " | ".join(["rfl"] * len(where))
        out.append(f"have key : ({f} ⁻¹' {{{value}}}).toFinset = {inside} := by\n  ext y\n"
                   f"  simp only [Set.mem_toFinset, Set.mem_preimage, Set.mem_singleton_iff, Finset.mem_insert, Finset.mem_singleton, {rule[0]}]\n"
                   f"  constructor\n  · intro h\n    have : {factors} = 0 := by linear_combination h / ({lead})\n"
                   f"    simpa [sub_eq_zero] using this\n  · rintro ({cases}) <;> norm_num\nrw [key]\nfirst | (norm_num; done) | (simp; done) | (norm_num; ring)")
    return out


def _formulas(goal: Goal) -> list[str]:
    """Functions given by a formula: put it in, and compute."""
    given = [f for f, s in goal.facts.items()
             if re.match(r"∀ (?:\(([\w₀-₉']+) : [^()]+\)|([\w₀-₉']+)), ([\w₀-₉']+) (?:\1|\2) = ", s) and not re.search(r"ℝ|√", s)]
    if not given or any(goal.wants(v) for v in goal.variables):
        return []
    return [f"simp only [{', '.join(given)}]\ndecide +kernel"]


_BINDER = re.compile(r"∀ (?:\(([^():]+) : [^()]+\)|([\w₀-₉']+) [<>≤≥≠] [^,]+), ")


def _instances(goal: Goal) -> list[str]:
    """`∀ x y, f (x * y) = …` with f c known and f d wanted: take x = c and y = d / c."""
    out = []
    for fact, text in goal.facts.items():
        names, rest = {}, text
        while m := _BINDER.match(rest):
            names.update({v: bool(m[2]) for v in (m[1] or m[2]).split()})
            rest = rest[m.end():]
        m = re.search(r"(?<![\w.'])([\w₀-₉']+) \(([\w₀-₉']+) ([-+*/]) ([\w₀-₉']+)\)", rest)
        if not m or len(names) != 2 or {m[2], m[4]} != set(names):
            continue
        f, x, sign, y = m.groups()
        whole = re.match(r"[ℕℤ] →", goal.facts.get(f, ""))
        given = [name for name, s in goal.facts.items() if re.match(rf"{re.escape(f)} [\d(]", s)]

        def points(*texts: str, f: str = f) -> list[Fraction]:
            found = [poly.parse(a) for t in texts for a in re.findall(rf"(?<![\w.']){re.escape(f)} (\d+(?:\.\d+)?|\([^()]*\))", t)]
            return [c for c in (poly.constant(p) for p in found if p is not None) if c is not None]

        wanted, pairs = points(goal.target), []
        for d in wanted[:2]:
            for c in dict.fromkeys([*points(*(goal.facts[g] for g in given)), *wanted]):
                if sign in "*/" and not (c and d):
                    continue
                other = {"*": d / c if c else 0, "+": d - c, "-": c - d, "/": c / d if d else 0}[sign]
                pairs += [(c, other), *([(other, c)] if sign in "+*" else [])]
        pairs = [p for p in dict.fromkeys(pairs) if not whole or all(c.denominator == 1 for c in p)][:4]
        if not pairs:
            continue
        lines = []
        for i, (a, b) in enumerate(pairs):
            value = {x: a, y: b}
            used = [f"{poly.show({(): value[v]} if value[v] else {}, atom=True)}{' (by norm_num)' * guarded}" for v, guarded in names.items()]
            lines.append(f"have use{i} := {fact} {' '.join(used)}")
        at = " ".join(f"use{i}" for i in range(len(pairs)))
        out.append("\n".join([*lines, f"norm_num [{', '.join(given)}] at {at} ⊢" if given else f"norm_num at {at} ⊢",
                              "first | linarith | (field_simp at *; linarith) | nlinarith | simp_all"]))
    return out


# ---- square roots of numbers ----

def _roots(goal: Goal) -> list[str]:
    """`√80 = 4 * √5`, and `52 + 6 * √43 = (√43 + 3) ^ 2`."""
    lines, used, squares = [], [], []
    for m in re.finditer(r"(√)?\((\d+) ([+-]) (?:(\d+) \* )?√(\d+)\)(?: \^ \((\d+) / 2\))?", goal.target):
        root, a2, sign, b2, n, power = m.groups()
        if not (root or power) or isqrt(int(n)) ** 2 == int(n):
            continue
        a2, b2, n, i = int(a2), int(b2 or 1), int(n), len(lines)
        b = next((b for b in range(1, b2 + 1) if b2 % (2 * b) == 0 and (b2 // (2 * b)) ** 2 + n * b * b == a2), None)
        if b is None:
            continue
        a = b2 // (2 * b)
        r = f"√({n} : ℝ)" if b == 1 else f"{b} * √({n} : ℝ)"
        form = f"{r} + {a}" if sign == "+" else f"{r} - {a}" if n * b * b > a * a else f"{a} - {r}"
        inside = f"{a2} {sign} {f'{b2} * ' if b2 > 1 else ''}√({n} : ℝ)"
        size = (f"have size{i} : ({a} / {b} : ℝ) ≤ √{n} := Real.le_sqrt_of_sq_le (by norm_num)" if n * b * b > a * a
                else f"have size{i} : √{n} ≤ ({a} / {b} : ℝ) := Real.sqrt_le_iff.2 ⟨by positivity, by norm_num⟩")
        square = (f"have q{i} : √({n} : ℝ) ^ 2 = {n} := Real.sq_sqrt (by positivity)\n{size}\nhave s{i} : 0 ≤ {form} := by linarith [Real.sqrt_nonneg {n}]\n"
                  f"have d{i} : {inside} = ({form}) ^ 2 := by linear_combination (-{b * b}) * q{i}")
        if root:
            lines.append(f"{square}\nhave c{i} : √({inside}) = {form} := by rw [d{i}, Real.sqrt_sq s{i}]")
        else:
            lines.append(f"{square}\nhave c{i} : ({inside}) ^ (({power} : ℝ) / 2) = ({form}) ^ {power} := by\n"
                         f"  rw [d{i}, ← Real.rpow_natCast, ← Real.rpow_natCast, ← Real.rpow_mul s{i}]\n  norm_num")
        used.append(f"c{i}")
    for n in dict.fromkeys(int(x) for x in re.findall(r"√(\d+)(?![\w.])", goal.all)):
        k = max((k for k in range(1, isqrt(n) + 1) if n % (k * k) == 0), default=0)
        if not k or n > 10**8:
            continue
        m = n // (k * k)
        if k > 1:
            value, shape = (f"{k} * √{m}", f"{k} ^ 2 * {m}") if m > 1 else (f"{k}", f"{k} ^ 2")
            steps = "Real.sqrt_mul (by positivity), Real.sqrt_sq (by positivity)" if m > 1 else "Real.sqrt_sq (by positivity)"
            lines.append(f"have r{n} : √({n} : ℝ) = {value} := by rw [show ({n} : ℝ) = {shape} by norm_num, {steps}]")
            used.append(f"r{n}")
        if m > 1 and f"root{m}" not in squares:
            squares.append(f"root{m}")
            lines.append(f"have root{m} : √({m} : ℝ) ^ 2 = {m} := Real.sq_sqrt (by positivity)\nhave pos{m} : 0 < √({m} : ℝ) := by positivity")
    if not lines:
        return []
    about = [f for f, s in goal.facts.items() if "√" in s and "✝" not in f]
    if used:
        lines.append(f"simp only [{', '.join(used)}] at {' '.join([*about, '⊢'])}" if "√" in goal.target or about else "")
    known = ", ".join(squares)
    return ["\n".join([*filter(None, lines), (
        f"first | rfl | linarith | nlinarith [{known}] | (field_simp; linarith) | (field_simp; nlinarith [{known}])"
        " | (rw [Real.sqrt_eq_iff_mul_self_eq (by positivity) (by positivity)]; field_simp; nlinarith)"
        f" | (ring_nf; norm_num [{known}]; done)")])]


# ---- hypotheses that cannot all hold ----

def _contradiction(goal: Goal) -> list[str]:
    """`x ^ 3 = -45`, `y ^ 3 = -101` and `x < n < y`: a cube grows with its base."""
    names = [v for v, k in goal.variables.items() if k in ("ℝ", "ℚ", "Int") and any(f"{v} ^ 3" in p for p in goal.parts)][:2]
    if len(names) < 2:
        return []
    x, y = names
    below = [(f, m[1], m[2]) for f, s in goal.facts.items() if (m := re.fullmatch(r"(\S+) < (\S+)", s))]
    chains = [f"lt_trans {f} {g}" for f, _, b in below for g, c, _ in below if b == c]
    return [f"nlinarith [{', '.join([f'sq_nonneg ({x} + {y})', f'sq_nonneg ({x} - {y})', f'sq_nonneg {x}', f'sq_nonneg {y}', *chains])}]"]
