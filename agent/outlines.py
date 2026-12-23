"""Takes a goal apart when no single script closes it.

`a ∧ b`, `a ↔ b`, `{x | …} = …`, "the least x with …", an induction or a case
distinction leave smaller goals, and those can need very different proofs. An
outline has a `sorry` for each of them, and everything the automation knows is
then tried on each part by itself.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from .cases import derived
from .strategies import Goal, introduce

_NAME = r"[^\W\d][\w₀-₉']*"
_STEPS = ((r"range [\w(]", "Finset.sum_range_succ, Finset.prod_range_succ"), (r"\^", "pow_succ"), (r"!", "Nat.factorial_succ"),
          (r"\bfib\b", "Nat.fib_add_two"))
_TOP = ("Finset.sum_Icc_succ_top (by omega)", "Finset.prod_Icc_succ_top (by omega)")


def cut(text: str, sign: str) -> list[str]:
    """The parts around an operator that stands outside of every bracket."""
    parts, depth, start = [], 0, 0
    if text.startswith(("∀", "∃", "fun ")):
        return [text]
    for i, c in enumerate(text):
        depth += (c in "([{⟨") - (c in ")]}⟩")
        if depth == 0 and text.startswith(sign, i):
            parts.append(text[start:i])
            start = i + len(sign)
            if text.startswith(("∀", "∃"), start):       # it reaches to the end
                break
    return [*parts, text[start:]]


def outlines(goal_text: str) -> list[str]:
    """Ways to take a goal apart, the most natural first."""
    given, inner = introduce(goal_text)
    goal = Goal(inner)
    bound = {x for names in re.findall(rf"[∃∀] \(?((?:{_NAME} ?)+)", goal.target) for x in names.split()}
    taken = {*goal.variables, *goal.facts, *(set(re.findall(_NAME, goal.target)) - bound)}

    def new(name: str) -> str:
        while name in taken:
            name += "'"
        taken.add(name)
        return name

    start = f"{given}\n" * bool(given) + goal.split
    out = _easier(goal, new)
    parts = cut(goal.target, " ∧ ")
    if len(cut(goal.target, " ↔ ")) == 2:
        h = new("h")
        out.append(f"constructor\n· intro {h}\n  sorry\n· intro {h}\n  sorry")
    elif len(parts) > 1 and len(cut(goal.target, " ∨ ")) == 1:
        out.append(f"refine ⟨{', '.join(['?_'] * len(parts))}⟩" + "\n· sorry" * len(parts))
    elif re.match(r"Is(Least|Greatest) ", goal.target):
        x, h = new("x"), new("hx")
        out.append(f"constructor\n· sorry\n· intro {x} {h}\n  sorry")
    elif len(sides := cut(goal.target, " = ")) == 2 and any(re.match(r"\{|Set\.|Finset\.(?:Icc|range|filter)", s) for s in sides):
        x, h = new("x"), new("hx")
        out.append(f"ext {x}\nconstructor\n· intro {h}\n  sorry\n· intro {h}\n  sorry")
    elif goal.target.startswith("¬"):
        out.append(f"intro {new('h')}\nsorry")
    for name, text in goal.facts.items():
        if len(cut(text, " ∨ ")) == 2:
            out.append(f"rcases {name} with {name} | {name}\n· sorry\n· sorry")
            break
    if re.search(r" / \(*(?!\d)", goal.target) and re.search(r" [=<≤≥>] ", goal.target) and not re.search(r"[∧∨∑∏∃]", goal.target):
        out.append("field_simp\nsorry")
    out += _inductions(goal)
    return [start + sketch for sketch in out[:3]]


def _easier(goal: Goal, new: Callable[[str], str]) -> list[str]:
    """The same goal without functions that only stand for a formula, with a
    name for what an `∃` provides, and with what follows from the equations."""
    lines = _formulas(goal)
    about_divisors = goal.target == "False" or goal.target.startswith(("¬", "∃", "Even ", "Odd ")) or "∣" in goal.target
    for name, text in goal.facts.items():
        if text.startswith("∃ ") and (pattern := _names(text, name, new)):
            lines.append(f"obtain ⟨{pattern}⟩ := {name}")
        elif about_divisors and re.fullmatch(r"[^∀∃∧∨→↔¬]+ ∣ [^∀∃∧∨→↔¬]+|(?:Even|Odd) [^∀∃∧∨→↔¬]+", text):
            lines.append(f"obtain ⟨{new('c')}, {new(name)}⟩ := {name}")
    if goal.target.startswith("¬∃ "):
        lines.append(f"rintro ⟨{_names(goal.target[1:], 'h', new)}⟩")
    lines = lines or derived(goal)
    return ["\n".join([*lines, "sorry"])] if lines else []


def _formulas(goal: Goal) -> list[str]:
    """Puts `f x = x ^ 2 - 12 * x + k` in wherever f is used."""
    rules, functions = [], []
    for name, text in goal.facts.items():
        m = re.fullmatch(rf"∀ ([^,]+), ({_NAME})((?: {_NAME})+) = (.+)", text)
        if not m or re.search(r"[<>≤≥≠∈]", m[1]):
            continue
        variables = re.sub(r" : [^()]+\)|[()]", " ", m[1]).split()
        if variables == m[3].split() and "→" in goal.facts.get(m[2], "") and not _uses(m[4], m[2]) and m[2] not in functions:
            rules.append(name)
            functions.append(m[2])
    places = [f for f, s in goal.facts.items() if f not in rules and any(_uses(s, g) for g in functions)]
    if any(_uses(goal.target, g) for g in functions):
        places.append("⊢")
    if not places:
        return []
    return [f"simp only [{', '.join(rules)}] at {' '.join(places)}", f"try clear {' '.join([*rules, *functions])}"]


def _uses(text: str, name: str) -> bool:
    return re.search(rf"(?<![\w'.]){re.escape(name)}(?![\w'])", text) is not None


def _names(text: str, fact: str, new: Callable[[str], str]) -> str:
    """The pattern that opens `∃ x > 0, ∃ y, …`: `x, hx, y, h`."""
    found = []
    while m := re.match(rf"∃ (?:({_NAME}) [<>≤≥≠∈] [^,]+|((?:{_NAME} ?)+)|((?:\([^()]+\) ?)+)), ", text):
        for x in ([m[1]] if m[1] else re.sub(r" : [^()]+\)|[()]", " ", m[2] or m[3]).split()):
            found.append(new(x))
        if m[1]:
            found.append(new(f"h{m[1]}"))
        text = text[m.end():]
    return ", ".join([*found, new(fact)]) if found else ""


def _inductions(goal: Goal) -> list[str]:
    """Both cases of an induction, with one step of every recursion done."""
    for n in goal.used("Nat"):
        v = re.escape(n)
        if not re.search(rf"\^ \(?{v}(?![\w'])|range \(?{v}(?![\w'])|(?:Icc|Ico) \w+ \(?{v}(?![\w'])|(?<![\w']){v}\)? ?!|fib \(?{v}(?![\w'])", goal.target):
            continue
        steps = ", ".join(lemma for look, lemma in _STEPS if re.search(look, goal.target))
        unfold = "\n    ".join([*([f"try simp only [{steps}] at *"] if steps else []), *(f"try rw [{t}]" for t in _TOP if "Icc" in goal.target), "sorry"])
        about = [f for f, s in goal.facts.items() if re.search(rf"(?<![\w.']){v}(?![\w'])", s)]
        first = next(((f, int(m[1]) + (m[2] == "<")) for f in about if (m := re.fullmatch(rf"(\d+) ([≤<]) {v}", goal.facts[f]))), None)
        if first and len(about) == 1:
            return [(f"have start : {first[1]} ≤ {n} := {first[0]}\nclear {first[0]}\ninduction {n}, start using Nat.le_induction with\n"
                    f"| base =>\n    sorry\n| succ {n} start ih =>\n    {unfold}")]
        if not about:
            return [f"induction {n} with\n| zero =>\n    sorry\n| succ {n} ih =>\n    {unfold}"]
    return []
