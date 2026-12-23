"""Facts that a goal needs but does not mention.

`grind`, `omega` and `linarith` use what stands in the goal and no more. That
the inverse of a function undoes it, that π lies between 3.141592 and 3.141593,
or that a common divisor divides every combination has to be added before they
can finish.
"""

from __future__ import annotations

import re
from fractions import Fraction
from itertools import count
from math import ceil, floor, gcd, isqrt, prod
from typing import TYPE_CHECKING

from . import polynomials as poly

if TYPE_CHECKING:
    from .strategies import Goal

_NAME = r"[^\W\d][\w₀-₉']*"
_NUMBER = r"(?<![\w.'])\d+(?:\.\d+)?(?![\w.'])|\(-\d+\)"
_CONSTANTS = (
    (r"(?<![\w.'])(?:Real\.)?(?:π|pi)(?![\w'])", ("Real.pi_gt_d6", "Real.pi_lt_d6"), "Real.pi"),
    (r"(?:rexp|Real\.exp) 1(?!\d)", ("Real.exp_one_gt_d9", "Real.exp_one_lt_d9"), "(Real.exp 1)"),
    (r"Real\.log 2(?!\d)", ("Real.log_two_gt_d9", "Real.log_two_lt_d9"), "(Real.log 2)"),
)
_REST = "first | grind | linarith | (norm_num at *; done) | (norm_num at *; linarith) | nlinarith | (simp_all; done)"


def families(goal: Goal) -> list[list[str]]:
    return [family(goal) for family in (_inverses, _constants, _rounded, _congruences, _common_divisors, _prime_moduli, _prime_divisors, _finite, _search)]


def _rules(goal: Goal, name: str) -> list[str]:
    """Hypotheses `∀ x, … → name x = …`, with one variable."""
    return [f for f, s in goal.facts.items() if (m := re.match(rf"∀ \(?({_NAME})(?: : [^()]+\)| [<>≤≥] [^,]+)?, (.*)", s))
            and re.search(rf"(?<![\w.']){re.escape(name)} {m[1]} = ", m[2])]


def _inverses(goal: Goal) -> list[str]:
    """`σ : ℝ ≃ ℝ` and its inverse undo each other. A value of the inverse is
    found from the other side: σ⁻¹ 33 = 2 because σ 2 = 33."""
    lines = []
    for f in (f for f, kind in goal.facts.items() if " ≃ " in kind and not kind.startswith(("∀", "∃"))):
        plain = f"{f}.symm" in goal.all and f"{f}.invFun" not in goal.all
        there, back = (f, f"{f}.symm") if plain else (f"{f}.toFun", f"{f}.invFun")
        i = len(lines)
        lines += [f"have back{i} : ∀ x, {back} ({there} x) = x := {f}.{'symm_apply_apply' if plain else 'left_inv'}",
                  f"have there{i} : ∀ x, {there} ({back} x) = x := {f}.{'apply_symm_apply' if plain else 'right_inv'}"]
        numbers = list(dict.fromkeys(re.findall(_NUMBER, goal.target)))[::-1][:3]
        lines += [f"have at{i}_{j}_{k} := {rule} {n}" for j, rule in enumerate(_rules(goal, there)[:1]) for k, n in enumerate(numbers)]
    return ["\n".join([*lines, _REST])] if lines else []


def _constants(goal: Goal) -> list[str]:
    """Bounds for π, e and log 2, and what is said about a function there."""
    lines, number = [], 0
    for look, bounds, value in _CONSTANTS:
        if not re.search(look, goal.all):
            continue
        for lemma in bounds:
            lines.append(f"have known{number} := {lemma}")
            number += 1
        functions = [f for f, kind in goal.facts.items() if re.fullmatch(r"ℝ → \S+", kind)]
        lines += [f"have at{i}_{j} := {rule} {value}" for i, f in enumerate(functions[:2]) for j, rule in enumerate(_rules(goal, f)[:4])]
    return [goal.split + "\n".join([*lines, end]) for end in (_REST, "norm_num\nconstructor <;> nlinarith")] if lines else []


# ---- numbers modulo another ----

def _between(name: str, i: int) -> tuple[Fraction, Fraction, list[str]] | None:
    """Two close numbers around a root or a constant, and proofs of that."""
    if m := re.fullmatch(r"√(\d+)", name):
        n = int(m[1])
        low = Fraction(isqrt(n * 10**8), 10**4)
        if low * low == n:
            return low, low, [f"have at{i} : √({n} : ℝ) = {low} := by rw [show ({n} : ℝ) = {low} ^ 2 by norm_num]; exact Real.sqrt_sq (by norm_num)"]
        high = low + Fraction(1, 10**4)
        return low, high, [f"have low{i} : ({low} : ℝ) < √{n} := Real.lt_sqrt_of_sq_lt (by norm_num)",
                           f"have high{i} : √{n} < ({high} : ℝ) := (Real.sqrt_lt' (by norm_num)).2 (by norm_num)"]
    for look, (below, above), value in _CONSTANTS:
        if re.fullmatch(look, name):
            low = {"Real.pi": "3.141592", "(Real.exp 1)": "2.7182818283", "(Real.log 2)": "0.6931471803"}[value]
            return Fraction(low), Fraction(low) + Fraction(1, 10**6 if "pi" in value else 10**9), [f"have low{i} := {below}", f"have high{i} := {above}"]
    return None


def _rounded(goal: Goal) -> list[str]:
    """`⌈√27⌉ = 6`, for numbers made of roots, π, e and log 2."""
    lines, bounds, used = [], {}, []
    for text, left, inside, right in dict.fromkeys(re.findall(r"(([⌊⌈])([^⌊⌋⌈⌉]+)([⌋⌉]₊?))", goal.all)):
        p = poly.parse(inside, "ℝ")
        if p is None or poly.degree(p) > 1:
            continue
        for name in poly.variables(p):
            if name not in bounds and (found := _between(name, len(bounds))):
                bounds[name] = found[:2]
                lines += found[2]
        if not set(poly.variables(p)) <= set(bounds):
            continue
        ends = [sum((c * (bounds[m[0]][(c < 0) != top] if m else 1) for m, c in p.items()), Fraction(0)) for top in (False, True)]
        values = {floor(x) if left == "⌊" else ceil(x) for x in ends}
        if len(values) != 1 or (right.endswith("₊") and min(values) < 1):
            continue
        n, i = values.pop(), len(used)
        lemma = {"⌊⌋": "Int.floor_eq_iff.2", "⌈⌉": "Int.ceil_eq_iff.2", "⌊⌋₊": "(Nat.floor_eq_iff (by linarith)).2",
                 "⌈⌉₊": "(Nat.ceil_eq_iff (by norm_num)).2"}[left + right]
        lines.append(f"have round{i} : {left}({inside} : ℝ){right} = {n} := {lemma} (by constructor <;> norm_num <;> linarith)")
        used.append(f"round{i}")
    if not used:
        return []
    at = " ".join([*(f for f, s in goal.facts.items() if re.search("[⌊⌈]", s)), *(["⊢"] if re.search("[⌊⌈]", goal.target) else [])])
    return ["\n".join([*lines, f"simp only [{', '.join(used)}] at {at} <;> {_REST}"])]


def _finite(goal: Goal) -> list[str]:
    """Statements about `ZMod 31` or `Fin 5` can be computed."""
    sizes = {v: int(m[1]) for v, s in goal.facts.items() if (m := re.fullmatch(r"(?:ZMod|Fin) (\d+)", s))}
    if not sizes and not re.search(r"ZMod \d", goal.all):
        return []
    values = [v for v, s in goal.facts.items() if v not in sizes and re.search(rf"^({'|'.join(map(re.escape, sizes)) or '-'}) = |^\S+ = ({'|'.join(map(re.escape, sizes)) or '-'})$", s)]
    out = ["subst_vars\ndecide +kernel"] if values or not sizes else []
    if prod(sizes.values()) <= 2000:
        out.append("decide +revert +kernel")
    return out


def _congruences(goal: Goal) -> list[str]:
    """`x % 19 = 4` and `y % 19 = 7` say what any polynomial in x and y is modulo 19."""
    if not re.search(r"% \d|∣|MOD \d", goal.target):
        return []
    known = {}
    for fact, text in goal.facts.items():
        for part in [text] if text in goal.parts else text.split(" ∧ "):
            m = re.fullmatch(rf"({_NAME}) (?:% (\d+) = (\d+)|≡ (\d+) \[Z?MOD (\d+)\])", part)
            if m and goal.variables.get(m[1]) in ("Nat", "Int") and goal.wants(m[1]) and m[1] not in known:
                known[m[1]] = (int(m[2] or m[5]), int(m[3] or m[4]), fact)
    if not known or len(known) > 4:
        return []
    kind = goal.variables[next(iter(known))]
    op = "emod" if kind == "Int" else "mod"
    lemmas = [f"{kind}.mul_{op}", f"{kind}.add_{op}", *(["Int.sub_emod"] if kind == "Int" else [])]
    lines = [f"obtain ⟨q_{v}, rfl⟩ : ∃ q, {v} = {m} * q + {r} := ⟨{v} / {m}, by (try simp only [Nat.ModEq, Int.ModEq] at *); omega⟩"
             for v, (m, r, _) in known.items() if m]
    out = [goal.split + "\n".join([*lines, end]) for end in ("ring_nf\nomega", "simp only [Nat.ModEq, Int.ModEq]\nring_nf\nomega")]
    listed = ", ".join(["pow_succ", *lemmas, *(f for _, _, f in known.values())])
    return [f"simp [{listed}]", *out] if "MOD" not in goal.all else out


def _linear(text: str, v: str) -> tuple[int, int] | None:
    """`2 * n + 1` gives (2, 1)."""
    p = poly.parse(text)
    if p is None or not set(p) <= {(v,), ()} or any(c.denominator != 1 for c in p.values()):
        return None
    return int(p.get((v,), 0)), int(p.get((), 0))


def _common_divisors(goal: Goal) -> list[str]:
    """Euclid: what divides n + 7 and 2 n + 1 divides 2 (n + 7) - (2 n + 1) = 13."""
    m = re.search(r"\(([^()]+)\)\.(?:gcd|Coprime) \(([^()]+)\)|(?:Nat\.gcd|Nat\.Coprime|Coprime) \(([^()]+)\) \(([^()]+)\)", goal.target)
    if not m or "-" in m[0]:
        return []
    one, other = (m[1], m[2]) if m[1] else (m[3], m[4])
    for v in goal.used("Nat"):
        a, b = _linear(one, v), _linear(other, v)
        if not a or not b or not a[0] or not b[0]:
            continue
        size = gcd(a[0], b[0])
        i, j = b[0] // size, a[0] // size                 # i * one and j * other have the same multiple of v
        rest = i * a[1] - j * b[1]
        if not rest:
            continue
        first, second = (f"(g1.mul_left {i})", f"(g2.mul_left {j})")
        big, small = (f"{i} * ({one})", f"{j} * ({other})")
        if rest < 0:
            first, second, big, small, rest = second, first, small, big, -rest
        lines = [f"have g1 := Nat.gcd_dvd_left ({one}) ({other})", f"have g2 := Nat.gcd_dvd_right ({one}) ({other})",
                 f"have g : Nat.gcd ({one}) ({other}) ∣ {rest} := by", f"  have h := Nat.dvd_sub {first} {second}",
                 f"  rwa [show {big} - {small} = {rest} by omega] at h"]
        ends = ["exact Nat.dvd_one.1 g", "exact Nat.le_of_dvd (by norm_num) g", "(have := Nat.le_of_dvd (by norm_num) g; omega)",
                "(rcases (Nat.dvd_prime (by norm_num)).1 g with h | h <;> simp_all)"]
        return ["\n".join([*lines, "first", *(f"| {end}" for end in ends)])]
    return []


def _prime(goal: Goal) -> tuple[str, str] | None:
    """The first prime that is given, as (hypothesis, name)."""
    found = ((f, m[1] or m[2]) for f, s in goal.facts.items() if (m := re.fullmatch(rf"(?:Nat\.)?Prime ({_NAME})|({_NAME})\.Prime", s)))
    return next((x for x in found if goal.variables.get(x[1]) == "Nat"), None)


def _prime_divisors(goal: Goal) -> list[str]:
    """A prime that divides a product or a power divides a factor."""
    if not (prime := _prime(goal)) or not re.search(rf"(?<![\w.']){prime[1]} ∣|% ↑?{prime[1]} = 0", goal.all) or not re.search(r"[*^]", goal.all):
        return []
    fact = prime[0]
    rules = ", ".join(["← Int.dvd_iff_emod_eq_zero, ← Nat.dvd_iff_mod_eq_zero", *(
        f"{it}.dvd_pow_iff_dvd, {it}.dvd_mul" for it in (f"{fact}.prime", f"(Nat.prime_iff_prime_int.1 {fact})"))])
    return [f"simp [{rules}]", f"simp [{rules}] at *\nfirst | done | tauto | omega | grind", f"simp_all [{rules}]"]


def _prime_moduli(goal: Goal) -> list[str]:
    """For a prime p, `a % p = b % p` says that a and b are equal in the field `ZMod p`."""
    if not (prime := _prime(goal)):
        return []
    fact, p = prime
    # In that field Fermat and Wilson are rules for `simp`.
    proof = f"by first | (simp; done) | (simp [ZMod.wilsons_lemma, Nat.cast_sub {fact}.one_le]; done) | (push_cast; ring_nf; simp; done)"
    start = f"haveI := Fact.mk {fact}\n"
    if m := re.fullmatch(rf"(.+) % {p} = (.+) % {p}", goal.target):
        return [f"{start}exact (ZMod.natCast_eq_natCast_iff' _ _ _).1 ({proof})"]
    if m := re.fullmatch(rf"(.+) ≡ (.+) \[MOD {p}\]", goal.target):
        return [f"{start}exact (ZMod.natCast_eq_natCast_iff _ _ _).1 ({proof})"]
    if m := re.fullmatch(rf"(.+) % {p} = (.+)", goal.target):
        return [(f"{start}have small : {m[2]} < {p} := by have := {fact}.two_le; omega\n"
                f"have same : ({m[1]}) % {p} = ({m[2]}) % {p} := (ZMod.natCast_eq_natCast_iff' _ _ _).1 ({proof})\n"
                "rwa [Nat.mod_eq_of_lt small] at same")]
    if m := re.fullmatch(rf"{p} ∣ (.+)", goal.target):
        return [f"{start}exact (ZMod.natCast_eq_zero_iff _ _).1 ({proof})"]
    return []


# ---- few possible values ----

def _limits(goal: Goal) -> dict[str, int]:
    """How large natural numbers can be: in `x * y + x + y = 71` nothing is
    negative, so x and y are at most 71."""
    out: dict[str, int] = {}
    for part in goal.parts:
        r = poly.relation(part)
        if not r or r[1] != "=" or " - " in part:
            continue
        one, other = (r[0], r[2]) if not poly.degree(r[2]) else (r[2], r[0])
        if poly.degree(other):
            continue
        total = other.get((), Fraction(0)) - one.get((), Fraction(0))
        terms = {m: c for m, c in one.items() if m}
        if any(c < 0 for c in terms.values()) or not 0 <= total < 10**6:
            continue
        for m, c in terms.items():
            if len(set(m)) == 1:                    # c * x ^ k alone is at most the total
                most = next(n for n in count() if c * (n + 1) ** len(m) > total)
                out[m[0]] = min(out.get(m[0], most), most)
    return {v: n for v, n in out.items() if goal.variables.get(v) == "Nat"}


def _search(goal: Goal) -> list[str]:
    """Equations that only small numbers can satisfy: go through all of them."""
    limits = _limits(goal)
    names = [v for v, k in goal.variables.items() if k == "Nat"]
    if not limits or len(names) > 3 or len(limits) < len(names) - 1:
        return []
    order = sorted(limits, key=limits.__getitem__)[:2]
    if limits[order[0]] > 300 or prod(limits[v] + 1 for v in order) > 10_000:
        return []
    lines = [f"have most_{v} : {v} ≤ {limits[v]} := by first | omega | nlinarith" for v in order]
    end = "first | omega | (simp_all; done) | (norm_num at *; done) | (simp_all; omega) | (norm_num at *; linarith)"
    if len(order) == 2 and (other := _other(goal, *order)):          # one of them says what the other is
        lines[1:] = [other]
        order = order[:1]
    each = " <;> (try omega) <;> ".join(f"interval_cases {v}" for v in order)
    return [goal.split + "\n".join([*lines, f"{each} <;> {end}"])]


def _other(goal: Goal, a: str, b: str) -> str:
    """`63 = a + b` as a replacement for b."""
    for part in goal.parts:
        r = poly.relation(part)
        e = poly.add(r[0], r[2], -1) if r and r[1] == "=" and " - " not in part else {}
        if set(e) in ({(a,), (b,), ()}, {(a,), (b,)}) and abs(e[b,]) == 1:
            times, rest = -e[a,] / e[b,], -e.get((), Fraction(0)) / e[b,]
            value = f"{rest} - {-times} * {a}" if times < 0 else f"{times} * {a} + {rest}"
            if times.denominator == rest.denominator == 1 and rest >= 0:
                return f"obtain rfl : {b} = {value} := by omega"
    return ""
