"""Look for counterexamples — ``prover disprove``.

A sample from a local goal is a hint. A theorem-level refutation requires
the original theorem's elaborated negation, the ordinary axiom audit and
fresh kernel replay. Unsupported forms stay open.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import check, lean, leantool, validate
from .fill import Gap, Session, _line_range
from .proofkit import digest

CASES = 2000
HEADER = "import Mathlib\n\nopen BigOperators Nat Finset\n\n"


@dataclass(slots=True)
class Verdict:
    """What is known about one statement."""

    gap: Gap
    checked: dict | None = None

    @property
    def text(self) -> str:
        return "false" if self.checked else "unknown"

    @property
    def values(self) -> str:
        return ", ".join(f"{name} = {value}" for name, value in (self.gap.refutation or {}).get("values", []))

    def lean_proof(self) -> str:
        """The refutation as Lean source anyone can check."""
        return self.checked["lean"] if self.checked else (self.gap.refutation or {}).get("lean") or ""

    def as_dict(self) -> dict:
        return {"line": self.gap.line, "declaration": self.gap.decl, "verdict": self.text, "goals": self.gap.goals,
                "scope": "theorem" if self.checked else "goal", "refuted": bool(self.checked),
                "values": self.gap.refutation and self.gap.refutation["values"],
                "proof": self.checked["lean"] if self.checked else None, "evidence": self.checked,
                "candidate": None if self.checked else self.lean_proof() or None,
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
    target = validate._last_declaration(s)
    if target is None or target["keyword"] not in {"theorem", "lemma", "example"}:
        s = f"example {s}" if _after_binders(s).startswith(":") else f"example : {s}"
    return lean.split_signature(s) + " sorry\n"


def disprove_statement(statement: str, *, cases: int = CASES) -> Verdict:
    """Test one statement, with Mathlib in scope."""
    project = leantool.open_project(leantool.bundled_root() / "Statement.lean")
    verdicts = _test(project, dict(leantool.PLAIN_SETUP), HEADER + as_theorem(statement), "statement", None, None, cases)
    if not verdicts:
        raise leantool.LeanToolError("Lean found nothing to test in this statement")
    verdict = verdicts[-1]
    if verdict.gap.refutation:
        verdict.checked = replay(project.root, statement, verdict.gap.refutation, HEADER)
    return verdict


def matches_negation(original: check.Module, negative: check.Module) -> bool:
    """Only support one closed, monomorphic proposition with no file-local dependencies."""
    targets, claims = original.written(), negative.written()
    if len(targets) != 1 or len(claims) != 1:
        return False
    target, claim = targets[0], claims[0]
    expected = target.get("negation")
    return (target["kind"] == claim["kind"] == "theorem" and target["levels"] == claim["levels"] == 0
            and claim["name"] == "prover_negation" and not claim["private"]
            and isinstance(expected, dict) and bool(expected.get("text")) and expected.get("used") == []
            and claim["type"] == expected)


def replay(root: Path, statement: str, proposal: dict, header: str, *,
           candidate: str = "", timeout: float = 180) -> dict | None:
    """Check a refutation with the same compiler, audit and replay as a positive proof."""
    proposition, proof = proposal.get("statement", ""), proposal.get("proof", "")
    if (not isinstance(proposition, str) or not proposition.strip()
            or not isinstance(proof, str) or not (proof or candidate)):
        return None
    if os.environ.get("PROVER_SKIP_AXIOM_AUDIT") == "1":
        return None
    original = as_theorem(statement)
    at = validate._last_declaration(original)
    if at and at["keyword"] == "example":
        original = validate._name_example(original, at)
    original = header + original
    signature = f"{header}theorem prover_negation : ¬ ({proposition}) :="
    reference = signature + " by\n  sorry\n"
    source = candidate or f"{signature}\n  {proof}\n"
    if validate.runs_code(original) or validate.runs_code(reference) or validate._find_axiom_injections(source):
        return None
    project = leantool.open_project(root / "Proof.lean")
    setup = dict(leantool.PLAIN_SETUP)
    before = leantool.build_state(project.root)
    receipt = check.receipt(project)
    with project.workdir() as folder, project.workdir() as second:
        first, other, file = folder / "Original.lean", second / "Negative.lean", second / "Proof.lean"
        first.write_bytes(original.encode())
        other.write_bytes(reference.encode())
        file.write_bytes(source.encode())
        positive = check.compile_spec(project, first, setup, folder, timeout, negate=True)
        negative = check.compile_spec(project, other, setup, second, timeout)
        if not matches_negation(positive, negative):
            return None
        report = check.verify(project, file, setup, second, spec=negative, timeout=timeout)
        if (not report.verified or report.targets != ["prover_negation"]
                or before != leantool.build_state(project.root)
                or not positive.unchanged() or positive.toolchain != report.toolchain
                or receipt != check.receipt(project)
                or first.read_bytes() != original.encode() or positive.source_sha256 != digest(original)
                or other.read_bytes() != reference.encode()
                or not check.verified_reply(report.as_dict(), digest(source), digest(reference))):
            return None
    report.file, report.spec, report.receipt = "Refutation.lean", "Negation.lean", receipt
    receipt["sha256"] = {report.file: digest(source), report.spec: digest(reference), "Original.lean": digest(original)}
    return {"values": proposal.get("values", []), "proof": proof or source, "lean": source, "proposition": proposition,
            "statement_sha256": digest(statement), "original": original, "original_sha256": digest(original),
            "negation_spec": reference, "check": report.as_dict()}


def is_refuted(statement: str, result: dict | None) -> bool:
    """For a fresh local run only. Saved evidence still requires a new replay."""
    if not isinstance(result, dict) or result.get("statement_sha256") != digest(statement):
        return False
    if any(not isinstance(result.get(k), str) or not result[k] for k in ("original", "negation_spec", "lean")):
        return False
    report = result.get("check")
    return (result.get("original_sha256") == digest(result["original"])
            and check.verified_reply(report, digest(result["lean"]), digest(result["negation_spec"]))
            and report.get("targets") == ["prover_negation"] and report.get("scope") == "theorem"
            and any(t.get("name") == "prover_negation" for t in report["theorems"] if isinstance(t, dict)))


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
