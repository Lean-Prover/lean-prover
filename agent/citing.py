"""Ways to use a lemma that seems to fit a goal.

A lemma rarely says exactly what a goal says: the sides are swapped, a factor
stands elsewhere, or it is about any ring and the goal about ℕ. So besides
rewriting with it and applying it, it is stated for the variables at hand, and
a tactic does the rest.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from itertools import islice, product
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .strategies import Goal

_KINDS = {"ℕ": "Nat", "ℤ": "Int", "ℝ": "ℝ", "ℚ": "ℚ", "ℂ": "ℂ"}
_OPEN, _CLOSE = "([{⦃⟨", ")]}⦄⟩"
_NAME = r"[^\W\d][\w₀-₉'✝]*"
_SHOW = "(by first | assumption | omega | positivity | linarith | norm_num | simp_all)"
_FINISH = "first | assumption | omega | simp_all | positivity | grind"
MOST_WAYS = 4             # to put the variables of a goal into one lemma


def binders(signature: str) -> tuple[list[tuple[str, str, str]], str]:
    """`t {a : ℕ} (h : a < 3) : a < 4` gives [("{", "a", "ℕ"), ("(", "h", "a < 3")] and "a < 4"."""
    rest = signature.partition(" ")[2]
    found = []
    while rest[:1] in tuple("([{⦃"):
        depth = end = 0
        for end, c in enumerate(rest):
            depth += (c in _OPEN) - (c in _CLOSE)
            if depth == 0:
                break
        names, colon, kind = rest[1:end].partition(" : ")
        if colon and rest[0] != "[":
            found += [(rest[0], name, kind) for name in names.split()]
        else:
            found.append(("[", "", rest[1:end]))
        rest = rest[end + 1:].lstrip()
    return found, rest.removeprefix(": ")


def _values(goal: Goal, kind: str, classes: str) -> list[str]:
    """What can stand for an argument of this type; for a type variable, whatever has the structure it needs."""
    if kind in _KINDS:
        own = [v for v, k in goal.variables.items() if k == _KINDS[kind]]
        return own + [f"({v} + 1)" for v in own if f"{v} + 1" in goal.target]
    if not re.fullmatch(r"[A-Z]\w*|[α-ω]\w*", kind):
        return []
    field, ring = re.search(r"\b(Field|DivisionRing)\b", classes), re.search(r"Ring\b", classes)
    semi = re.search(r"Semiring\b", classes) and not re.search(r"(?<!Semi)Ring\b", classes)
    out = []
    for v, k in goal.variables.items():
        if k == "Nat" and (field or (ring and not semi)):
            out.append(f"({v} : {'ℚ' if field else 'ℤ'})")
        elif k == "Int" and field:
            out.append(f"({v} : ℚ)")
        else:
            out.append(v)
    return out


def _stated(goal: Goal, lemma: str, signature: str) -> list[str]:
    """The lemma for the variables of the goal, in different orders."""
    given, _ = binders(signature)
    classes = " ".join(kind for mark, _, kind in given if mark == "[")
    explicit = [(name, kind) for mark, name, kind in given if mark == "("]
    # Arguments that Lean cannot infer, because nothing but a hypothesis mentions them.
    hidden = [(name, kind) for mark, name, kind in given if mark in "{⦃" and _values(goal, kind, classes)]
    slots = [(name, kind, True) for name, kind in hidden] + [(name, kind, False) for name, kind in explicit if _values(goal, kind, classes)]
    if len(slots) > 4 or not explicit + hidden:
        return []
    options = [_values(goal, kind, classes) for _, kind, _ in slots]
    ways = sorted(islice(product(*options), 200), key=lambda c: len(c) - len(set(c)))       # different ones first
    out = []
    for chosen in ways[:MOST_WAYS]:
        named = " ".join(f"({name} := {v})" for (name, _, inner), v in zip(slots, chosen, strict=True) if inner)
        value = {name: v for (name, _, inner), v in zip(slots, chosen, strict=True) if not inner}
        rest = [value.get(name) or (_SHOW if re.search(r"[=≠≤<≥>∣∧∨¬∈]|\.?Prime\b|\bEven\b|\bOdd\b", kind) else "_") for name, kind in explicit]
        out.append(" ".join(filter(None, [lemma, named, *rest])))
    return out


def _from(goal: Goal, lemma: str, signature: str, facts: str) -> str:
    """The lemma as a fact, and what may be left to do with it."""
    ways = _stated(goal, lemma, signature)
    if not ways:
        return ""
    uses = [f"use{i}" for i in range(len(ways))]
    # At least one of them has to make sense.
    lines = ["first"] * (len(ways) > 1) + [f"{'| ' if len(ways) > 1 else ''}have use0 := {way}" for way in ways]
    lines += [f"try have {use} := {way}" for use, way in zip(uses[1:], ways[1:], strict=True)]
    says = binders(signature)[1]
    ends = ["omega", "linarith", *(f"exact_mod_cast {u}" for u in uses), *(f"simpa [eq_comm] using {u}" for u in uses)]
    if m := re.match(rf"∃ ({_NAME}(?: {_NAME})*)[,:]", says):
        names = m[1].split()
        ends += [f"(obtain ⟨{', '.join(names)}, h⟩ := {u}; exact ⟨{', '.join(names)}, by first | linarith | simp_all | grind⟩)" for u in uses[:2]]
    elif " = " in says:
        ends += [f"exact ⟨_, _, {u}{turn}⟩" for u in uses[:2] for turn in ("", ".symm")] if goal.target.startswith("∃") else []
    if re.search(r"[∑∏]", says) and re.search(r"[∑∏]", goal.target):
        # The same sum over `range (n + 1)` and over `Icc 1 n`: the terms that are left out are 0.
        kind = "sum" if "∑" in says else "prod"
        ends += [f"({turn} [← {u}]; refine {place}Finset.{kind}_subset (fun i hi => by simp at hi ⊢; omega) fun i hi out => ?_{')' * bool(place)}; "
                 "simp at hi out ⊢; first | omega | (obtain rfl : i = 0 := by omega; simp) | grind)"
                 for u in uses[:1] for turn, place in (("rw", ""), ("rw", "(Eq.symm <| "))]
    ends += ["grind", f"nlinarith [{', '.join(uses[:1])}]"]
    return facts + "\n".join(["intros", *lines, "first", *(f"| {end}" for end in ends)])


def scripts(goal: Goal, lemmas: list[str], signatures: dict[str, str], exists: Callable[[str], bool]) -> list[str]:
    """Attempts with lemmas that seem to fit, the best ones first."""
    primes = [f for f, s in goal.facts.items() if re.fullmatch(rf"(Nat\.)?Prime {_NAME}|{_NAME}\.Prime", s)]
    facts = "".join(f"haveI := Fact.mk {f}\n" for f in primes[:2])
    each: list[list[str]] = []
    names = []
    for i, lemma in enumerate(lemmas[:8]):
        # With `open Nat`, a short name can also mean the lemma of that name in `Nat`.
        name = f"_root_.{lemma}" if "." not in lemma and any(exists(f"{space}.{lemma}") for space in ("Nat", "Finset", "Real")) else lemma
        names.append(name)
        says = binders(signatures.get(lemma, ""))[1]
        own = [_from(goal, name, signatures.get(lemma, ""), facts), f"{facts}intros\napply {name} <;> ({_FINISH})",
               f"{facts}grind [{name}]" if i < 6 else ""]
        if i < 4:
            own.append(f"{facts}simp [{name}, mul_comm, mul_left_comm]")
            if " = " in says or " ↔ " in says:
                sums = "\n| (refine Finset.sum_congr rfl fun _ _ => ?_; simp; ring)" if re.search(r"[∑∏]", goal.target) else ""
                own.append(f"{facts}rw [{name}]\nfirst\n| done\n| ring\n| (push_cast; ring)\n| simp_all\n| omega{sums}")
        each.append([s for s in own if s])
    # First everything with the best lemma, then the others by turns.
    out = each[0][:3] if each else []
    if len(names) > 1:
        out.append(f"{facts}grind [{', '.join(names[:6])}]")
    for turn in range(5):
        out += [own[turn] for own in each if turn < len(own)]
    return list(dict.fromkeys(out))
