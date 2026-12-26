"""Watch a proof: what is left to prove after every line — ``prover steps``.

Lean knows the goals at each point of a proof, but shows them only in an editor,
where the cursor is. This writes a whole proof out, line by line, also one that
does not work yet.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import leantool
from .fill import _line_range
from .lean import has_sorry_warning

GOAL, PROBLEM = "      | ", "      ! "        # how the lines begin that are not code


@dataclass(slots=True)
class Row:
    """A line of a proof (with those that continue it), and the goals after it."""

    line: int
    code: str
    goals: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    premises: list[dict] = field(default_factory=list)


@dataclass(slots=True)
class Proof:
    name: str
    line: int
    rows: list[Row]                    # the first one is the statement
    sorry: bool = False                # a step was left out

    @property
    def finished(self) -> bool:
        return not self.sorry and not self.rows[-1].goals and not any(r.errors for r in self.rows)

    def as_dict(self) -> dict:
        return {**asdict(self), "finished": self.finished}


def steps_of_file(path: Path, line: int | None = None, name: str | None = None, *, timeout: float = 600) -> list[Proof]:
    """The proofs of a file that are written with tactics: all of them, the one at a
    line, or the one with this name."""
    project = leantool.open_project(path)
    text = path.read_bytes().decode("utf-8")
    chosen = {"within": [_line_range(text, line)]} if line else {"decl": name} if name else {}
    where = f"at line {line} of {path}" if line else f"for {name} in {path}" if name else f"in {path}"
    return _watch(project, leantool.file_setup(project, path), text, chosen, where, timeout)


def steps_of_text(text: str, *, timeout: float = 600) -> list[Proof]:
    """The same for a proof that is not in a file, with Mathlib at hand."""
    project = leantool.open_project(leantool.bundled_root() / "Proof.lean")
    return _watch(project, leantool.PLAIN_SETUP, text, {}, "here", timeout)


def _watch(project: leantool.Project, setup: dict, text: str, chosen: dict, where: str, timeout: float) -> list[Proof]:
    with project.workdir() as workdir:
        source = workdir / "Source.lean"
        source.write_bytes(text.encode("utf-8"))
        answer = leantool.call(project, {"command": "steps", "file": str(source), "options": setup["options"], **chosen},
                               workdir, timeout)
    if not answer["proofs"]:
        error = next((m for m in answer["messages"] if m["severity"] == "error"), None)
        raise leantool.LeanToolError(f"no proof written with tactics {where}" + (
            f". The file has an error at line {error['line']}: {error['text']}" if error else ""))
    return [_proof(text, p, answer["messages"]) for p in answer["proofs"]]


def _proof(text: str, found: dict, messages: list[dict]) -> Proof:
    """Cut the source where a tactic starts a line, and put the goals in between."""
    lines = text.split("\n")
    starts, at = [], 0                 # the byte at which every line begins
    for row in lines:
        starts.append(at)
        at += len(row.encode()) + 1

    def line_of(byte: int) -> int:
        return next(i for i in range(len(starts) - 1, -1, -1) if starts[i] <= byte)

    first, last = line_of(found["start"]), line_of(max(found["start"], found["stop"] - 1))
    cuts: list[tuple[int, list[str]]] = [(first, [])]
    for step in found["steps"]:
        here = line_of(step["start"])
        if here > cuts[-1][0]:         # a second tactic on the same line adds no row
            cuts.append((here, step["goals"]))
    rows = []
    for i, (begin, _) in enumerate(cuts):
        end, goals = cuts[i + 1] if i + 1 < len(cuts) else (last + 1, found["left"])
        rows.append(Row(begin + 1, "\n".join(lines[begin:end]).rstrip(), goals,
                        [m["text"] for m in messages if m["severity"] == "error" and begin < m["line"] <= end]))
    # A one-line proof still has an initial goal and a tactic. Lean supplies
    # its exact UTF-8 range, even when the name or target contains Unicode.
    if len(rows) == 1 and found["steps"] and not rows[0].errors:
        step = found["steps"][0]
        data = rows[0].code.encode()
        cut = step["start"] - starts[first]
        header = data[:cut].decode().rstrip()
        if header.endswith(" by") and cut < len(data):
            rows[0].code = data[cut:].decode()
            rows.insert(0, Row(first + 1, header, step["goals"]))
    # A row may span a tactic block or contain several tactics. Preserve
    # source order and deduplicate shared proof constants on the same row.
    by_line = {row.line: row for row in rows}
    for step in found["steps"]:
        row = by_line.get(line_of(step["start"]) + 1)
        if row is not None:
            for premise in step.get("premises", []):
                if premise not in row.premises:
                    row.premises.append(premise)
    return Proof(found["decl"].removeprefix("_"),        # Lean calls a statement without a name `_example`
                 first + 1, rows,
                 any(has_sorry_warning(m["text"]) for m in messages if first < m["line"] <= last + 1))


# ---- output ----

def _split(goal: str) -> tuple[list[str], str]:
    """The lines about variables and hypotheses, and what has to be proved."""
    head, _, target = goal.rpartition("⊢")
    facts: list[str] = []
    for line in head.splitlines():
        if line.startswith(" ") and facts:
            facts[-1] += f"\n{line}"
        elif line:
            facts.append(line)
    return facts, f"⊢{target}"


def news(before: list[str], after: list[str]) -> list[str]:
    """What a reader has to know after a step: new facts, and the goals."""
    if not after:
        return ["no goals"]
    known = _split(before[0])[0] if before else []
    facts, target = _split(after[0])
    shown = [f for f in facts if f not in known] + [target]
    return [*shown, *(f"then: {_split(g)[1]}" for g in after[1:])]


def render(proof: Proof) -> str:
    """The proof as text, with the goals set apart from the code."""
    out, before = [], []
    for row in proof.rows:
        out.append(row.code)
        for error in row.errors:
            out += [f"{PROBLEM}{line}".rstrip() for line in error.splitlines()]
        # Lean gives up the goal of a tactic that fails: that is not a proof.
        for item in news(before, row.goals) if row.goals or not row.errors else []:
            out += [f"{GOAL}{line}" for line in item.splitlines()]
        before = row.goals
    if proof.sorry:
        out.append(f"{PROBLEM}Not finished: a step is `sorry`.")
    return "\n".join(out)


__all__ = ["GOAL", "PROBLEM", "Proof", "Row", "news", "render", "steps_of_file", "steps_of_text"]
