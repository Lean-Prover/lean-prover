"""MCP tools for the Lean files of a project.

They give a coding agent what it cannot do by editing and rebuilding: see what a
project still lacks, see every gap with its goal at once, try many proofs without touching the file, find out
that a statement is false, and look up lemma names that really exist. The
heavy part, Lean with the imports loaded, stays open between calls.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from . import check, disprove, fill, leantool, names, status
from .permissions import PermissionStore

Progress = Callable[[str], None]
Stop = Callable[[], bool]

_PATH = {"type": "string", "description": "A .lean file inside a Lake project"}
_LINE = {"type": "integer", "minimum": 1, "description": "Only the `sorry` on this line"}

TOOLS = [
    {
        "name": "project_status",
        "description": (
            "What a Lean project still has to prove: how many theorems are finished all the way down, every `sorry` with "
            "the theorems that wait for it (the most needed first), axioms of the project, and files edited since the last "
            "`lake build`. Reads compiled files, so it takes seconds even with Mathlib. Good for deciding what to do next."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "The folder of a Lake project, or a file in it"}},
            "required": ["path"],
        },
    },
    {
        "name": "fill_gaps",
        "description": (
            "List every `sorry` in a Lean file with its goal, and close those that Lean's automation can (simp, omega, "
            "grind, nlinarith, exact?, induction and more). Goals that are false are reported with a counterexample. "
            "Open goals come with lemmas that may help. Nothing is written unless `write` is true, and then only after "
            "Lean has checked that the statements are unchanged."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": _PATH, "line": _LINE,
                "declaration": {"type": "string", "description": "Only the gaps of this theorem"},
                "use_model": {"type": "boolean", "default": False,
                              "description": "Also let prover's own model work on the open gaps"},
                "max_steps": {"type": "integer", "default": 8, "minimum": 1, "maximum": 100},
                "write": {"type": "boolean", "default": False, "description": "Put the proofs into the file"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "try_proofs",
        "description": (
            "Try several proofs for one `sorry` at once, without editing the file. For each: does it work, what is the "
            "error, which goals are left. Names that do not exist are answered with similar ones that do."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": _PATH, "line": {**_LINE, "description": "The line of the `sorry`"},
                "proofs": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 24,
                           "description": "Tactic proofs, such as \"simp\" or \"intro h\\nexact h.symm\""},
            },
            "required": ["path", "line", "proofs"],
        },
    },
    {
        "name": "check_file",
        "description": (
            "Verify a finished Lean file: it compiles, has no `sorry`, uses only the standard axioms, runs no program "
            "while it is checked, and Lean's kernel accepts it again. With `against`, every theorem must also mean "
            "exactly what it means in that file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"path": _PATH, "against": {"type": "string", "description": "A .lean file with the statements to prove"}},
            "required": ["path"],
        },
    },
    {
        "name": "disprove",
        "description": (
            "Look for a counterexample to a Lean statement before spending time on a proof. A counterexample is checked "
            "by Lean's kernel. Finding none proves nothing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"statement": {"type": "string", "description": "For example: ∀ n : ℕ, n ^ 2 < 2 ^ n"}},
            "required": ["statement"],
        },
    },
    {
        "name": "find_lemmas",
        "description": (
            "Search the lemmas that a Lean file can use, offline and in the project's own version. The query is a name "
            "that may be wrong (Nat.succ_le_of_lt_succ), a goal as Lean prints it (a b : ℤ ⊢ |a + b| ≤ |a| + |b|, one "
            "hypothesis per line), or a statement with its variables ((a b : ℤ) : |a + b| ≤ |a| + |b|). For goals and "
            "statements, lemmas built from the same constants come first. Returns full signatures."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "path": {**_PATH, "description": "The file whose imports to search (default: all of Mathlib)"},
                "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 30},
            },
            "required": ["query"],
        },
    },
]


def _lean_file(name: str) -> Path:
    path = Path(name).expanduser().absolute()
    if path.suffix != ".lean" or not path.is_file():
        raise ValueError(f"not a Lean file: {name}")
    return path


def _may_write(path: Path) -> bool:
    """A rule that keeps the editing tools away from a file holds here too."""
    store = PermissionStore()
    return all(store.lookup(tool, {"path": str(path)}, path.parent) != "deny" for tool in ("edit", "write"))


def project_status(args: dict, progress: Progress, stop: Stop) -> dict:
    return status.project_status(Path(args["path"]).expanduser().absolute()).as_dict()


def fill_gaps(args: dict, progress: Progress, stop: Stop) -> dict:
    path = _lean_file(args["path"])
    model, write = args.get("use_model", False), args.get("write", False)
    if write and not _may_write(path):
        raise ValueError(f"your permissions do not allow changes to {path}")

    def tell(event: str, gap: fill.Gap) -> None:
        progress(f"line {gap.line}: {gap.status if event != 'tried' else f'attempt {len(gap.failures)} did not work'}")

    outcome = fill.fill_file(path, args.get("line"), args.get("declaration"), ask=fill.model_asker(None) if model else None,
                             rounds=args.get("max_steps", 8), on_event=tell, should_stop=stop)
    changed = outcome.text != outcome.original
    written = False
    if changed and write:
        if path.read_bytes().decode("utf-8") != outcome.original:
            raise ValueError("the file was edited in the meantime, so it was not overwritten")
        fill.write_file(path, outcome.text)
        written = True
    return {"gaps": [g.as_dict() for g in outcome.gaps], "written": written,
            **({"diff": fill.diff(path.name, outcome.original, outcome.text)} if changed else {})}


def try_proofs(args: dict, progress: Progress, stop: Stop) -> dict:
    path, line = _lean_file(args["path"]), args["line"]
    text = path.read_text(encoding="utf-8")
    project = leantool.open_project(path)
    setup = leantool.file_setup(project, path)
    with project.workdir() as workdir:
        session = fill.Session(project, setup, workdir, str(path))
        gap = next((g for g in session.gaps(text, session.scan(text)) if g.line == line), None)
        if gap is None:
            raise ValueError(f"no `sorry` on line {line}")
        answer = session.scan(text, tries=[[gap.index, args["proofs"]]])
        results = []
        for proof, tried in zip(args["proofs"], answer["sorries"][gap.index]["attempts"], strict=True):
            hint = session.corrections(text, tried["error"]) if tried["error"] else ""
            results.append({"proof": proof, "works": tried["ok"], **{key: value for key, value in (
                ("found", fill.winner([tried]) if tried["ok"] and proof.endswith("?") else None),
                ("error", fill.readable(tried["error"]) if tried["error"] else None),
                ("goals", tried["goals"]), ("hint", hint)) if value}})
    return {"goals": gap.goals, "results": results}


def check_file(args: dict, progress: Progress, stop: Stop) -> dict:
    against = args.get("against")
    return check.check_path(_lean_file(args["path"]), _lean_file(against) if against else None).as_dict()


def disprove_statement(args: dict, progress: Progress, stop: Stop) -> dict:
    return disprove.disprove_statement(args["statement"]).as_dict()


def _read_goal(session: fill.Session, text: str, query: str) -> tuple[str, names.Parts | None]:
    """A goal the way Lean prints it, with the constants in it if Lean understands the query."""
    head, turnstile, target = query.rpartition("⊢")
    given = [" ".join(line.split()) for line in re.sub(r"\n\s+", " ", head).splitlines() if " : " in line and ":=" not in line]
    statement = f"{' '.join(f'({line})' for line in given)} : {target}" if turnstile else query
    header = "\n".join(line for line in text.splitlines() if line.startswith(("import ", "open ")))
    try:
        answer = session.scan(f"{header}\n\n{disprove.as_theorem(statement)}\n", tactics=[])
        gap = answer["sorries"][-1]
        return gap["goals"][0], gap["parts"][0]
    except (leantool.LeanToolError, LookupError):
        return query if turnstile else f"⊢ {query}", None


def find_lemmas(args: dict, progress: Progress, stop: Stop) -> dict:
    path = _lean_file(args["path"]) if args.get("path") else leantool.bundled_root() / "Statement.lean"
    text = path.read_text(encoding="utf-8") if args.get("path") else disprove.HEADER
    query, limit = args["query"], args.get("limit", 8)
    project = leantool.open_project(path)
    setup = leantool.file_setup(project, path) if args.get("path") else dict(leantool.PLAIN_SETUP)
    with project.workdir() as workdir:
        known = names.load(project, setup, workdir, text, 900)
        if " " in query.strip():
            goal, parts = _read_goal(fill.Session(project, setup, workdir, path.name), text, query)
            # First what says the same, then what would help to prove it.
            same = [name for name, *_ in known.related(parts, 3)] if parts else []
            found = (list(dict.fromkeys([*same, *known.about(goal, limit, parts)]))[:limit]
                     or known.search(names.goal_words(goal)[0], limit))
        else:
            found = known.search(names.words(query), limit)
        shown = names.signatures(project, setup, workdir, text, found, 900) if found else {}
    return {"exists": query.strip() in known, "lemmas": [shown.get(name, name) for name in found]}


HANDLERS: dict[str, Callable[[dict, Progress, Stop], dict]] = {
    "project_status": project_status, "fill_gaps": fill_gaps, "try_proofs": try_proofs, "check_file": check_file,
    "disprove": disprove_statement, "find_lemmas": find_lemmas,
}
