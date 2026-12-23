"""Shorten the proofs in a Lean file — ``prover shorten``.

Lean tries small edits on each proof: one automation tactic instead of many
steps, leaving out a step, dropping a lemma from a `simp` list. An edit stays
only if the proof still works and does not become much slower. The result has
to pass :mod:`agent.check` against the original file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import check, leantool
from .fill import splice
from .leantool import LeanToolError

HAMMERS = ("rfl", "simp", "omega", "decide", "norm_num", "ring", "linarith", "positivity",
           "simp_all", "tauto", "grind", "aesop", "nlinarith")


@dataclass(slots=True)
class Outcome:
    original: str
    text: str
    # one entry per shortened declaration: names, what was done, bytes saved
    changes: list[dict] = field(default_factory=list)
    finished: bool = True              # False: ran out of time, more may be possible
    report: check.Report | None = None


def shorten_file(path: Path, name: str | None = None, *, seconds: int = 300) -> Outcome:
    """Shorten the proofs of a file. Does not write it."""
    project = leantool.open_project(path)
    setup = leantool.file_setup(project, path)
    text = path.read_bytes().decode("utf-8")
    with project.workdir() as workdir:
        source = workdir / "Source.lean"
        source.write_text(text, encoding="utf-8")
        request = {"command": "shorten", "file": str(source), "name": str(path), "options": setup["options"],
                   "tactics": list(HAMMERS), "seconds": seconds}
        if name:
            request["decl"] = name
        answer = leantool.call(project, request, workdir, seconds + 300)
        broken = [m for m in answer.get("messages", []) if m["severity"] == "error"]
        if broken:
            raise LeanToolError(f"{path}:{broken[0]['line']}: {broken[0]['text']}")
        outcome = Outcome(text, text, finished=answer["finished"])
        if not answer["changed"]:
            return outcome
        spec = check.compile_spec(project, source, setup, workdir, 300)
        outcome.text = splice(text, [(c["start"], c["stop"], c["text"]) for c in answer["changed"]])
        source.write_text(outcome.text, encoding="utf-8")
        report = check.verify(project, source, setup, workdir, spec=spec,
                              allowed={*check.STANDARD_AXIOMS, *spec.axioms})
        if not report.ok:
            raise LeanToolError(f"the shortened file did not pass the check, so nothing was changed: "
                                f"{report.findings[0].text}")
        outcome.report = report
        outcome.changes = [{"declarations": c["decls"], "steps": c["notes"],
                            "saved": c["stop"] - c["start"] - len(c["text"].encode())} for c in answer["changed"]]
    return outcome
