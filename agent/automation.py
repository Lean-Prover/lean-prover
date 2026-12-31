"""Lean's own automation, as ``prove`` uses it.

Twice per run: on the bare statement, before any model is asked (many theorems
need no model, and a false one is found out at once), and on the steps a model
leaves open in a sketch. Each tactic gets its own time, and the one that works
is written into the proof, so the result needs nothing but Mathlib.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import leantool
from .events import counterexample
from .fill import (
    HAMMERS,
    REFUTE_FUEL,
    Gap,
    Session,
    describe_steps,
    replacement,
    splice,
)

TIMEOUT = 600        # seconds for one file, with the time Lean needs to load Mathlib


@dataclass(slots=True)
class Look:
    """What automation found out about a Lean file with gaps."""

    text: str                                             # every gap it could close is filled in
    errors: list[dict] = field(default_factory=list)      # Lean's complaints about the file itself
    gaps: list[Gap] = field(default_factory=list)
    corrections: str = ""                                 # real names close to those Lean did not know
    stopped: bool = False                                 # Lean did not finish: the error is about that
    stop_reason: str = ""

    @property
    def done(self) -> bool:
        return bool(self.gaps) and not self.errors and all(g.solution is not None for g in self.gaps)

    @property
    def refuted(self) -> Gap | None:
        return next((g for g in self.gaps if g.refutation is not None), None)

    @property
    def goals(self) -> str:
        """What is left to prove."""
        if self.errors:
            return "\n\n".join(e["text"].partition("\n")[2] for e in self.errors if e["text"].startswith("unsolved goals"))
        return "\n\n".join(goal for g in self.gaps if g.solution is None for goal in g.goals)

    @property
    def doubt(self) -> str:
        """Why a statement that compiles may still not say what was meant."""
        for g in self.gaps:
            if g.refutation is not None:
                return f"possible counterexample to this goal: {counterexample(g.refutation)}"
            if g.contradiction is not None:
                return f"its assumptions contradict each other (`{g.contradiction}` shows it), so it says nothing"
        return ""

    def report(self, file: str) -> str:
        """The errors the way `lean` prints them."""
        return "".join(f"{file}:{e['line']}:{e['col']}: error: {e['text']}\n" for e in self.errors)

    def notes(self) -> str:
        return "\n".join(describe_steps(self.gaps))


class Automation:
    """Automation in the project where proofs are checked.

    ``available`` becomes False when Lean cannot run it there (no Lake project,
    no toolchain); the proving loop then works without it.
    """

    def __init__(self, lean_dir: Path, *, hammers: tuple[str, ...] = HAMMERS) -> None:
        self.lean_dir, self.hammers = lean_dir, hammers
        self.available = self.enabled()
        self.problem = ""

    def ready(self) -> bool:
        """Can automation run here? Finds out without starting a proof."""
        if self.available:
            try:
                leantool.open_project(self.lean_dir / "Proof.lean")
            except leantool.LeanToolError as exc:
                self.available, self.problem = False, str(exc)
        return self.available

    @staticmethod
    def enabled() -> bool:
        return os.environ.get("PROVER_AUTOMATION", "1") != "0"

    def look(self, text: str, *, cases: int = REFUTE_FUEL, total: int = 45, vacuous: bool = False) -> Look | None:
        """Work on every `sorry` of a file. None when automation cannot run here.

        With ``vacuous``, also find out whether hypotheses contradict each other.
        """
        if not self.available:
            return None
        try:
            project = leantool.open_project(self.lean_dir / "Proof.lean")
            with project.workdir() as workdir:
                session = Session(project, dict(leantool.PLAIN_SETUP), workdir, "proof", hammers=self.hammers,
                                  timeout=TIMEOUT)
                answer, gaps = session.automate(text, cases=cases, total=total, vacuous=vacuous)
                errors = [m for m in answer["messages"] if m["severity"] == "error"]
                corrections = session.corrections(text, "\n".join(e["text"] for e in errors))
        except (leantool.LeanTimeout, leantool.LeanCrash) as exc:
            return Look(text, [{"line": 1, "col": 0, "text": f"{exc}. Some step is too much for Lean: "
                                "avoid `decide` and `simp` on large terms, or split the step."}], stopped=True,
                        stop_reason="timed_out" if isinstance(exc, leantool.LeanTimeout) else "unavailable")
        except leantool.LeanToolError as exc:
            self.available, self.problem = False, str(exc)
            return None
        solved = [replacement(text, g, g.solution) for g in gaps if g.solution is not None]
        return Look(splice(text, solved), errors, gaps, corrections)
