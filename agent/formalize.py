"""Autoformalization: natural language → a compilable Lean theorem.

``formalize()`` asks the model to turn a natural-language math statement into
a Lean 4 theorem (ending in ``:= by sorry``), then *verifies* it against the
pinned Mathlib with ``lean.compile_only``. On failure the diagnostics are fed
back and the model retries (bounded). The proof is left as ``sorry`` — proving
it is the agent loop's job.

A statement can type-check and still not say what was meant. A name the model
made up is an error here, not a new variable. Lean's automation finds the other
clear cases, false statements and contradictory assumptions, and the model gets a
chance to correct them. Nothing here proves that a translation
is faithful: that takes a reader.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import lean, llm
from .automation import Automation
from .prover_loop import strict
from .validate import runs_code

SORRY = " := by\n  sorry"

SYSTEM = """You are an expert at formalizing mathematics into Lean 4 / Mathlib.
Given a natural-language mathematical statement, write it as ONE Lean theorem:
    theorem <name> <binders> : <type> := by
      sorry
Rules:
- Output ONLY the theorem declaration, in a single ```lean code block.
- Use only symbols and definitions available in Mathlib.
- Do NOT write a proof — end with `:= by` followed by `sorry`.
- If the input is ambiguous or unformalizable, say so instead of guessing."""

_NAME_RE = re.compile(r"^(theorem|lemma|example)\s+([A-Za-z0-9_'.]+)")
_PROOF_RE = re.compile(r":=\s*by\b")


@dataclass
class FormalizeResult:
    statement: str
    ok: bool  # statement compiles against Mathlib
    attempts: int
    seconds: float
    diagnostics: str = ""
    history: list[dict] = field(default_factory=list)
    warning: str = ""  # it compiles, but is false or has contradictory assumptions


def _normalize(text: str, name: str) -> str:
    """Extract a clean theorem declaration ending in `:= by\n  sorry`."""
    code = llm.extract_lean_code(text).strip()
    m = _NAME_RE.match(code)
    if not m:
        return code
    # Rename to a fixed fresh name so repeated formalizations never collide.
    code = code.replace(m.group(0), f"theorem prover_formal_{name}", 1)
    if _PROOF_RE.search(code):
        code = code[:_PROOF_RE.search(code).start()].rstrip()
    return code.rstrip() + SORRY


def formalize(
    nl_statement: str,
    max_attempts: int = 4,
    lean_dir: Path | None = None,
    model_name: str | None = None,
    on_event: object | None = None,
) -> FormalizeResult:
    import tempfile

    from .prover_loop import _resolve_lean_dir

    lean_dir = lean_dir or _resolve_lean_dir()
    t0 = time.time()
    history: list[dict] = []
    diagnostics = ""
    statement = ""
    automation = Automation(lean_dir)
    doubted = ""

    def statement_of(theorem: str) -> str:
        """The text without its name, which changes with every attempt."""
        return " ".join(theorem.split()[2:])

    for attempt in range(1, max_attempts + 1):
        user_msg = (
            f"Formalize this statement into a single Lean 4 theorem:\n"
            f"{nl_statement}\n"
            + (f"\nThe previous attempt was not good enough:\n{diagnostics}\n" if attempt > 1 else "")
        )
        history.append({"role": "user", "content": user_msg})
        resp = llm.chat(SYSTEM, history, temperature=0.2, model_name=model_name)
        if resp.content.startswith("[LLM error"):
            diagnostics = resp.content
            history.append({"role": "assistant", "content": "(no response)"})
            continue
        history.append({"role": "assistant", "content": resp.content})
        statement = _normalize(resp.content, f"{attempt}")
        if not statement or not statement.startswith("theorem"):
            diagnostics = "model did not produce a theorem declaration"
            continue
        if program := runs_code(statement):
            diagnostics = f"`{program}` is not allowed: write only a theorem"
            continue

        tmp_dir = lean_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix=f"Prover_formal_{attempt}_",
            suffix=".lean",
            mode="w",
            encoding="utf-8",
            dir=str(tmp_dir),
            delete=False,
        ) as fh:
            fh.write(strict(statement))
            tmp = Path(fh.name)
        try:
            rc, out = lean.compile_only(tmp, lean_dir, timeout=90)
        finally:
            tmp.unlink(missing_ok=True)
        if rc == 0:
            # A translation can compile and still be wrong. Lean can often tell.
            look = automation.look(strict(statement), vacuous=True)
            doubt = look.doubt if look else ""
            if not doubt or statement_of(statement) == doubted or attempt == max_attempts:
                return FormalizeResult(statement=statement, ok=True, attempts=attempt,
                                       seconds=time.time() - t0, diagnostics="",
                                       history=history, warning=doubt)
            doubted = statement_of(statement)
            diagnostics = (f"{statement}\n\nIt compiles, but {doubt}. If the translation lost or added something, "
                           "correct it. If the original statement itself is like this, repeat your theorem unchanged.")
            continue
        diagnostics = lean.error_report(lean_dir, out, max_diags=3)

    return FormalizeResult(statement=statement, ok=False, attempts=max_attempts,
                           seconds=time.time() - t0, diagnostics=diagnostics,
                           history=history)


def command(args) -> int:
    """Draft a statement or inspect supplied text without invoking a model."""
    import json

    from . import alignment

    if ((args.confirm is not None or args.save_project is not None)
            and not (args.review and args.save_project and args.confirm)):
        raise ValueError("saving requires --review FILE --save-project NEW.json --confirm REVIEW_SHA256")
    if args.review is not None:
        report = alignment.read_review(args.review, args.statement)
        if args.save_project:
            alignment.save_project(report, Path(args.save_project), args.confirm)
            report.update(review_required=False, saved_project=args.save_project)
    else:
        if not args.statement or not args.statement.strip():
            raise ValueError("supply a natural language statement or use --review FILE")
        if args.max_attempts < 1:
            raise ValueError("--max-attempts must be positive")
        r = formalize(args.statement, max_attempts=args.max_attempts, model_name=args.model or None)
        if not r.ok:
            if args.json:
                print(json.dumps({"compiled": False, "proved": False, "original": args.statement,
                                  "statement": r.statement, "attempts": r.attempts, "diagnostics": r.diagnostics}))
            else:
                print(r.statement or "(no statement produced)")
                print(f"\nfailed after {r.attempts} attempt(s): {r.diagnostics[:500]}")
            return 1
        try:
            report = alignment.review(r.statement, args.statement, r.warning)
        except ValueError as exc:
            # Keep compiled drafts available even when their syntax is outside the review subset.
            report = {"original": args.statement, "statement": r.statement, "review_required": True,
                      "proved": False, "warning": r.warning, "review_error": str(exc)}
        report.update(compiled=True, attempts=r.attempts, seconds=round(r.seconds, 3))
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        if "review_error" in report:
            print(report["statement"])
            print(f"Automatic breakdown unavailable. {report['review_error']}")
            if report["warning"]:
                print(report["warning"])
        else:
            print(alignment.render(report))
        if report["compiled"]:
            print(f"Compiles against Mathlib ({report['attempts']} attempt(s)).")
        else:
            print("Text review only. Lean has not checked this input in this run.")
        if args.save_project:
            print(f"Saved private task in {args.save_project}")
    return 0


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: prover formalize '<natural language statement>'")
        return 2
    r = formalize(" ".join(args))
    if r.ok:
        print(r.statement)
        print(f"\nok: compiles against Mathlib ({r.attempts} attempt(s))")
        if r.warning:
            print(f"warning: {r.warning}")
        return 0
    print(r.statement or "(no statement produced)")
    print(f"\nfailed after {r.attempts} attempt(s): {r.diagnostics[:500]}")
    return 1
