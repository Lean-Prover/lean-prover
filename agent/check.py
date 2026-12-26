"""Independent check of a finished Lean file — ``prover check``.

A clean build does not mean that the theorem you care about was proved: a file
can contain `sorry`, add axioms, turn off kernel checking, or quietly change
what a statement means (for example with a local instance that redefines `≤`).

So the file is compiled, and the compiled result is then examined from the
outside, in a second process that only reads it as data:

1. it compiles without errors;
2. nothing in it is left as `sorry`;
3. every result rests on Lean's three standard axioms only;
4. with a spec, every statement and every definition it uses is the same as in
   the spec, compared after elaboration and not as text;
5. Lean's kernel accepts every declaration again (``leanchecker``).

Compiling runs the file's own macros and tactics. Against a file written to
attack the checker itself, use Lean's sandboxed ``lake comparator``.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import leantool
from .leantool import Project

STANDARD_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
# Lean builds the module name into the names of private and unnamed
# declarations, so spec and proof are compiled under one name, in two folders.
MODULE = "ProverTarget"


@dataclass(frozen=True, slots=True)
class Finding:
    """One reason why a file is not a valid proof."""

    kind: str        # error | gap | unfinished | axiom | missing | statement | kernel
    text: str
    name: str = ""
    line: int | None = None


@dataclass(slots=True)
class Report:
    file: str
    findings: list[Finding] = field(default_factory=list)
    # name, line and axioms of every theorem
    theorems: list[dict] = field(default_factory=list)
    axioms: list[str] = field(default_factory=list)
    spec: str | None = None
    # None: not asked for, or this Lean version has no leanchecker
    replayed: bool | None = None
    seconds: float = 0.0
    # What exactly was checked, so that others can check the same thing: the
    # hash of each file, the version of Lean and the revision of every package.
    receipt: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.findings

    def as_dict(self) -> dict:
        return {"ok": self.ok, **asdict(self)}


@dataclass(slots=True)
class Module:
    """What a compiled file declares."""

    constants: dict[str, dict]
    axioms: list[str]

    def written(self) -> list[dict]:
        """Declarations the author wrote, in order; what Lean generated is left out."""
        return sorted((c for c in self.constants.values() if c["line"] is not None), key=lambda c: c["line"])


def inspect(project: Project, folder: Path, timeout: float) -> Module:
    """Read what the module compiled into `folder` declares."""
    answer = leantool.call(project, {"command": "inspect", "module": MODULE}, folder, timeout, extra_path=folder)
    return Module({c["name"]: c for c in answer["constants"]}, answer["axioms"])


def compare(spec: Module, target: Module) -> list[Finding]:
    """Everything the spec states that the target does not state identically.

    Follows the definitions a statement uses, so changing one of those counts
    as changing the statement. Proofs may differ, and `sorry` in a definition
    of the spec is an open question the target may answer.
    """
    findings: list[Finding] = []
    verdicts: dict[str, bool] = {}

    def same(name: str) -> bool:
        """Is `name` declared alike in both? Reports the first difference."""
        if name in verdicts:
            return verdicts[name]
        verdicts[name] = True             # assume so while following cycles
        ours, theirs = spec.constants.get(name), target.constants.get(name)
        if ours is None:
            return True
        verdicts[name] = _same_declaration(ours, theirs)
        return verdicts[name]

    def _same_declaration(ours: dict, theirs: dict | None) -> bool:
        name, where = ours["name"], ours["line"]
        if theirs is None:
            findings.append(Finding("missing", f"`{name}` is in the spec (line {where}) but not here", name))
            return False
        line = theirs["line"]
        if ours["kind"] != theirs["kind"]:
            findings.append(Finding(
                "statement", f"`{name}` is a {theirs['kind']} here and a {ours['kind']} in the spec", name, line))
            return False
        parts = [(ours["type"], theirs["type"])]
        if ours["value"] and not ours["hole"] and ours["kind"] == "def":
            parts.append((ours["value"], theirs["value"] or {"text": "", "used": []}))
        used = [n for mine, _ in parts for n in mine["used"]] + ours["parts"]
        verdicts_below = [same(n) for n in used if n != name]    # look at all of them
        if (all(a["text"] == b["text"] for a, b in parts)
                and (ours["levels"], ours["shape"], ours["parts"])
                == (theirs["levels"], theirs["shape"], theirs["parts"])):
            return all(verdicts_below)
        new = sorted({n for _, b in parts for n in b["used"]} - set(used))
        what = "statement" if ours["kind"] in ("theorem", "axiom") else "definition"
        because = f": it uses {', '.join(f'`{n}`' for n in new)} from this file" if new else ""
        findings.append(Finding(
            "statement", f"the {what} of `{name}` is not the one in the spec (line {where}){because}", name, line))
        return False

    for constant in spec.written():
        same(constant["name"])
    return findings


def verify(project: Project, source: Path, setup: dict, workdir: Path, *,
           spec: Module | Callable[[], Module | None] | None = None, allowed: Iterable[str] = STANDARD_AXIOMS,
           replay: bool = True, timeout: float = 300) -> Report:
    """Check `source`; `workdir` must be a scratch folder of the project.

    Axioms the spec itself declares are assumptions its author made, so they
    are accepted along with the `allowed` ones. A spec that is still being
    compiled can be given as the function that waits for it.
    """
    started = time.time()
    report = Report(file=str(source))

    def done() -> Report:
        report.seconds = round(time.time() - started, 1)
        return report

    compiled = leantool.compile_file(project, source, setup, MODULE, workdir, timeout)
    if not compiled.ok:
        report.findings = [Finding("error", m["text"], line=m["line"] or None) for m in compiled.errors()]
        return done()
    target = inspect(project, workdir, timeout)
    spec = spec() if callable(spec) else spec
    report.theorems = [{"name": c["name"], "line": c["line"], "axioms": sorted(c["axioms"])}
                       for c in target.written() if c["kind"] == "theorem"]
    report.axioms = sorted(target.axioms)
    assumed = {c["name"] for c in spec.constants.values() if c["kind"] == "axiom"} if spec else set()
    report.findings = _soundness(target, assumed.union(allowed))
    if spec is not None:
        report.findings += compare(spec, target)
    if replay and report.ok:              # otherwise it is rejected already
        report.replayed, problem = replay_kernel(project, workdir, timeout)
        if problem:
            report.findings.append(Finding("kernel", problem))
    return done()


def _soundness(target: Module, explained: set[str]) -> list[Finding]:
    findings = []
    for c in target.written():
        extra = sorted(set(c["axioms"]) - explained)
        if c["kind"] == "axiom":
            if c["name"] not in explained:
                findings.append(Finding("axiom", f"`{c['name']}` is assumed, not proved", c["name"], c["line"]))
        elif "sorryAx" in extra:
            text = ("is not finished: it contains `sorry`" if c["hole"]
                    else "depends on something unfinished: a `sorry` elsewhere")
            findings.append(Finding("gap" if c["hole"] else "unfinished", f"`{c['name']}` {text}", c["name"], c["line"]))
        elif extra:
            findings.append(Finding(
                "axiom", f"`{c['name']}` depends on {', '.join(_axiom_name(a) for a in extra)}", c["name"], c["line"]))
    # The list above comes from a table inside the compiled file. This one was
    # found by following every proof, so it also covers generated helpers.
    unexplained = set(target.axioms) - explained - {a for c in target.written() for a in c["axioms"]}
    findings += [Finding("axiom", f"something in this file depends on {_axiom_name(a)}") for a in sorted(unexplained)]
    return findings


def _axiom_name(axiom: str) -> str:
    if axiom == "sorryAx":
        return "`sorry`"
    if "native_decide" in axiom or axiom in ("Lean.ofReduceBool", "Lean.trustCompiler"):
        return f"`{axiom}` (compiled code is trusted instead of the kernel)"
    return f"the axiom `{axiom}`"


def replay_kernel(project: Project, folder: Path, timeout: float) -> tuple[bool | None, str]:
    """Send every declaration of a compiled module through the kernel again."""
    checker = Path(project.lean).with_name("leanchecker")
    if not checker.exists():
        return None, ""
    leantool.make_room()
    code, out, err = Project(project.root, project.env, str(checker)).run([MODULE], timeout, extra_path=folder)
    if code == 0:
        return True, ""
    return False, f"the kernel does not accept this file: {(err or out).strip()[-800:] or f'exit code {code}'}"


def compile_spec(project: Project, source: Path, setup: dict, workdir: Path, timeout: float) -> Module:
    """Load the statements a proof has to match. `sorry` is expected here."""
    folder = workdir / "spec"
    folder.mkdir(exist_ok=True)
    compiled = leantool.compile_file(project, source, setup, MODULE, folder, timeout)
    if not compiled.ok:
        first = compiled.errors()[0]
        raise leantool.LeanToolError(f"{source.name}:{first['line']}: the spec does not compile: {first['text']}")
    return inspect(project, folder, timeout)


def receipt(project: Project, *files: Path) -> dict:
    """The versions and files that a result is about."""
    try:
        lean = (project.root / "lean-toolchain").read_text(encoding="utf-8").strip()
    except OSError:
        lean = Path(project.lean).parent.parent.name
    try:
        packages = json.loads((project.root / "lake-manifest.json").read_text(encoding="utf-8"))["packages"]
        revisions = {p["name"]: p.get("rev") or p.get("dir") or p["type"] for p in packages}
    except (OSError, ValueError, LookupError, TypeError):
        revisions = {}
    return {"sha256": {str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in files}, "lean": lean, "packages": revisions}


def check_path(path: Path, against: Path | None = None, *, replay: bool = True,
               timeout: float = 300) -> Report:
    """`prover check`: verify a file in the project that owns it."""
    project = leantool.open_project(path)
    setup = leantool.file_setup(project, path)
    files = [path, against] if against else [path]
    before = receipt(project, *files)

    def load_spec() -> Module:
        spec = compile_spec(project, against.resolve(), setup, workdir, timeout)
        if not spec.written():
            raise leantool.LeanToolError(f"{against} states nothing to compare with: it needs named theorems")
        return spec

    with project.workdir() as workdir, ThreadPoolExecutor(1) as pool:
        spec = pool.submit(load_spec).result if against else None
        report = verify(project, path.resolve(), setup, workdir, spec=spec, replay=replay, timeout=timeout)
    if receipt(project, *files) != before:
        raise leantool.LeanToolError(f"{path} or its project changed while it was being checked: run the check again")
    report.file, report.spec, report.receipt = str(path), str(against) if against else None, before
    return report


# ---- output ----

def render(report: Report) -> str:
    """The report as plain text."""
    lines = []
    for f in sorted(report.findings, key=lambda f: f.line or 0):
        where = f"{report.file}:{f.line}: " if f.line else ""
        lines.append(f"  {where}{f.text}")
    if report.ok:
        n = len(report.theorems)
        head = f"verified: {report.file} ({n} theorem{'' if n == 1 else 's'})"
        lines += [f"  {t['name']}" for t in report.theorems[:50]]
        lines.append(f"  axioms: {', '.join(report.axioms) or 'none'}")
        if report.spec:
            lines.append(f"  statements: same as {report.spec}")
        if report.replayed:
            lines.append("  kernel: every declaration checked again")
        elif report.replayed is None:
            lines.append("  kernel: not checked again (no leanchecker, or --no-replay)")
        if report.receipt:
            mathlib = report.receipt["packages"].get("mathlib")
            lines.append(f"  with: {report.receipt['lean']}" + (f", mathlib {mathlib[:12]}" if mathlib else ""))
    else:
        n = len(report.findings)
        head = f"not verified: {report.file} ({n} problem{'' if n == 1 else 's'})"
    return "\n".join([head, *lines])


def render_github(report: Report) -> str:
    """GitHub Actions annotations: findings appear on the changed lines."""
    def escape(text: str) -> str:
        return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")

    return "\n".join(
        f"::error file={report.file},line={f.line or 1},title=prover check::{escape(f.text)}" for f in report.findings
    ) or f"::notice file={report.file},title=prover check::verified, {len(report.theorems)} theorems"


def render_json(report: Report) -> str:
    return json.dumps(report.as_dict(), indent=2, ensure_ascii=False)
