"""Short proofs worth trying on a goal, made from the way it looks.

One tactic closes many goals, but not those that need a first step: an
induction, a case split modulo a number, a square that is not negative, the
right lemma. The shape of a goal often tells which step that is, so these are
tried before a model is paid to find them. Lean decides what works; everything
here is a guess, and a wrong guess costs a moment and nothing else.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from itertools import combinations, zip_longest
from math import gcd, prod

from . import calculated, cases, citing, facts, sequences, sums

_NUMBERS = {"ℕ": "Nat", "Nat": "Nat", "ℤ": "Int", "Int": "Int", "ℝ": "ℝ", "ℚ": "ℚ", "ℂ": "ℂ"}
# Unfolds one step of a recursion: what to look for in the goal, and the lemma.
_STEPS = (
    (r"∑", "Finset.sum_range_succ"), (r"∏", "Finset.prod_range_succ"), (r"\^", "pow_succ"),
    (r"!|factorial", "Nat.factorial_succ"), (r"\bfib\b", "Nat.fib_add_two"), (r"choose", "Nat.choose_succ_succ"),
)
MAX_CASES = 64
MAX_NUMBERS = 200          # for cases that `omega` closes one by one
SPLIT = "casesm* _ ∧ _\n"         # turns h : a ∧ b into two hypotheses

Exists = Callable[[str], bool]


class Goal:
    """The parts of a goal as Lean prints it."""

    def __init__(self, text: str) -> None:
        head, _, target = text.rpartition("⊢")
        self.target = " ".join(target.split())
        self.variables: dict[str, str] = {}          # name -> Nat, Int, ℝ, ...
        self.facts: dict[str, str] = {}              # name -> statement
        for line in re.sub(r"\n\s+", " ", head).splitlines():
            names, colon, kind = line.partition(" : ")
            if not colon or "✝" in names:
                continue
            for name in names.split():
                if kind.strip() in _NUMBERS:
                    self.variables[name] = _NUMBERS[kind.strip()]
                else:
                    self.facts[name] = kind.strip()
        # Hypotheses one by one, also those joined with ∧.
        self.parts = [p.strip() for s in self.facts.values() for p in ([s] if s.startswith(("∀", "∃")) else s.split("∧"))]
        self.split = SPLIT if any("∧" in s and not s.startswith(("∀", "∃")) for s in self.facts.values()) else ""
        self.all = " ; ".join([*self.parts, self.target])
        kinds = {*self.variables.values()}
        self.field = next((k for k in ("ℂ", "ℝ", "ℚ") if k in kinds or k in self.all), "ℤ" if kinds else "")

    def used(self, *kinds: str) -> list[str]:
        """Variables of these kinds that the target mentions."""
        return [v for v, k in self.variables.items() if k in kinds and self.wants(v)]

    def wants(self, name: str) -> bool:
        """Whether the target mentions a name."""
        return _mentions(self.target, name)


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"(?<![\w'.]){re.escape(name)}(?![\w'])", text) is not None


def _inner_products(goal: Goal) -> list[str]:
    """Expand real squared distances into pairwise inner products."""
    if not re.search(r"(?:‖|\bdist\b)", goal.target) or not re.search(r"\^\s*2", goal.target):
        return []
    rules = ("dist_eq_norm, ← real_inner_self_eq_norm_sq, inner_add_left, inner_add_right, "
             "inner_sub_left, inner_sub_right, real_inner_smul_left, real_inner_smul_right, real_inner_comm")
    return [f"simp only [{rules}] <;> ring",
            f"simp only [{rules}] at * <;> linarith"]


def scripts(goal_text: str, lemmas: list[str] | None = None, exists: Exists = lambda _: True,
            signatures: dict[str, str] | None = None) -> list[str]:
    """Proof attempts for a goal. Every kind of attempt gets its turn early on."""
    given, inner = introduce(goal_text)
    goal = Goal(inner)
    families = [
        _inner_products(goal), sequences.scripts(goal), *calculated.families(goal), *cases.families(goal), *facts.families(goal),
        sums.scripts(goal) if exists("Finset.sum_range_succ") else [], sums.known(goal),
        _induction(goal, exists), _remainders(goal, exists), _periods(goal),
        citing.scripts(goal, lemmas or [], signatures or {}, exists),
        _computing(goal), _squares(goal), _functions(goal), _bounded(goal), _special(goal), _hypotheses(goal),
        _splitting(goal), _witnesses(goal),
    ]
    found = list(dict.fromkeys(s for turn in zip_longest(*families) for s in turn if s))
    if not given:
        return found
    simple = [f"{given}\n{t}" for t in ("simp_all", "omega", "positivity", "nlinarith", "grind", "aesop")]
    return [*simple[:2], *(f"{given}\n{s}" for s in found), *simple[2:]]


# ---- the start: `∀` and `→` ----

_BINDERS = re.compile(r"∀ ((?:[(⦃{][^()⦃⦄{}:]+ : (?:[^()⦃⦄{}]|\([^()]*\))+[)⦄}] ?)+), ")
_BOUNDED = re.compile(r"∀ ([\w₀-₉']+) ([<>≤≥∈≠]) ([^,]+), ")


def introduce(goal_text: str) -> tuple[str, str]:
    """`intro x hx` for a goal that starts with `∀` or `→`, and the goal after it."""
    head, _, target = goal_text.rpartition("⊢")
    target = " ".join(target.split())
    taken = set(re.findall(r"[\w₀-₉']+", head))
    names, lines = [], []

    def new(name: str) -> str:
        while name in taken:
            name += "'"
        taken.add(name)
        names.append(name)
        return name

    while True:
        if m := _BINDERS.match(target):
            for group, kind in re.findall(r"[(⦃{]([^()⦃⦄{}:]+) : ((?:[^()⦃⦄{}]|\([^()]*\))+)[)⦄}]", m[1]):
                lines += [f"{new(v)} : {kind}" for v in group.split()]
        elif m := _BOUNDED.match(target):
            kind = next((k for look, k in ((r"√|ℝ|Real|\bπ\b", "ℝ"), ("ℚ", "ℚ"), ("ℤ", "ℤ")) if re.search(look, goal_text)), "ℕ")
            lines += [f"{new(m[1])} : {kind}", f"{new('h' + m[1])} : {m[1]} {m[2]} {m[3]}"]
        elif (at := _arrow(target)) is not None:
            lines.append(f"{new('h')} : {target[:at]}")
            target = target[at + 3:]
            continue
        else:
            break
        target = target[m.end():]
    return (f"intro {' '.join(names)}", "\n".join(filter(None, [head.rstrip("\n"), *lines, f"⊢ {target}"]))) if names else ("", goal_text)


def _arrow(text: str) -> int | None:
    """Where the first implication outside of parentheses is."""
    if text.startswith(("∀", "∃", "¬", "fun")):
        return None
    depth = 0
    for i, c in enumerate(text):
        depth += (c in "([{⟨") - (c in ")]}⟩")
        if depth == 0 and text.startswith(" → ", i):
            return i
        if depth == 0 and (c == "∃" or text.startswith(" ↔ ", i)):
            return None
    return None


# ---- induction ----

def _induction(goal: Goal, exists: Exists) -> list[str]:
    steps = [lemma for look, lemma in _STEPS if re.search(look, goal.target) and exists(lemma)]
    if not steps and not re.search(r"∣|% \d", goal.target):
        return []                      # nothing recursive in it
    listed = ", ".join(steps)
    unfold = f"simp only [{listed}] at *\n    " if steps else ""
    out: list[str] = []
    # First over what stands in an exponent, a bound or a factorial.
    for n in sorted(goal.used("Nat"), key=lambda v: not re.search(rf"(?:\^|range|Icc 1) \(?{re.escape(v)}(?![\w'])|{re.escape(v)}\)? ?!", goal.target))[:2]:
        closing = [f"grind [{listed}]" if steps else "grind", f"simp_all [{listed}]" if steps else "simp_all",
                   f"{unfold}omega", f"{unfold}nlinarith"]
        if steps:
            closing += [f"rw [{steps[0]}]\n    simp_all\n    ring", f"simp_all [{listed}, mul_add, add_mul]\n    nlinarith",
                        f"simp_all [{listed}]\n    omega"]
        if "/" in goal.target and steps:
            closing.insert(0, f"rw [{steps[0]}, ih]\n    push_cast\n    field_simp\n    ring")
        if re.search(r"[≤<≥>]", goal.target):
            for base in _bases(goal.target, n):
                if base == n:
                    # n ^ n: the base grows as well.
                    hints = [f"Nat.mul_le_mul_left ({n} + 1) (Nat.pow_le_pow_left (Nat.le_succ {n}) {n})", f"Nat.mul_lt_mul_of_pos_left ih (Nat.succ_pos {n})",
                             f"Nat.mul_le_mul_left ({n} + 1) (Nat.le_of_lt ih)"]
                    closing[:0] = [f"{unfold}nlinarith [{', '.join(h)}]" for h in (hints[:2], [hints[0], hints[2]])]
                    continue
                # (1 + x) ^ n: multiply the induction hypothesis by the base.
                more = "".join(f", Nat.zero_le ({n} * {v} * {v})" for v in goal.used("Nat") if v != n and _mentions(base, v))
                closing.insert(0, f"{unfold}nlinarith [Nat.mul_le_mul_right ({base}) ih, Nat.zero_le ({base}){more}]")
        about = [f for f, s in goal.facts.items() if _mentions(s, n)]
        start = next(((f, int(m[1]) + (m[2] == "<")) for f in about if (m := re.fullmatch(rf"(\d+) ([≤<]) {re.escape(n)}", goal.facts[f]))), None)
        drop = f"clear {' '.join(about)}\n" if about else ""
        for close in closing:
            if start:
                out.append(f"have start : {start[1]} ≤ {n} := {start[0]}\n{drop}"
                           f"induction {n}, start using Nat.le_induction with\n| base => first | decide | (norm_num; done) | (simp; done) | (norm_num [Nat.factorial]; done)\n"
                           f"| succ {n} from_start ih =>\n    {close}")
            out.append(f"{drop}induction {n} with\n| zero => first | (simp; done) | omega | simp_all\n| succ {n} ih =>\n    {close}")
    return out


def _bases(text: str, exponent: str) -> list[str]:
    """`1 + x` for `(1 + x) ^ n`."""
    return [a or b for a, b in re.findall(rf"(?:\(([^()]+)\)|(\w+)) \^ {re.escape(exponent)}(?![\w'])", text)]


# ---- cases ----

def _remainders(goal: Goal, exists: Exists) -> list[str]:
    """Every remainder on its own, for `k ∣ …` and `… % k`."""
    found = re.search(r"(?<![\w.])(\d+)\)? ∣|\((\d+) : [ℕℤ]\) ∣|% (\d+)", goal.target)
    if not found:
        return []
    k = int(next(filter(None, found.groups())))
    out = []
    for kind in ("Nat", "Int"):
        names = goal.used(kind)
        if not names or not 2 <= k or k ** len(names) > MAX_CASES:
            continue
        op = "mod" if kind == "Nat" else "emod"
        lemmas = [x for x in (f"{kind}.dvd_iff_{op}_eq_zero", f"{kind}.pow_{op}", f"{kind}.mul_{op}", f"{kind}.add_{op}",
                              "Int.sub_emod" if kind == "Int" else "", f"{kind}.pow_succ") if x and exists(x)]
        cases, last = [], []
        for i, n in enumerate(names, 1):
            options = " ∨ ".join(f"{n} % {k} = {r}" for r in range(k))
            cases.append(f"have h{i} : {options} := by omega")
            last.append(f"rcases h{i} with {' | '.join([f'h{i}'] * k)}")
        used = ", ".join([*lemmas, *(f"h{i}" for i in range(1, len(names) + 1))])
        for close in (f"simp [{used}]", f"norm_num [{used}, pow_succ]"):
            out.append("\n".join(cases) + "\n" + " <;> ".join([*last, close]))
    return out


def _periods(goal: Goal) -> list[str]:
    """`2 ^ n % 7` depends only on `n % 3`."""
    seen = [(int(next(filter(None, m))), base, exponent) for part in [*goal.parts, goal.target]
            for m in re.findall(r"(?<![\w.])(\d+) ∣|% (\d+)|MOD (\d+)", part)
            for base, exponent in re.findall(r"(?<![\w.])(\d+) \^ (\w+|\([^()]+\))", part)]
    facts, cases, sizes = [], [], []
    for m, base, exponent in list(dict.fromkeys(seen))[:3]:
        order = next((k for k in range(1, 13) if m > 1 and gcd(int(base), m) == 1 and pow(int(base), k, m) == 1), None)
        if order is None or exponent.isdigit():
            continue
        i = len(facts)
        facts.append(f"have k{i} : {base} ^ {exponent} % {m} = {base} ^ ({exponent} % {order}) % {m} := by\n"
                     f"  conv_lhs => rw [← Nat.div_add_mod {exponent} {order}, pow_add, pow_mul, Nat.mul_mod, Nat.pow_mod]\n"
                     f"  norm_num\nhave p{i} : 0 < {base} ^ {exponent} := by positivity\n"
                     f"have r{i} : {exponent} % {order} < {order} := Nat.mod_lt _ (by norm_num)")
        cases.append(f"interval_cases e{i} : {exponent} % {order}")
        sizes.append(order)
    if not facts or prod(sizes) > MAX_CASES:
        return []
    return ["\n".join(facts) + "\n" + " <;> ".join([*cases, close]) for close in ("omega", "simp_all <;> omega")]


def _witnesses(goal: Goal) -> list[str]:
    """Small values, and the variables at hand, for `∃ x, …`."""
    found = re.match(r"∃ (?:\(?([\w₀-₉' ]+?)(?: : [^,()]+)?\)?), ", goal.target)
    if not found:
        return []
    count = len(found[1].split())
    if count > 2:
        return []
    values = list(dict.fromkeys(["0", "1", "2", *goal.variables, *re.findall(r"(?<![\w.])\d+(?![\w.])", goal.target), "3", "-1"]))[:7]
    chosen = [[v] for v in values] if count == 1 else [[a, b] for a in values[:4] for b in values[:4]]
    attempts = [f"exact ⟨{', '.join(c)}, by first | (norm_num; done) | (simp; done) | omega | positivity | nlinarith | grind⟩" for c in chosen]
    if count == 1:  # the other small numbers, all in one attempt
        attempts.insert(1, "first\n" + "\n".join(f"| exact ⟨{k}, by norm_num⟩" for k in range(3, 61)))
    return attempts


def _bounded(goal: Goal) -> list[str]:
    """Go through the values of variables that have a small upper bound."""
    most: dict[str, int] = {}
    for part in goal.parts:
        m = re.search(r"(?<![\w'.*+-] )(?<!\S)([\w₀-₉']+) [<≤] (\d+)$|^(\d+) [>≥] ([\w₀-₉']+)$", part)
        if m and goal.variables.get(m[1] or m[4]) in ("Nat", "Int"):
            most.setdefault(m[1] or m[4], int(m[2] or m[3]))
    out = []
    for v in [v for v, n in most.items() if n <= MAX_NUMBERS][:3]:
        closing = ("omega", "simp_all", "norm_num at *", "simp_all <;> omega") if most[v] <= MAX_CASES else ("omega",)
        out += [f"{goal.split}interval_cases {v} <;> {close}" for close in closing]
    small = [v for v, n in most.items() if n <= MAX_CASES]
    if len(small) > 1:
        both = " <;> ".join(f"interval_cases {v}" for v in small[:2])
        out[1:1] = [f"{goal.split}{both} <;> simp_all", f"{goal.split}{both} <;> omega"]
    return out


# ---- inequalities ----

def _squares(goal: Goal) -> list[str]:
    """Hints for `nlinarith`: squares are not negative, products of positive things are positive."""
    if not re.search(r"[≤<≥>=]", goal.target):
        return []
    names = [v for v in goal.variables if goal.variables[v] != "ℂ" and v in goal.used(goal.variables[v])][:4]
    names = names or [v for v, k in goal.variables.items() if k in ("ℝ", "ℚ")][:3]
    if not names:
        return []
    up = [f"({v} : ℤ)" if goal.variables[v] == "Nat" else v for v in names]
    squares = [f"sq_nonneg ({a} - {b})" for a, b in combinations(up, 2)] or [f"sq_nonneg ({up[0]} - 1)"]
    more = [f"sq_nonneg ({a} + {b})" for a, b in combinations(up, 2)] or [f"sq_nonneg ({up[0]} + 1)"]
    more += [f"sq_nonneg {a}" if a.isidentifier() else f"sq_nonneg ({a})" for a in up]
    if len(up) == 4:
        a, b, c, d = up
        squares += [f"sq_nonneg ({a} * {d} - {b} * {c})", f"sq_nonneg ({a} * {c} - {b} * {d})", f"sq_nonneg ({a} * {b} - {c} * {d})"]
    under = calculated.inside(goal.all, "√")[:3]
    roots = [hint for x in under
             for hint in (f"Real.sq_sqrt (show (0 : ℝ) ≤ {x} by first | positivity | linarith)", f"Real.sqrt_nonneg ({x})")]
    roots += [f"sq_nonneg ({k}{v} - √{x})" for x in under if x.isdigit() for v in names[:1] for k in ("", "2 * ")]
    positive = [m[1] or m[2] for part in goal.parts if (m := re.fullmatch(r"0 < ([\w₀-₉']+)|([\w₀-₉']+) > 0", part))][:4]
    products = [f"mul_pos ‹0 < {p}› ‹0 < {q}›" for p, q in combinations(positive, 2)]
    start = goal.split if products else ""
    hints = [[*squares, *roots], [*squares, *roots, *products], [*squares, *more, *roots, *products]]
    out = [f"{start}nlinarith [{', '.join(h)}]" for h in hints]
    if sizes := calculated.inside(goal.all, "|")[:3]:
        cases = " <;> ".join(f"rcases abs_cases ({x}) with ⟨_, _⟩ | ⟨_, _⟩" for x in sizes)
        out[:0] = [f"{goal.split}{cases} <;> nlinarith [{', '.join(squares)}]", f"{goal.split}{cases} <;> linarith"]
    if "/" in goal.target and any(goal.variables[v] in ("ℝ", "ℚ") for v in names):
        out += [f"{start}rw [div_add_div _ _ (by positivity) (by positivity), le_div_iff₀ (by positivity)]\n{out[0].removeprefix(start)}",
                f"{start}rw [div_le_div_iff₀ (by positivity) (by positivity)]\n{out[0].removeprefix(start)}",
                f"{start}field_simp\n{out[0].removeprefix(start)}"]
    return out


# ---- hypotheses ----

def _functions(goal: Goal) -> list[str]:
    """`h : ∀ x, f x = …`: rewrite with it, or use it at a few points."""
    rules = [f for f, s in goal.facts.items() if s.startswith("∀") and re.search(r"[=↔]", s)]
    if not rules:
        return []
    listed = ", ".join(rules)
    out = [f"norm_num [{listed}]", f"simp only [{listed}] at *\nnorm_num at *\nlinarith",
           f"simp only [{listed}] at *\nring_nf at *\nlinarith", f"simp_all [{listed}]", f"norm_num [{listed}]\nring"]
    # The points that hypotheses and the goal talk about, then the usual ones.
    seen = re.findall(r"(?<![\w.'])(?:f|g|h|p|q|x|a|u|s) (\d+|\(-\d+\))", goal.all)
    points = list(dict.fromkeys([*seen, "0", "1", "2", "(-1)"]))[:5]
    first = [f for f in rules if re.match(r"∀ \(?\w+( : [ℕℤℚℝℂ]\)?)?, ", goal.facts[f])][:2]
    if first:
        used = "\n".join(f"have h{i}_{j} := {f} {p}" for i, f in enumerate(first) for j, p in enumerate(points))
        at = " ".join(f"h{i}_{j}" for i in range(len(first)) for j in range(len(points)))
        # Only the instances are rewritten: with `at *` the rules would rewrite themselves.
        out[1:1] = [f"{used}\nnorm_num [{listed}] at {at} ⊢\nlinarith", f"{used}\nsimp only [{listed}] at {at} ⊢\nlinarith",
                    f"{used}\nnorm_num at *\nlinarith", f"{used}\nnorm_num at *\nconstructor <;> linarith",
                    f"{used}\ngrind", f"{used}\nsimp only [{listed}] at {at}\nnlinarith", f"{used}\nsimp_all\nlinarith"]
    return out


def _hypotheses(goal: Goal) -> list[str]:
    """Use what is given, then compute."""
    if not goal.facts:
        return []
    p = goal.split
    out = [f"{p}{t}" for t in ("field_simp at *\nlinarith", "norm_num at *\nlinarith", "subst_vars\nnorm_num",
                               "simp_all\nomega", "norm_num at *\nnlinarith", "ring_nf at *\nlinarith",
                               "simp_all\nlinarith", "field_simp at *\nring_nf at *\nnlinarith", "subst_vars\nring_nf\nnorm_num")]
    if (m := re.fullmatch(r"([\w₀-₉']+) = (-?\d+)", goal.target)) and goal.variables.get(m[1]) in ("Nat", "Int"):
        # Facts about ↑a in a field say what a is. Lean does not always show which field.
        shown = [field for field in ("ℝ", "ℚ") if field in goal.all or field in goal.variables.values()]
        for field in shown or (["ℚ", "ℝ"] if "↑" in goal.all else []):
            out[:0] = [f"{p}have key : ({m[1]} : {field}) = {m[2]} := by {t}\nexact_mod_cast key" for t in ("linarith", "nlinarith")]
        out.append(f"{p}zify at *\nnlinarith")
    if "≠" in goal.all and any(k in ("ℝ", "ℂ", "ℚ") for k in goal.variables.values()):
        for f, s in goal.facts.items():
            if re.fullmatch(r"[\w₀-₉']+ ≠ [\w₀-₉']+", s):
                others = [e for e, t in goal.facts.items() if "=" in t and e != f][:1]
                out[:0] = [f"apply mul_left_cancel₀ (sub_ne_zero.mpr {f})\nlinear_combination {sign}{e}" for e in others for sign in ("", "-")]
    return out


# ---- computations and special notions ----

def _computing(goal: Goal) -> list[str]:
    if not re.search(r"[∑∏!%∣√]|choose|factorial|digits|ivisors|card|gcd|lcm|MOD|Finset|filter", goal.target):
        return []
    out = ["decide +kernel", "norm_num [Finset.sum_range_succ, Finset.prod_range_succ, Nat.factorial, Nat.choose]",
           "simp +decide [Finset.sum_range_succ, Finset.prod_range_succ, Nat.factorial, Nat.choose]"]
    if "filter" in goal.target or "Icc" in goal.target:
        out.append("simp +decide [Finset.sum_filter, Finset.sum_Icc_succ_top]")
    return out


def _special(goal: Goal) -> list[str]:
    out = []
    if re.search(r"IsLeast|IsGreatest", goal.target):
        for first in ("norm_num [Nat.ModEq]", "simp +decide [Nat.ModEq]"):
            for then in ("omega", "nlinarith", "by_contra h\n  interval_cases x <;> simp_all"):
                out.append(f"constructor\n· {first}\n· intro x hx\n  simp [Nat.ModEq] at hx\n  {then}")
    if m := re.fullmatch(r"IsGreatest \{([\w']+) \| (\d+) \^ \1 ∣ (.+)\} (\d+)", goal.target):
        x, base, number, top = m.groups()
        out.insert(0, f"refine ⟨by show {base} ^ {top} ∣ {number}; decide +kernel, fun {x} h => ?_⟩\nby_contra far\n"
                      f"exact absurd ((pow_dvd_pow {base} (by omega : {top} + 1 ≤ {x})).trans h) (by decide +kernel)")
    if "log" in goal.all:
        logs = "Real.log_mul, Real.log_div, Real.log_pow, Real.log_rpow, Real.log_inv"
        split_log = "rw [Real.log_mul (by positivity) (by positivity)] at *"
        rest = "simp only [Real.log_pow] at *\npush_cast at *\nlinarith"
        out += [f"{goal.split}{split_log}\n{rest}", f"{goal.split}repeat {split_log}\n{rest}",
                f"{goal.split}simp_all [{logs}]\nlinarith"]
        if "logb" in goal.target:
            out[:0] = ["rw [Real.logb_eq_iff_rpow_eq] <;> norm_num", "norm_num [Real.logb]\nfield_simp"]
    if "ℂ" in goal.variables.values() or "Complex" in goal.all:
        out += ["norm_num [Complex.ext_iff] at *\nconstructor <;> linarith", "simp [Complex.ext_iff, pow_succ] at *\nnorm_num"]
    if "MOD" in goal.all:
        out += ["simp only [Nat.ModEq, Int.ModEq] at *\nomega", "simp_all [Nat.ModEq, Int.ModEq]\nomega"]
    if "↑" in goal.all:
        out += [f"{goal.split}push_cast at *\nlinarith", f"{goal.split}norm_cast at *\nomega", f"{goal.split}zify at *\nlinarith"]
    return out


def _splitting(goal: Goal) -> list[str]:
    if not re.search(r"∧|↔", goal.target):
        return []
    out = [f"{goal.split}constructor <;> {t}" for t in (
        "linarith", "nlinarith", "norm_num at *", "(intros; simp_all)", "(intros; omega)", "(intros; linarith)",
        "(intros; nlinarith)", "grind")]
    if "↔" not in goal.target and not goal.target.startswith(("∀", "∃")) and re.search(r"[<≤≥>]", goal.target):
        given = {side for part in goal.parts if part.count(" = ") == 1 for side in part.split(" = ")}      # `subst_vars` removes these
        numbers = [v for v, k in goal.variables.items() if k in ("ℝ", "ℚ", "Int") and v not in given][:4]
        positive = [m[1] or m[2] for part in goal.parts if (m := re.fullmatch(r"0 < ([\w₀-₉']+)|([\w₀-₉']+) > 0", part))][:4]
        differ = [f"sq_pos_of_ne_zero (sub_ne_zero.2 ‹{part}›)" for part in goal.parts if re.fullmatch(r"[\w₀-₉']+ ≠ [\w₀-₉']+", part)][:3]
        hints = [*(f"mul_pos ‹0 < {a}› ‹0 < {b}›" for a, b in combinations(positive, 2)), *differ, *(f"sq_nonneg ({a} - {b})" for a, b in combinations(numbers, 2))]
        holes = ", ".join(["?_"] * (goal.target.count(" ∧ ") + 1))
        out.insert(0, f"{goal.split}subst_vars\nrefine ⟨{holes}⟩ <;> first | positivity | linarith | nlinarith [{', '.join(hints[:12])}] | grind")
    return out
