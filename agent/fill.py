"""Fill the gaps (`sorry`) in a Lean file — ``prover fill``.

Every gap is handled inside its own file, with the project's Lean version,
imports, notation and lemmas:

1. Lean's automation is tried on each goal, all gaps in one run;
2. gaps it cannot close are tested for counterexamples, so no model time is
   spent on a statement that is false;
3. the model proposes tactics. It may leave smaller steps as `sorry`:
   automation tries those too, and the model hears which are open or false.

Nothing is written unless the result passes :mod:`agent.check` against the
original file: same statements, no new axioms, accepted by the kernel.
"""

from __future__ import annotations

import difflib
import os
import re
import tempfile
import textwrap
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import check, leantool, names
from .lean import mask_comments
from .leantool import LeanToolError, Project
from .names import Names, Stated
from .outlines import outlines
from .strategies import scripts
from .validate import runs_code

# Tried in this order: readable and fast ones first. Tactics a project does
# not have (no Mathlib) are skipped by Lean.
HAMMERS = (
    "rfl", "assumption", "simp", "omega", "decide", "norm_num", "ring", "linarith", "positivity",
    "simp_all", "grind", "tauto", "aesop", "nlinarith", "field_simp", "exact?",
)
REFUTE_FUEL = 400
MAX_EXCERPT = 14_000
MAX_DEFINITIONS = 3000
LONGEST = 180        # seconds after which no other way to take a gap apart is started
LEMMAS = 48          # to search a proof with
RELATED = 40         # similar theorems of other files, whose proofs may show the way
LONG = 60            # lines, more than which are no example

SYSTEM = """You complete gaps in Lean 4 files. You see part of a file, one marked gap, and the goal there.
Reply with ONE ```lean block: the tactics that replace the gap, and nothing else.
- If you can see the whole proof, write it.
- If not, write a sketch: `have` steps in the order you need them, with `sorry` for steps you
  cannot prove yet. Automation (simp, omega, linarith, nlinarith, grind, aesop, exact? and more)
  tries every `sorry`, and you are told which steps are still open and which are false.
- Do not repeat a failed attempt. Change the approach, or split the hard step into smaller ones.
- Use lemmas from the file and its imports. Do not invent names: when unsure, state the fact as a
  `have` and leave it as `sorry`.
- Do not restate the theorem, and do not use `axiom`, `native_decide` or `set_option`.
- Comments near the gap are instructions from the author: follow them."""

Ask = Callable[[str, list[dict]], str]


@dataclass(slots=True)
class Gap:
    """One `sorry` in a file. `start` and `stop` are byte offsets."""

    index: int
    start: int
    stop: int
    line: int
    tactic: bool
    decl: str
    goals: list[str]
    provable: bool                     # False for data: only the author can choose it
    end: int = 0                       # where the command around it ends
    parts: list = field(default_factory=list)      # what each goal is built from, see names.Parts
    solution: str | None = None        # tactics that close it
    refutation: dict | None = None     # {"values": [[name, value], ...], "proof": term, "lean": all of it}
    statement: str = ""                # what it claims, with its hypotheses, if that was asked for
    contradiction: str | None = None   # tactic that finds the hypotheses contradictory
    lemmas: list[str] = field(default_factory=list)     # signatures that may help, while it is open
    definitions: str = ""              # what the goal uses from other files of the project
    formulas: list[str] = field(default_factory=list)   # definitions of the project that can be unfolded
    unfolded: str = ""                 # what the goal says when they are
    sketch: str | None = None          # best partial proof, with `sorry` in open steps
    failures: list[tuple[str, str]] = field(default_factory=list)
    chat: list[dict] = field(default_factory=list)
    error: str = ""                    # the model could not be reached

    @property
    def status(self) -> str:
        if self.solution is not None:
            return "filled"
        if self.refutation is not None:
            return "false"
        return "open" if self.provable else "data"

    def as_dict(self) -> dict:
        return {"line": self.line, "declaration": self.decl, "status": self.status, "goals": self.goals,
                "proof": self.solution, "counterexample": self.refutation, "sketch": self.sketch,
                "contradictory_assumptions": self.contradiction is not None, "lemmas": self.lemmas,
                "attempts": len(self.failures) + (self.solution is not None), "error": self.error or None}


@dataclass(slots=True)
class Outcome:
    original: str
    text: str
    gaps: list[Gap]
    report: check.Report | None = None

    @property
    def done(self) -> bool:
        return all(g.solution is not None for g in self.gaps)


# ---- choosing gaps ----

_TARGET_RE = re.compile(r"^(?P<file>.+?\.lean)(?:(?:#L|:)(?P<line>\d+)(?::\d+)?|:(?P<name>[^\s:#]+))?$")


def parse_target(target: str) -> tuple[Path, int | None, str | None]:
    """`File.lean`, `File.lean:theorem`, `File.lean:42` or `File.lean#L42`."""
    m = _TARGET_RE.match(target)
    if not m:
        raise ValueError(f"expected File.lean, File.lean:theorem or File.lean:LINE, got {target!r}")
    path = Path(m["file"])
    if not path.is_file():
        raise ValueError(f"no such file: {path}")
    return path, int(m["line"]) if m["line"] else None, m["name"]


def _line_range(text: str, line: int) -> tuple[int, int]:
    """The bytes of one line."""
    rows = text.encode().split(b"\n")
    start = sum(len(r) + 1 for r in rows[: line - 1])
    return start, start + (len(rows[line - 1]) + 1 if 0 < line <= len(rows) else 0)


# ---- editing text ----

def splice(text: str, edits: list[tuple[int, int, str]]) -> str:
    """Replace byte ranges of `text`, given in any order."""
    data = text.encode()
    for start, stop, new in sorted(edits, reverse=True):
        data = data[:start] + new.encode() + data[stop:]
    return data.decode()


def _column(line: str) -> int:
    """Column of the first token after bullets: where the enclosing block sits."""
    return len(line) - len(re.sub(r"^\s*(?:[·•]\s*)*", "", line))


def replacement(text: str, gap: Gap, proof: str) -> tuple[int, int, str]:
    """The edit that puts `proof` where the gap is, laid out for its place."""
    data = text.encode()
    start, stop = gap.start, gap.stop
    lines = proof.strip("\n").splitlines()
    before = data[:start].decode()
    line = before[before.rfind("\n") + 1:]
    rest = data[stop:].decode().split("\n", 1)[0]
    at_end = re.match(r"\s*(--.*)?$", rest) is not None
    tactic = gap.tactic
    if not tactic and at_end and (m := re.search(r"(?<![\w.])exact\s+$", line)):
        # `exact sorry` is a tactic gap in disguise.
        start -= len(line[m.start():].encode())
        line, tactic = line[:m.start()], True

    def block(column: int) -> str:
        return "".join(f"\n{' ' * column}{x}" if x.strip() else "\n" for x in lines)

    inner = _column(line) + 2
    if tactic:
        if len(lines) == 1:
            return start, stop, f"({lines[0]})" if re.search(r"<;>\s*$", line) and ";" in lines[0] else lines[0]
        if re.fullmatch(r"\s*(?:[·•]\s*)*", line):
            return start, stop, block(len(line)).strip()
        if at_end and re.search(r"(?:\bby|=>)\s*$", line):
            cut = len(line) - len(line.rstrip())
            return start - cut, stop, block(inner)
        return start, stop, f"({block(len(line) + 1).strip()})"
    opens = re.search(r"(?::=|=>|<\||\bfrom|[(⟨,])\s*$", line)
    if len(lines) == 1:
        closed = at_end or re.match(r"\s*[)⟩,]", rest)
        return start, stop, f"by {lines[0]}" if opens and closed else f"(by {lines[0]})"
    if at_end and re.search(r"(?::=|=>)\s*$", line):
        return start, stop, f"by{block(inner)}"
    return start, stop, f"(by{block(max(inner, len(line) + 2))})"


# ---- talking to Lean ----

class Session:
    """One source text, open in its project."""

    def __init__(self, project: Project, setup: dict, workdir: Path, name: str, *,
                 hammers: tuple[str, ...] = HAMMERS, seconds: int = 20, timeout: float = 900) -> None:
        self.project, self.setup, self.workdir, self.name = project, setup, workdir, name
        self.hammers, self.seconds, self.timeout = hammers, seconds, timeout
        self.jobs = max(1, min(4, (os.cpu_count() or 2) // 2))      # tactics tried at once
        self.own = project.own_modules()
        self.until: float | None = None         # when to stop taking the current gap apart
        self.known: dict[str, Names] = {}       # by the imports

    def scan(self, text: str, *, total: float = 0, search: float = 0, **request) -> dict:
        """What Lean finds in `text`. After `total` seconds it starts no new attempt."""
        source, log = self.workdir / "Source.lean", self.workdir / "attempts.log"
        source.write_text(text, encoding="utf-8")
        busy = leantool.busy()
        if total:
            request["total"] = round(total * busy)
        if search:
            request["search"] = round(search * busy)
        skip: list[tuple[int, list[str]]] = []
        while True:
            log.unlink(missing_ok=True)
            try:
                return leantool.call(self.project, {
                    "command": "scan", "file": str(source), "name": self.name, "options": self.setup["options"],
                    "seconds": round(self.seconds * busy), "jobs": self.jobs, "log": str(log), "skip": skip,
                    "own": self.own, **request}, self.workdir, self.timeout)
            except leantool.LeanCrash:
                # An attempt can bring Lean down: `omega` computes 2 ^ (2 ^ 2008). Go on without
                # it: first without the one that started last, then without all that were running.
                running = leantool.unfinished(str(log))
                if not running or len(skip) > 8:
                    raise
                skip += [(gap, [tactic]) for gap, tactic in (running if skip else running[-1:])]

    def automate(self, text: str, *, cases: int = REFUTE_FUEL, total: int = 90, vacuous: bool = False,
                 split: int = 2, **chosen) -> tuple[dict, list[Gap]]:
        """Everything that needs no model. First single tactics on every chosen
        gap, then counterexamples, then short proofs that fit the goal, and at
        last each part of the goal by itself, up to `split` levels deep.

        Returns the first answer of Lean, and the gaps with what was found."""
        quick = [t for t in self.hammers if not t.endswith("?")]
        searches = [t for t in self.hammers if t.endswith("?")]
        answer = self.scan(text, tactics=quick, refute=cases, vacuous=vacuous, **chosen)
        gaps = self.gaps(text, answer)
        clean = not any(m["severity"] == "error" for m in answer["messages"])
        tried = {s["start"] for s in answer["sorries"] if s["times"]}
        hard = [g for g in gaps if clean and g.status == "open" and g.start in tried]
        if hard and self.hammers:
            known = self.names(text) if searches else None
            above = Stated.read(answer.get("theorems", ()))
            for g in self._unfold(text, hard):
                self._work_on(text, g, known, [t for t in above if t.stop <= g.start], total, split)
        return answer, gaps

    def _work_on(self, text: str, gap: Gap, known: Names | None, above: list[Stated], total: int, split: int) -> None:
        """What takes longer: proofs written for this goal, a search with the lemmas that
        may help, and each part of the goal by itself."""
        quick = [t for t in self.hammers if not t.endswith("?")]
        searches = [t for t in self.hammers if t.endswith("?")]
        parts = gap.parts[0] if gap.parts else None
        found = known.about(gap.goals[0], LEMMAS, parts, gap.decl, above) if known and gap.goals else []
        related = self.elsewhere(known.related(parts, RELATED, gap.decl, above)) if known and parts else []
        exists = known.__contains__ if known else lambda _: True
        shown = self.signatures(text, found[:8])
        ideas = []
        if len(gap.goals) == 1:
            ideas = scripts(gap.goals[0], found[:8], exists, shown)
            if gap.unfolded:
                ideas = [f"{unfolding(gap)}\n{s}" for s in (*quick, *scripts(gap.unfolded, exists=exists))] + ideas
            # The search through the library takes long: start it early, next to the others.
            ideas = [*ideas[:2], *searches, *ideas[2:]]
        # For numbers it is computing that helps, for everything else lemmas, and what was
        # done elsewhere in the file: that is what the search goes through, step by step.
        general = re.search(r" : (?:Type|Sort)\b", gap.goals[0]) is not None
        answer = self.scan(text, scripts=[[gap.index, ideas]], premises=[[gap.index, found]], related=[[gap.index, related]],
                           within=[[gap.start, gap.stop]], total=total // 4 if general else total, search=total * 3 // 2 if general else total // 3)
        gap.solution = winner(answer["sorries"][gap.index]["attempts"])
        if gap.solution is None:
            gap.lemmas = [shown[name] for name in found[:6] if name in shown]
            if split and len(gap.goals) == 1 and not general:
                self._take_apart(text, gap, split - 1)

    def _unfold(self, text: str, gaps: list[Gap]) -> list[Gap]:
        """Look behind the project's own definitions. Returns the gaps that are still open."""
        chosen = {g.index: g for g in gaps if g.formulas and len(g.goals) == 1}
        if chosen:
            sorries = self.scan(text, tries=[[i, [unfolding(g)]] for i, g in chosen.items()])["sorries"]
            for i, g in chosen.items():
                tried = sorries[i]["attempts"][0]
                g.solution = unfolding(g) if tried["ok"] else None
                g.unfolded = tried["goals"][0] if len(tried["goals"]) == 1 else ""
        return [g for g in gaps if g.solution is None]

    def _take_apart(self, text: str, gap: Gap, split: int) -> None:
        above, self.until = self.until, self.until or time.monotonic() + LONGEST * leantool.busy()
        sketches = outlines(gap.goals[0])
        if gap.unfolded:
            sketches = [f"{unfolding(gap)}\n{s}" for s in outlines(gap.unfolded)] + sketches
        try:
            for sketch in sketches:
                if time.monotonic() > self.until:
                    return
                gap.solution, _, better = _solve_steps(self, text, gap, sketch, split)
                if gap.solution is not None:
                    return
                if better and (gap.sketch is None or len(_sorries(better)) < len(_sorries(gap.sketch))):
                    gap.sketch = better
        finally:
            self.until = above

    def elsewhere(self, theorems: list[tuple[str, str, int, int]]) -> list[list]:
        """The source of theorems at [name, module, first line, last line]: `[name, [namespaces open there, text]]`."""
        found = []
        for name, module, first, last in theorems:
            source = self.project.source(module) if first and last - first < LONG else None
            if source:
                lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
                opened = [w for line in lines[:first] if (m := _OPEN_RE.match(line)) for w in m[1].split()]
                found.append([name, [opened, "\n".join(lines[first - 1:last]) + "\n"]])
        return found

    def names(self, text: str) -> Names | None:
        """What this file can cite. None when Lean cannot list it."""
        head = "\n".join(line for line in text.splitlines() if "import" in line)
        if head not in self.known:
            try:
                self.known[head] = names.load(self.project, self.setup, self.workdir, text, self.timeout)
            except LeanToolError:
                return None
        return self.known[head]

    def signatures(self, text: str, wanted: list[str]) -> dict[str, str]:
        try:
            return names.signatures(self.project, self.setup, self.workdir, text, wanted, self.timeout, self.name) if wanted else {}
        except LeanToolError:
            return {}

    def corrections(self, text: str, errors: str) -> str:
        """For names in error messages that do not exist: the closest that do."""
        wrong = names.unknown_names(errors)[:3]
        known = self.names(text) if wrong else None
        if known is None:
            return ""
        close = {name: known.search(names.words(name), 4) for name in wrong}
        shown = self.signatures(text, [name for some in close.values() for name in some])
        return "\n".join(
            f"`{name}` does not exist. Similar names that do:\n" + "\n".join(f"  {_tail(shown.get(c, c), 300)}" for c in some)
            for name, some in close.items() if some)

    def gaps(self, text: str, answer: dict) -> list[Gap]:
        data = text.encode()
        out = []
        for i, s in enumerate(answer["sorries"]):
            end = next((c["stop"] for c in answer.get("commands", ()) if c["start"] <= s["start"] < c["stop"]), 0)
            gap = Gap(i, s["start"], s["stop"], data[:s["start"]].count(b"\n") + 1, s["tactic"], s["decl"],
                      s["goals"], s["proof"], end, s.get("parts") or [], refutation=s["refutation"],
                      statement=s.get("statement") or "", contradiction=s["contradiction"])
            gap.solution = winner(s["attempts"])
            own = s.get("own") or []
            gap.definitions = self.definitions([place for some in own for place in some.get("places", ())])
            gap.formulas = list(dict.fromkeys(name for some in own for name in some.get("formulas", ())))
            out.append(gap)
        return out

    def definitions(self, places: list[list]) -> str:
        """The text of definitions at [name, module, first line, last line], those
        that the goal mentions itself at the end."""
        shown: list[str] = []
        for _, module, first, last in reversed(list({tuple(p): p for p in places}.values())):
            source = self.project.source(module)
            lines = source.read_text(encoding="utf-8", errors="replace").splitlines()[first - 1:last] if source else []
            if lines and sum(map(len, shown)) < MAX_DEFINITIONS:
                shown.insert(0, _tail("\n".join(lines), MAX_DEFINITIONS))
        return "\n\n".join(shown)


_OPEN_RE = re.compile(r"open (?:scoped )?([^()]+)(?<! in)$")


def unfolding(gap: Gap) -> str:
    """The tactic that replaces the project's own definitions by what they stand for."""
    sets = ", Set.mem_setOf_eq" if "∈" in gap.goals[0] else ""
    return f"simp only [{', '.join(gap.formulas)}{sets}] at *"


_SUGGESTION_RE = re.compile(r"\s*Try this:?\s*(?:\[\w+\]\s*)?")


def winner(attempts: list[dict]) -> str | None:
    """The first attempt that worked. A search like `exact?` is replaced by
    what it found, so the proof does not repeat the search every time."""
    for a in attempts:
        if a["ok"]:
            if not a["tactic"].endswith("?"):
                return a["tactic"]
            for suggestion in a["suggestions"]:
                found = _SUGGESTION_RE.sub("", suggestion, count=1).strip()
                if found:
                    return found
    return None


# ---- talking to the model ----

def excerpt(text: str, gap: Gap, commands: list[dict]) -> str:
    """The part of the file the model needs, with the gap marked."""
    data = text.encode()
    marked = data[:gap.start] + b"sorry /- <<< THE GAP: replace this sorry -/" + data[gap.stop:]
    shift = len(marked) - len(data)
    own = next((c for c in commands if c["start"] <= gap.start < c["stop"]), None)
    if own is None:
        return marked.decode()[:MAX_EXCERPT]
    here = marked[own["start"]:own["stop"] + shift].decode()
    above = data[:own["start"]].decode()
    room = max(MAX_EXCERPT - len(here), 2000)
    if len(above) > room:
        # Keep the header, and as much as fits right above the gap.
        head = above[:room // 4]
        tail = above[-(room - len(head)):]
        above = f"{head[:head.rfind(chr(10)) + 1]}-- ...\n{tail[tail.find(chr(10)) + 1:]}"
    return above + here


def first_message(gap: Gap, shown: str, hammers: tuple[str, ...], notes: str) -> str:
    goals = "\n\n".join(gap.goals)
    many = " Your tactics must close each of these goals." if len(gap.goals) > 1 else ""
    extra = "\n\nLemmas that may help:\n" + "\n".join(_tail(x, 300) for x in gap.lemmas) if gap.lemmas else ""
    extra += f"\n\nFrom other files of the project:\n```lean\n{gap.definitions}\n```" if gap.definitions else ""
    extra += f"\n\n{so_far(gap)}" if gap.sketch else ""
    extra += f"\n\nNotes from the author:\n{notes}" if notes else ""
    return (f"```lean\n{shown}\n```\n\nThe goal at the gap (line {gap.line}):{many}\n\n{goals}\n\n"
            f"These tactics alone do not close it: {', '.join(hammers)}.{extra}")


def so_far(gap: Gap) -> str:
    """How far automation came with a goal by taking it apart, for the model."""
    return ("Automation took the goal apart and closed what it could. Finish this, or go another way:\n"
            f"```lean\n{_tail(gap.sketch or 'sorry')}\n```")


def _sorries(code: str) -> list[tuple[int, int]]:
    """Byte ranges of `sorry` in a piece of Lean, leaving out comments."""
    masked = mask_comments(code)
    return [(len(code[:m.start()].encode()), len(code[:m.end()].encode()))
            for m in re.finditer(r"(?<![\w.])sorry(?![\w'.])", masked)]


def readable(error: str) -> str:
    """Syntax errors count lines from a wrapper around the tactics."""
    return re.sub(r"<input>:(\d+):\d+:", lambda m: f"line {int(m[1]) - 1}:", error).strip()


def _tail(text: str, limit: int = 2500) -> str:
    return text if len(text) <= limit else f"{text[:limit]}\n..."


def describe_steps(steps: list[Gap]) -> list[str]:
    """What automation made of each open step, for the model."""
    notes = []
    for g in steps:
        goal = _tail("\n".join(g.goals), 900)
        if g.solution is not None:
            notes.append(f"- closed by `{g.solution}`:\n{goal}")
        elif g.refutation is not None:
            values = ", ".join(f"{n} = {v}" for n, v in g.refutation["values"])
            notes.append(f"- FALSE (counterexample: {values or 'no hypotheses needed'}). Do not try to prove this:\n{goal}")
        else:
            lemmas = "".join(f"\n    {_tail(x, 300)}" for x in g.lemmas[:5])
            notes.append(f"- still open:\n{goal}" + (f"\n  Lemmas that may help:{lemmas}" if lemmas else "")
                         + (f"\n{so_far(g)}" if g.sketch else ""))
    return notes


def _solve_steps(session: Session, text: str, gap: Gap, sketch: str, split: int = 1) -> tuple[str | None, str, str | None]:
    """Let automation work on the open steps of a sketch.

    Returns the finished proof, or else what is still missing, and the sketch
    with the steps filled in that are done."""
    edit = replacement(text, gap, sketch)
    # What comes after it does not matter here.
    draft = splice(text.encode()[:gap.end].decode() if gap.end else text, [edit])
    start, stop = edit[0], edit[0] + len(edit[2].encode())
    answer, found = session.automate(draft, within=[[start, stop]], total=45, split=split)
    steps = [g for g in found if start <= g.start < stop]
    broken = [m["text"] for m in answer["messages"] if m["severity"] == "error"]
    if broken or not steps:
        return None, ("The sketch works on the goal but not in its place in the file. "
                      f"Write plain tactics, one per line.\n{_tail(chr(10).join(broken), 1000)}"), None
    # The n-th step in the file is the n-th `sorry` of the sketch.
    places, done = _sorries(sketch), None
    if len(places) == len(steps):
        edits = []
        for g, (a, b) in zip(steps, places, strict=True):
            if (proof := g.solution or g.sketch) is not None:
                g.start, g.stop = a, b
                edits.append(replacement(sketch, g, proof))
        done = splice(sketch, edits)
        if all(g.solution is not None for g in steps):
            return done, "", None
    return None, "Your sketch fits, but these steps need work:\n" + "\n".join(describe_steps(steps)), done


def _tactics(reply: str) -> str:
    """The tactic block in a model's reply, starting at column zero."""
    from .llm import extract_lean_code
    from .prover_loop import _indent_block, _tactic_block

    return textwrap.dedent(_indent_block(_tactic_block(extract_lean_code(reply))))


def solve(session: Session, text: str, gaps: list[Gap], commands: list[dict], ask: Ask, *,
          rounds: int, notes: str = "", workers: int = 4,
          on_event: Callable[[str, Gap], None] = lambda *_: None, should_stop: Callable[[], bool] = lambda: False) -> None:
    """Work on the open gaps with a model, all of them in every round."""
    for gap in gaps:
        gap.chat = [{"role": "user", "content": first_message(
            gap, excerpt(text, gap, commands), session.hammers, notes)}]
    for _ in range(rounds):
        todo = [g for g in gaps if g.status == "open" and not g.error]
        if not todo or should_stop():
            return
        with ThreadPoolExecutor(max(1, min(workers, len(todo)))) as pool:
            replies = list(pool.map(lambda g: ask(SYSTEM, g.chat), todo))
        tries = []
        for gap, reply in zip(todo, replies, strict=True):
            if reply.startswith("[LLM error"):
                gap.error = reply.strip("[]")
                continue
            code = _tactics(reply)
            gap.chat.append({"role": "assistant", "content": reply})
            if not code or re.search(r"\b(axiom|native_decide)\b", code) or runs_code(code):
                _feedback(gap, code, "Reply with one ```lean block of ordinary tactics: no axioms, no "
                                     "`native_decide`, nothing that runs a program.")
            elif any(code == old for old, _ in gap.failures):
                _feedback(gap, code, "You already tried exactly this. Change the approach.")
            else:
                tries.append((gap, code))
        if not tries:
            continue
        answer = session.scan(text, tries=[[g.index, [code]] for g, code in tries])
        for gap, code in tries:
            result = answer["sorries"][gap.index]["attempts"][0]
            if result["ok"]:
                gap.solution = winner([result])
            elif result["sketch"]:
                gap.solution, message, better = _solve_steps(session, text, gap, code)
                if gap.solution is None:
                    gap.sketch = better or code
                    _feedback(gap, code, message)
            else:
                left = "\n\n".join(result["goals"])
                _feedback(gap, code, "\n\n".join(filter(None, [
                    "That did not work.", _tail(readable(result["error"])), session.corrections(text, result["error"]),
                    left and f"Goals left open:\n{_tail(left)}"])))
            on_event("filled" if gap.solution is not None else "tried", gap)


def _feedback(gap: Gap, code: str, message: str) -> None:
    gap.failures.append((code, message))
    gap.chat.append({"role": "user", "content": message})
    # Keep the task, and the latest exchanges; older attempts shrink to a list.
    if len(gap.chat) > 9:
        old = "\n\n".join(f"```lean\n{_tail(c, 600)}\n```" for c, _ in gap.failures[:-4][-6:])
        task = gap.chat[0]["content"].split("\n\nEarlier attempts that failed:")[0]
        gap.chat = [{"role": "user", "content": f"{task}\n\nEarlier attempts that failed:\n{old}"}, *gap.chat[-8:]]


# ---- the command ----

def model_asker(model: str | None) -> Ask:
    from . import llm

    return lambda system, messages: llm.chat(system, messages, model_name=model).content


def fill_file(path: Path, line: int | None = None, name: str | None = None, *, ask: Ask | None = None,
              rounds: int = 8, notes: str = "", workers: int = 4, hammers: tuple[str, ...] = HAMMERS,
              on_event: Callable[[str, Gap], None] = lambda *_: None,
              should_stop: Callable[[], bool] = lambda: False) -> Outcome:
    """Fill the chosen gaps of a file. Does not write it: see :func:`write_file`."""
    project = leantool.open_project(path)
    setup = leantool.file_setup(project, path)
    text = path.read_bytes().decode("utf-8")
    with project.workdir() as workdir:
        session = Session(project, setup, workdir, str(path), hammers=hammers)
        # The answer is checked against the original at the end: compile it meanwhile.
        original = workdir / "Original.lean"
        original.write_text(text, encoding="utf-8")
        chosen = {"within": [_line_range(text, line)]} if line else {"decl": name} if name else {}
        with ThreadPoolExecutor(1) as pool:
            spec = pool.submit(check.compile_spec, project, original, setup, workdir, session.timeout)
            answer, found = session.automate(text, **chosen)
        broken = [m for m in answer["messages"] if m["severity"] == "error"]
        if broken:
            first = broken[0]
            raise LeanToolError(f"{path}:{first['line']}:{first['col']}: {first['text']}\n"
                                "The file has errors. Fix them first: only `sorry` is filled in.")
        gaps = [g for g in found
                if (line is None or g.line == line)
                and (name is None or g.decl == name or g.decl.endswith(f".{name}"))]
        for gap in gaps:
            on_event(gap.status, gap)
        if ask is not None and rounds > 0:
            solve(session, text, gaps, answer["commands"], ask, rounds=rounds, notes=notes, workers=workers,
                  on_event=on_event, should_stop=should_stop)
        return _accept(session, text, gaps, spec.result() if gaps else None)


def _accept(session: Session, text: str, gaps: list[Gap], spec: check.Module | None) -> Outcome:
    """Put the solutions into the file, keeping only what passes the check."""
    outcome = Outcome(text, text, gaps)
    solved = [g for g in gaps if g.solution is not None]
    if not solved or spec is None:
        return outcome
    source = session.workdir / "Source.lean"

    def attempt(chosen: list[Gap]) -> check.Report:
        new = splice(text, [replacement(text, g, g.solution) for g in chosen])
        source.write_text(new, encoding="utf-8")
        # Only what a model wrote could have deceived Lean: a second run through the kernel loads Mathlib again.
        report = check.verify(session.project, source, session.setup, session.workdir, spec=spec, replay=any(g.chat for g in chosen),
                              allowed={*check.STANDARD_AXIOMS, *spec.axioms} - {"sorryAx"}, timeout=session.timeout)
        # Gaps nobody asked us to fill, or that stay open, are not a failure.
        finished = {g.decl for g in chosen} - {g.decl for g in gaps if g not in chosen}
        report.findings = [f for f in report.findings
                           if f.kind != "unfinished" and not (f.kind == "gap" and f.name not in finished)]
        report.file = session.name                 # not the copy that Lean has read
        if report.ok:
            outcome.text, outcome.report = new, report
        return report

    report = attempt(solved)
    if not report.ok:
        # Rare: a proof works on the goal but not in its place. Add them one by one.
        kept: list[Gap] = []
        for gap in solved:
            report = attempt([*kept, gap])
            if report.ok:
                kept.append(gap)
            else:
                gap.failures.append((gap.solution or "", report.findings[0].text))
                gap.solution = None
    return outcome


def diff(name: str, old: str, new: str) -> str:
    return "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{name}", f"b/{name}", lineterm=""))


def write_file(path: Path, text: str) -> None:
    """Replace a file in one step, keeping its permissions."""
    real = path.resolve()
    fd, tmp = tempfile.mkstemp(prefix=f".{real.name}.", dir=real.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.chmod(tmp, real.stat().st_mode & 0o7777 if real.exists() else 0o644)
        os.replace(tmp, real)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
