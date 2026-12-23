"""Look for counterexamples — ``prover disprove``.

A statement that is false wastes every minute spent on proving it, and most
false statements fail on small values. Lean tries such values and checks the
result in its kernel, so a counterexample found here is certain. Not finding
one proves nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import leantool
from .fill import Gap, Session, _line_range

CASES = 2000
HEADER = "import Mathlib\n\nopen BigOperators Nat Finset\n\n"


@dataclass(slots=True)
class Verdict:
    """What is known about one statement."""

    gap: Gap

    @property
    def text(self) -> str:
        if self.gap.refutation is not None:
            return "false"
        return "true" if self.gap.solution is not None else "unknown"

    @property
    def values(self) -> str:
        return ", ".join(f"{name} = {value}" for name, value in (self.gap.refutation or {}).get("values", []))

    def lean_proof(self) -> str:
        """The refutation as Lean source anyone can check."""
        return (self.gap.refutation or {}).get("lean") or ""

    def as_dict(self) -> dict:
        return {"line": self.gap.line, "declaration": self.gap.decl, "verdict": self.text, "goals": self.gap.goals,
                "values": self.gap.refutation and self.gap.refutation["values"], "proof": self.lean_proof() or None,
                "closed_by": self.gap.solution, "contradictory_assumptions": self.gap.contradiction is not None}


def disprove_file(path: Path, line: int | None = None, name: str | None = None, *,
                  cases: int = CASES) -> list[Verdict]:
    """Test every chosen gap of a file."""
    project = leantool.open_project(path)
    setup = leantool.file_setup(project, path)
    return _test(project, setup, path.read_text(encoding="utf-8"), str(path), line, name, cases)


def _after_binders(text: str) -> str:
    """`(n : ℕ) {m : ℕ} : n < m` without the variables."""
    depth = 0
    for i, c in enumerate(text):
        if depth == 0 and c not in "([{⦃" and not c.isspace():
            return text[i:]
        depth += (c in "([{⦃⟨") - (c in ")]}⦄⟩")
    return ""


def as_theorem(statement: str) -> str:
    """Accept a whole theorem, what follows its name, or just a proposition."""
    s = statement.strip()
    if not re.search(r"(?m)^\s*(?:@\[[^\]]*\]\s*)*(?:private\s+|protected\s+)*(theorem|lemma|example)\b", s):
        s = f"example {s}" if _after_binders(s).startswith(":") else f"example : {s}"
    cut = [m.start() for m in re.finditer(r":=\s*(?:by\b|sorry\b)", s)]
    return f"{(s[:cut[-1]] if cut else s).rstrip()} := by sorry\n"


def disprove_statement(statement: str, *, cases: int = CASES) -> Verdict:
    """Test one statement, with Mathlib in scope."""
    project = leantool.open_project(leantool.bundled_root() / "Statement.lean")
    verdicts = _test(project, dict(leantool.PLAIN_SETUP), HEADER + as_theorem(statement), "statement", None, None, cases)
    if not verdicts:
        raise leantool.LeanToolError("Lean found nothing to test in this statement")
    return verdicts[-1]


def _test(project: leantool.Project, setup: dict, text: str, shown: str, line: int | None, name: str | None,
          cases: int) -> list[Verdict]:
    with project.workdir() as workdir:
        session = Session(project, setup, workdir, shown)
        chosen = {"within": [_line_range(text, line)]} if line else {"decl": name} if name else {}
        answer, found = session.automate(text, cases=cases, vacuous=True, **chosen)
    broken = [m for m in answer["messages"] if m["severity"] == "error"]
    if broken:
        raise leantool.LeanToolError(f"{shown}:{broken[0]['line']}: {broken[0]['text']}")
    return [Verdict(g) for g in found
            if (line is None or g.line == line) and (name is None or g.decl == name or g.decl.endswith(f".{name}"))]


def negation(verdict: Verdict) -> str | None:
    """The opposite as a theorem to prove, for the model."""
    return f"theorem prover_negation : ¬ ({verdict.gap.statement}) := by" if verdict.gap.statement else None


__all__ = ["Verdict", "as_theorem", "disprove_file", "disprove_statement", "negation"]
