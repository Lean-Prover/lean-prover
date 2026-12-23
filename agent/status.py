"""What is left to do in a project — ``prover status``.

A finished proof that uses an unfinished lemma is not finished. This reads what
`lake build` compiled, follows which declaration uses which, and puts the gaps
first that most theorems wait for.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import leantool


@dataclass(slots=True)
class Item:
    """A declaration that leaves something open, and the theorems that rest on it."""

    name: str
    kind: str
    file: str                          # from the root of the project
    line: int
    needed_by: list[str] = field(default_factory=list)

    @property
    def place(self) -> str:
        return f"{self.file}:{self.line}"

    def as_dict(self) -> dict:
        return {"name": self.name, "kind": self.kind, "file": self.file, "line": self.line, "needed_by": self.needed_by}


@dataclass(slots=True)
class Node:
    """A theorem, or anything else that leaves something open, in the map of a project."""

    name: str
    file: str
    line: int
    state: str                         # finished, gap, waits (it rests on a gap), assumed
    uses: list[int] = field(default_factory=list)          # places in `Status.nodes`


@dataclass(slots=True)
class Status:
    root: Path
    theorems: int = 0
    finished: int = 0                  # without a gap in them or in anything they use
    gaps: list[Item] = field(default_factory=list)
    assumed: list[Item] = field(default_factory=list)      # axioms of the project
    compiled: list[Item] = field(default_factory=list)     # `native_decide`: they trust the compiler
    changed: list[str] = field(default_factory=list)       # edited after they were compiled
    missing: list[str] = field(default_factory=list)       # never compiled
    nodes: list[Node] = field(default_factory=list)        # who uses whom: see status_map.py

    @property
    def ok(self) -> bool:
        return not (self.gaps or self.changed)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "root": str(self.root), "theorems": self.theorems, "finished": self.finished,
                **{name: [i.as_dict() for i in getattr(self, name)] for name in ("gaps", "assumed", "compiled")},
                "changed": self.changed, "missing": self.missing}


def project_status(path: Path) -> Status:
    """The state of the project that a folder or a file belongs to."""
    if not path.exists():
        raise ValueError(f"no such file or folder: {path}")
    root = leantool.find_root(path / "x" if path.is_dir() else path)
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"no Lean project in {path.resolve()} or above it")
    project = leantool.open_project(root / "x")
    built, sources, status = project.compiled(), project.sources(), Status(root)
    files: dict[str, str] = {}         # where each module was written
    # `src/A/B.lean` can be `src.A.B`, `A.B` or `B`: the longest name that was built.
    for _, file, module in sorted((i, f, m) for f, names in sources.items() for i, m in enumerate(names) if m in built):
        name = str(file.relative_to(root))
        if module not in files and name not in files.values():
            files[module] = name
            if file.stat().st_mtime > built[module][0].stat().st_mtime:
                status.changed.append(name)
    status.missing = [name for f in sources if (name := str(f.relative_to(root))) not in files.values()]
    if not files:
        raise leantool.LeanToolError(f"nothing is compiled in {root}: run `lake build` there first")
    with project.workdir() as workdir:
        answer = leantool.call(project, {"command": "status", "files": [
            [module, [str(part) for part in built[module]]] for module in sorted(files)]}, workdir, 300)
    _follow(answer["modules"], files, status)
    return status


def _follow(modules: list[dict], files: dict[str, str], status: Status) -> None:
    """Find out what every gap holds up."""
    homes: dict[str, list[str]] = defaultdict(list)        # the modules that declare a name
    imports = {m["module"]: [i.replace("«", "").replace("»", "") for i in m["imports"]] for m in modules}
    for m in modules:
        for d in m["declared"]:
            homes[d["name"]].append(m["module"])

    def seen_from(module: str) -> set[str]:
        found, todo = set(), [module]
        while todo:
            if (m := todo.pop()) not in found:
                found.add(m)
                todo += imports.get(m, [])
        return found

    users: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    kinds, items = {}, {}
    for m in modules:
        visible = None
        for d in m["declared"]:
            key = m["module"], d["name"]
            kinds[key] = d["kind"]
            items[key] = Item(d["name"], d["kind"], files[m["module"]], d["line"])
            for name in d["uses"]:
                home = homes[name]
                if len(home) > 1:      # files that never meet may use the same names
                    visible = seen_from(m["module"]) if visible is None else visible
                    home = [h for h in home if h in visible]
                users[home[0] if home else m["module"], name].append(key)

    def above(key: tuple[str, str]) -> set[tuple[str, str]]:
        """Everything that uses it, directly or not."""
        found: set[tuple[str, str]] = set()
        todo = [key]
        while todo:
            new = [u for u in users[todo.pop()] if u not in found]
            found.update(new)
            todo += new
        return found - {key}

    unfinished = set()
    for m in modules:
        for d in m["declared"]:
            key = m["module"], d["name"]
            if not (d["gap"] or d["compiled"] or d["kind"] == "axiom"):
                continue
            higher = above(key)
            items[key].needed_by = sorted(name for module, name in higher if kinds[module, name] == "theorem")
            if d["gap"]:
                unfinished |= {key, *higher}
            (status.gaps if d["gap"] else status.assumed if d["kind"] == "axiom" else status.compiled).append(items[key])
    theorems = {key for key, kind in kinds.items() if kind == "theorem"}
    status.theorems, status.finished = len(theorems), len(theorems - unfinished)
    for found in (status.gaps, status.assumed, status.compiled):
        found.sort(key=lambda i: (-len(i.needed_by), i.file, i.line))

    # The map leaves definitions out: what is used through them counts as used directly.
    open_ = {id(i): state for found, state in ((status.gaps, "gap"), (status.assumed, "assumed")) for i in found}
    shown = {key: k for k, key in enumerate(key for key in items if key in theorems or id(items[key]) in open_)}
    uses: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for used, those in users.items():
        for key in those:
            uses[key].append(used)
    for key in shown:
        near, seen, todo = set(), {key}, list(uses[key])
        while todo:
            if (used := todo.pop()) in seen:
                continue
            seen.add(used)
            if used in shown:
                near.add(shown[used])
            else:
                todo += uses[used]
        item = items[key]
        state = open_.get(id(item)) or ("waits" if key in unfinished else "finished")
        status.nodes.append(Node(item.name, item.file, item.line, state, sorted(near)))


# ---- output ----

def _some(names: list[str], most: int = 3) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _table(items: list[Item], holds: str) -> list[str]:
    place, name = max(len(i.place) for i in items), max(len(i.name) for i in items)
    return [f"  {i.place:<{place}}  {i.name:<{name}}  {f'{holds} {_some(i.needed_by)}' if i.needed_by else ''}".rstrip()
            for i in items]


def render(status: Status) -> str:
    out = [f"{status.root.name}: {status.finished} of {status.theorems} theorems are finished."]
    for title, items, holds in (("Left to prove, the most needed first:", status.gaps, "holds up"),
                                ("Assumed without proof:", status.assumed, "used by"),
                                ("Trusts compiled code (`native_decide`):", status.compiled, "used by")):
        if items:
            out += ["", title, *_table(items, holds)]
    if status.changed:
        out += ["", f"Changed since the last `lake build`: {_some(status.changed, 5)}"]
    if status.missing:
        out += ["", f"Not part of the build: {_some(status.missing, 5)}"]
    return "\n".join(out)


__all__ = ["Item", "Node", "Status", "project_status", "render"]
