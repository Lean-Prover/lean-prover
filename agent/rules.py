"""Tests conditions such as `0 < n ∧ 14 * n % 100 = 46` on small numbers.

What the least such number is, or which values satisfy every hypothesis, is
found by trying. Lean is then asked to prove that the answer is right.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from itertools import product

Values = dict[str, int]
Test = Callable[[Values], bool]
Term = Callable[[Values], Fraction]


@dataclass(frozen=True)
class Rule:
    """A condition, and the variables it is about."""

    holds: Test
    names: frozenset[str]


_TOKEN = re.compile(r"\[Z?MOD|\d+|[^\W\d][\w₀-₉'.]*|[^\s\w]")
_COMPARE = {"=": lambda a, b: a == b, "≠": lambda a, b: a != b, "<": lambda a, b: a < b, "≤": lambda a, b: a <= b,
            ">": lambda a, b: a > b, "≥": lambda a, b: a >= b, "∣": lambda a, b: b == 0 if a == 0 else b % a == 0}
_FUNCTIONS = {"gcd": (2, math.gcd), "lcm": (2, math.lcm), "choose": (2, math.comb), "sqrt": (1, math.isqrt),
              "factorial": (1, math.factorial), "succ": (1, lambda n: n + 1)}
MAX_EXPONENT = 64


def _prime(n: Fraction) -> bool:
    return n.denominator == 1 and n > 1 and all(n % d for d in range(2, math.isqrt(int(n)) + 1))


class _Reader:
    """`kind` says how - and / work: "ℕ" (never below 0, rounded down), "ℤ" (rounded down) or a field."""

    def __init__(self, text: str, kind: str) -> None:
        self.tokens, self.at = _TOKEN.findall(text), 0
        self.kind = kind if "↑" not in text else "ℝ" if "/" in text else "ℤ"
        self.names: set[str] = set()

    def peek(self) -> str:
        return self.tokens[self.at] if self.at < len(self.tokens) else ""

    def accept(self, *tokens: str) -> str:
        token = self.peek()
        if token not in tokens or not token:
            return ""
        self.at += 1
        return token

    def expect(self, token: str) -> None:
        if not self.accept(token):
            raise ValueError(f"expected {token}")

    # ---- conditions ----

    def rule(self) -> Test:
        left = self.either()
        if self.accept("→"):
            right = self.rule()
            return lambda v: not left(v) or right(v)
        if self.accept("↔"):
            right = self.rule()
            return lambda v: left(v) == right(v)
        return left

    def either(self) -> Test:
        left = self.both()
        if not self.accept("∨"):
            return left
        right = self.either()
        return lambda v: left(v) or right(v)

    def both(self) -> Test:
        left = self.negated()
        if not self.accept("∧"):
            return left
        right = self.both()
        return lambda v: left(v) and right(v)

    def negated(self) -> Test:
        if self.accept("¬"):
            inner = self.negated()
            return lambda v: not inner(v)
        start = self.at
        if self.accept("("):                 # a condition, or the start of a term
            try:
                inner = self.rule()
                self.expect(")")
                if self.peek() in ("", ")", "∧", "∨", "→", "↔"):
                    return inner
            except ValueError:
                pass
            self.at = start
        return self.single()

    def single(self) -> Test:
        if self.accept("Nat.Prime", "Prime", "_root_.Prime"):
            number = self.atom()
            return lambda v: _prime(number(v))
        if word := self.accept("Even", "Odd"):
            number, rest = self.atom(), word == "Odd"
            return lambda v: number(v) % 2 == rest
        left = self.sum()
        if self.accept("≡"):
            right = self.sum()
            if not self.accept("[MOD", "[ZMOD"):
                raise ValueError("expected a modulus")
            by = self.sum()
            self.expect("]")
            return lambda v: (left(v) - right(v)) % by(v) == 0
        sign = self.accept(*_COMPARE)
        if not sign:
            raise ValueError("not a condition")
        right, compare = self.sum(), _COMPARE[sign]
        if (then := self.peek()) in ("<", "≤") and sign in ("<", "≤"):
            raise ValueError(f"a chain of {then}")
        return lambda v: compare(left(v), right(v))

    # ---- terms ----

    def sum(self) -> Term:
        value = self.product()
        while sign := self.accept("+", "-"):
            left, right = value, self.product()
            if sign == "+":
                value = lambda v, a=left, b=right: a(v) + b(v)
            elif self.kind == "ℕ":
                value = lambda v, a=left, b=right: max(a(v) - b(v), Fraction(0))
            else:
                value = lambda v, a=left, b=right: a(v) - b(v)
        return value

    def product(self) -> Term:
        value = self.signed()
        while sign := self.accept("*", "/", "%"):
            left, right = value, self.signed()
            if sign == "*":
                value = lambda v, a=left, b=right: a(v) * b(v)
            elif sign == "%":
                value = lambda v, a=left, b=right: a(v) % b(v) if b(v) else a(v)
            elif self.kind in ("ℕ", "ℤ"):
                value = lambda v, a=left, b=right: Fraction(a(v) // b(v)) if b(v) else Fraction(0)
            else:
                value = lambda v, a=left, b=right: a(v) / b(v) if b(v) else Fraction(0)
        return value

    def signed(self) -> Term:
        if self.accept("-"):
            inner = self.signed()
            return lambda v: -inner(v)
        base = self.atom()
        while self.accept("!"):
            base = lambda v, n=base: _call(math.factorial, n(v))
        if not self.accept("^"):
            return base
        exponent = self.signed()

        def power(v: Values) -> Fraction:
            n = exponent(v)
            if n.denominator != 1 or not 0 <= n <= MAX_EXPONENT:
                raise ValueError("the exponent is too large")
            return base(v) ** int(n)

        return power

    def atom(self) -> Term:
        self.accept("↑")
        token = self.peek()
        self.at += 1
        if token.isdigit():
            number = Fraction(int(token))
            return lambda v: number
        if token == "(":
            inner = self.sum()
            if self.accept(":"):
                self.at += 1                 # (n : ℤ)
            self.expect(")")
            return inner
        if token == "|":
            inside = self.sum()
            self.expect("|")
            return lambda v: abs(inside(v))
        if not re.match(r"[^\W\d]", token):
            raise ValueError(f"not arithmetic: {token}")
        name, _, function = token.rpartition(".")
        if function in _FUNCTIONS:           # Nat.gcd a b, or a.gcd b
            count, compute = _FUNCTIONS[function]
            given = [] if name == "Nat" else [self.variable(name)]
            given += [self.atom() for _ in range(count - len(given))]
            return lambda v: _call(compute, *(g(v) for g in given))
        return self.variable(token)

    def variable(self, name: str) -> Term:
        if "." in name:
            raise ValueError(f"unknown name {name}")
        self.names.add(name)
        return lambda v: Fraction(v[name])


def _call(compute: Callable[..., int], *numbers: Fraction) -> Fraction:
    if any(n.denominator != 1 or not 0 <= n < 10**9 for n in numbers) or (compute is math.factorial and numbers[0] > 200):
        raise ValueError("not a small natural number")
    return Fraction(compute(*map(int, numbers)))


def read(text: str, kind: str = "ℕ") -> Rule | None:
    """None if the text is not a condition about numbers."""
    reader = _Reader(text, kind)
    try:
        holds = reader.rule()
    except (ValueError, RecursionError):
        return None
    return Rule(holds, frozenset(reader.names)) if reader.at == len(reader.tokens) else None


def value(text: str) -> int | None:
    """The value of a term without variables, such as `Nat.sqrt 196`."""
    reader = _Reader(text, "ℕ")
    try:
        number = reader.sum()({})
    except (ValueError, KeyError, RecursionError):
        return None
    return int(number) if reader.at == len(reader.tokens) and number.denominator == 1 else None


def least(text: str, variable: str, *, but: tuple[int, ...] = (), limit: int = 5000) -> int | None:
    """The smallest natural number, other than those in `but`, for which the condition holds."""
    rule = read(text)
    if rule is None or not rule.names <= {variable}:
        return None
    try:
        return next((n for n in range(limit) if n not in but and rule.holds({variable: n})), None)
    except ValueError:
        return None


def solutions(conditions: list[str], kinds: dict[str, str], most: int = 3) -> list[Values] | None:
    """The small values that satisfy all conditions, up to `most`. None if nothing can be said."""
    if not 1 <= len(kinds) <= 3:
        return None
    kind = "ℕ" if set(kinds.values()) == {"ℕ"} else "ℤ"
    rules = [r for c in conditions if (r := read(c, kind)) and r.names <= set(kinds)]
    if set().union(*(r.names for r in rules)) != set(kinds):
        return None                          # nothing is said about one of them
    size = {1: 3000, 2: 130, 3: 40}[len(kinds)]
    found: list[Values] = []
    for numbers in product(*(range(size) if k == "ℕ" else range(-size // 2, size // 2) for k in kinds.values())):
        values = dict(zip(kinds, numbers, strict=True))
        try:
            if all(rule.holds(values) for rule in rules):
                found.append(values)
        except ValueError:
            continue
        if len(found) > most:
            return None
    return found or None
