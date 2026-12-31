"""Independent check of a finished Lean file — ``prover check``.

A clean build does not mean that the theorem you care about was proved: a file
can contain `sorry`, add axioms, turn off kernel checking, or quietly change
what a statement means (for example with a local instance that redefines `≤`).

So the file is compiled, and the compiled result is then examined from the
outside, in a second process that only reads it as data:

1. it compiles without errors;
2. nothing in it is left as `sorry`;
3. only standard axioms and explicit assumptions from the reviewed spec are used;
4. with a spec, every statement and every definition it uses is the same as in
   the spec, compared after elaboration and not as text;
5. ``leanchecker`` reports the expected module and replays it against trusted imports.

Compiling executes macros and tactics. Use trusted inputs or a separately
reviewed isolation boundary. Kernel replay does not sandbox compilation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import leantool
from .leantool import Project
from .proofkit.modules import Signal, current, local_inputs, observe_project, signal
from .proofkit.report import STANDARD as STANDARD_AXIOMS
from .proofkit.report import _pinned_inputs, _target_evidence, matches_theorem_reply
from .proofkit.toolchain import PIN, read_pin

# Lean builds the module name into the names of private and unnamed
# declarations, so spec and proof are compiled under one name, in two folders.
MODULE = "ProverTarget"
_ARTIFACTS = (".olean", ".olean.private", ".olean.server", ".ir")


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
    # None means replay was skipped or unavailable. See findings and scope.
    replayed: bool | None = None
    seconds: float = 0.0
    # What exactly was checked, so that others can check the same thing: the
    # hash of each file, the version of Lean and the revision of every package.
    receipt: dict = field(default_factory=dict)
    audit_ok: bool = False
    target_matched: bool = False
    targets: list[str] = field(default_factory=list)
    allowed_axioms: list[str] = field(default_factory=list)
    partial: bool = False
    olean_sha256: str = ""
    source_sha256: str = ""
    spec_sha256: str = ""
    toolchain: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """Operation success, including diagnostics and partial previews."""
        return self.audit_ok and not self.findings

    @property
    def verified(self) -> bool:
        return (self.ok and self.replayed is True and self.target_matched and not self.partial
                and _pinned_inputs(self.toolchain, self.source_sha256, self.spec_sha256, self.olean_sha256)
                and _target_evidence(self.targets, self.theorems, self.axioms, self.allowed_axioms))

    @property
    def verdict(self) -> str:
        if self.verified:
            return "verified"
        if self.findings and self.findings[0].kind not in ("unavailable", "timed_out", "disabled"):
            return "rejected"
        return "unverified"

    @property
    def scope(self) -> str:
        if self.partial:
            return "partial"
        if self.targets:
            return "theorem"
        return "declarations" if self.target_matched else "file"

    def as_dict(self) -> dict:
        return {"ok": self.ok, "verified": self.verified, "verdict": self.verdict,
                "scope": self.scope, "theorem_targets": list(self.targets), **asdict(self)}


@dataclass(slots=True)
class Module:
    """What a compiled file declares."""

    constants: dict[str, dict]
    axioms: list[str]
    source_sha256: str = ""
    toolchain: dict[str, str] = field(default_factory=dict)
    folder: Path | None = None
    artifacts: dict[str, str] = field(default_factory=dict)
    observations: dict[Path, Signal] = field(default_factory=dict)

    def unchanged(self) -> bool:
        return (all(signal(path) == mark for path, mark in self.observations.items())
                and (self.folder is None or _artifacts(self.folder) == self.artifacts))

    def written(self) -> list[dict]:
        """Declarations the author wrote, in order; what Lean generated is left out."""
        return sorted((c for c in self.constants.values() if c["line"] is not None), key=lambda c: c["line"])


def inspect(project: Project, folder: Path, timeout: float, *, negate: bool = False) -> Module:
    """Read what the module compiled into `folder` declares."""
    query = {"command": "inspect", "module": MODULE, "negate": negate}
    answer = leantool.call(project, query, folder, timeout, extra_path=folder)
    constants = {}
    for c in answer["constants"]:
        if c["name"] in constants:
            raise leantool.LeanToolError(f"ambiguous Lean declaration {c['name']}")
        constants[c["name"]] = c
    return Module(constants, answer["axioms"])


def compare(spec: Module, target: Module) -> list[Finding]:
    """Everything the spec states that the target does not state identically.

    Follows the definitions a statement uses, so changing one of those counts
    as changing the statement. Proofs may differ. Only an explicit placeholder
    for an entire written value lets the target supply that definition. A gap
    inside an expression does not release the rest of that expression.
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
        if ours["kind"] in ("def", "opaque"):
            if not ours["value"] or not theirs["value"]:
                findings.append(Finding("statement", f"cannot compare the definition of `{name}`", name, line))
                return False
            open_value = where is not None and ours["hole"] is True and ours.get("open_value") is True
            if not open_value:
                parts.append((ours["value"], theirs["value"]))
        used = [n for mine, _ in parts for n in mine["used"]] + ours["parts"]
        verdicts_below = [same(n) for n in used if n != name]    # look at all of them
        if (ours["private"] == theirs["private"] and (where is None or line is not None)
                and all(a["text"] == b["text"] for a, b in parts)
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


def _hash(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _artifacts(folder: Path) -> dict[str, str]:
    """Bind inspection and replay to the same compiled module, including sidecars."""
    artifacts = {}
    for suffix in _ARTIFACTS:
        file = folder / (MODULE + suffix)
        if file.is_symlink():
            raise leantool.LeanToolError("unexpected link in the compiled module")
        if file.is_file():
            artifacts[suffix] = _hash(file)
    if ".olean" not in artifacts:
        raise leantool.LeanToolError("Lean produced no compiled module")
    return artifacts


def _tools(project: Project) -> dict[str, str]:
    compiler = Path(project.lean)
    checker = compiler.with_name("leanchecker")
    return {"pin": read_pin(project.root),
            "lean_sha256": _hash(compiler) if compiler.is_file() else "",
            "leanchecker_sha256": _hash(checker) if checker.is_file() else "",
            "inspector_source_sha256": _hash(leantool.TOOL)}


def _compiler(project: Project, timeout: float) -> dict[str, str]:
    tools = _tools(project)
    if tools["pin"] == PIN:
        status, stdout, _ = project.run(["--version"], min(30, timeout))
        version = re.escape(PIN.rsplit(":v", 1)[1])
        if status or not tools["lean_sha256"] or not re.match(rf"^Lean \(version {version}[, )]", stdout):
            raise leantool.LeanToolError(f"installed Lean does not match {PIN}")
    return tools


def _compile(project: Project, source: Path, setup: dict, folder: Path,
             timeout: float, *, negate: bool = False) -> tuple[Module | None, dict[str, str], list[Finding]]:
    """Scratch directories may be reused by fill. Never inspect an earlier attempt."""
    origin = source.resolve()
    revision = signal(origin)
    blob = source.read_bytes()
    before = hashlib.sha256(blob).hexdigest()
    watched = {}
    local_inputs(project.root, blob.decode(errors="replace"), "", lambda: None, observe=watched)
    observed = {project.root / name: mark for name, mark in watched.items()}
    tools = _compiler(project, timeout)
    for suffix in _ARTIFACTS:
        (folder / (MODULE + suffix)).unlink(missing_ok=True)
    compiled = leantool.compile_file(project, source, setup, MODULE, folder, timeout)
    if errors := compiled.errors():
        return None, {}, [Finding("error", m["text"], line=m["line"] or None) for m in errors]
    if not compiled.ok:
        raise leantool.LeanToolError("Lean did not finish compiling the module")
    artifacts = _artifacts(folder)
    for suffix in _ARTIFACTS:
        path = (folder / (MODULE + suffix)).resolve()
        observed[path] = signal(path)
    module = inspect(project, folder, timeout, negate=negate)
    module.source_sha256 = before
    module.toolchain, module.folder, module.artifacts = tools, folder, artifacts
    module.observations = observed
    if (signal(origin) != revision or _hash(source) != before or not module.unchanged()
            or _tools(project) != tools):
        raise leantool.LeanToolError("module changed during inspection")
    return module, artifacts, []


def verify(project: Project, source: Path, setup: dict, workdir: Path, *,
           spec: Module | Callable[[], Module | None] | None = None, allowed: Iterable[str] = STANDARD_AXIOMS,
           replay: bool = True, timeout: float = 300, retain_gaps: frozenset[str] = frozenset()) -> Report:
    """Check a candidate in project scratch space against independent declarations.

    Only declarations written in a reviewed spec can grant assumptions. A preview
    may retain specified old holes, but can never verify a theorem.
    """
    started = time.monotonic()
    report = Report(file=str(source))
    before = _hash(source), signal(source.resolve()), leantool.build_state(project.root)
    report.source_sha256 = before[0]
    if os.environ.get("PROVER_COMPARATOR", "").strip().lower() not in ("", "off", "0"):
        raise leantool.LeanToolError("the Python checker supports only the kernel replay profile")
    target, artifacts, report.findings = _compile(project, source, setup, workdir, timeout)
    # Always collect the independent compilation, even when the candidate
    # failed. Its identity and errors belong to the same attempted check.
    spec = spec() if callable(spec) else spec
    if spec is not None:
        report.spec_sha256 = spec.source_sha256
        report.targets = sorted(c["name"] for c in spec.written() if c["kind"] == "theorem")
    if target is not None:
        report.olean_sha256 = artifacts[".olean"]
        report.toolchain = target.toolchain
        report.theorems = [{"name": c["name"], "line": c["line"], "axioms": sorted(c["axioms"])}
                           for c in target.written() if c["kind"] == "theorem"]
        report.axioms = sorted(target.axioms)
        assumptions = {c["name"] for c in spec.written() if c["kind"] == "axiom"} if spec else set()
        report.allowed_axioms = sorted((set(allowed) | assumptions) - {"sorryAx"})
        report.findings, report.partial = _soundness(target, set(report.allowed_axioms), spec, retain_gaps)
        if spec is not None:
            if spec.toolchain and spec.toolchain != target.toolchain:
                raise leantool.LeanToolError("the specification and candidate used different toolchains")
            differences = compare(spec, target)
            if not spec.written():
                differences.append(Finding("missing", "the specification has no declarations to compare"))
            report.target_matched = not differences
            report.findings += differences
        report.audit_ok = not report.findings
        if report.audit_ok and spec is not None and report.toolchain.get("pin") != PIN:
            report.findings.append(Finding("unavailable", f"verification requires a project pinned to {PIN}"))
        elif report.audit_ok and replay:
            report.replayed, problem = replay_kernel(project, workdir, timeout)
            if report.replayed is not True:
                kind = "kernel" if report.replayed is False else "unavailable"
                if report.replayed is None and "timeout after" in problem:
                    kind = "timed_out"
                report.findings.append(Finding(kind, problem or "kernel replay unavailable"))
        elif report.audit_ok and spec is not None:
            report.findings.append(Finding("disabled", "verification against a specification requires kernel replay"))
        if not target.unchanged() or spec is not None and not spec.unchanged():
            raise leantool.LeanToolError("compiled module changed during verification")
        if report.replayed is True and _tools(project) != report.toolchain:
            raise leantool.LeanToolError("toolchain changed during verification")
    if (_hash(source), signal(source.resolve()), leantool.build_state(project.root)) != before:
        raise leantool.LeanToolError("source or project changed during verification")
    report.seconds = round(time.monotonic() - started, 1)
    return report


def _soundness(target: Module, explained: set[str], spec: Module | None,
               retain_gaps: frozenset[str]) -> tuple[list[Finding], bool]:
    findings = []
    partial = False
    for c in target.written():
        name = c["name"]
        previous = spec.constants.get(name) if spec and retain_gaps else None
        if (c["kind"] in ("def", "opaque") and c["shape"] in ("unsafe", "unsafe or partial")
                or c["kind"] == "inductive" and c["shape"].endswith(" true")):
            findings.append(Finding("unsafe", f"`{name}` is unsafe or partial", name, c["line"]))
        extra = set(c["axioms"]) - explained
        if c["kind"] == "axiom" and name not in explained:
            findings.append(Finding("axiom", f"`{name}` is assumed, not proved", name, c["line"]))
            extra.discard(name)
        if c["hole"] or "sorryAx" in extra:
            extra.discard("sorryAx")
            if previous and ((c["hole"] and previous["hole"] and name in retain_gaps)
                             or (not c["hole"] and "sorryAx" in previous["axioms"])):
                partial = True
            else:
                text = ("is not finished: it contains `sorry`" if c["hole"]
                        else "depends on something unfinished: a `sorry` elsewhere")
                findings.append(Finding("gap" if c["hole"] else "unfinished", f"`{name}` {text}", name, c["line"]))
        if extra:
            findings.append(Finding(
                "axiom", f"`{name}` depends on {', '.join(_axiom_name(a) for a in sorted(extra))}", name, c["line"]))
    # Follow generated helpers too, even if no written theorem mentions them.
    unexplained = set(target.axioms) - explained - {a for c in target.written() for a in c["axioms"]}
    findings += [Finding("axiom", f"something in this file depends on {_axiom_name(a)}") for a in sorted(unexplained)]
    return findings, partial


def _axiom_name(axiom: str) -> str:
    if axiom == "sorryAx":
        return "`sorry`"
    if "native_decide" in axiom or axiom in ("Lean.ofReduceBool", "Lean.trustCompiler"):
        return f"`{axiom}` (compiled code is trusted instead of the kernel)"
    return f"the axiom `{axiom}`"


def replay_kernel(project: Project, folder: Path, timeout: float) -> tuple[bool | None, str]:
    """Replay the target declarations against trusted imports using Lean 4.33."""
    checker = Path(project.lean).with_name("leanchecker")
    if not checker.is_file() or not os.access(checker, os.X_OK):
        return None, "leanchecker is missing or not executable next to Lean"
    identity = _hash(checker), signal(checker.resolve())
    leantool.make_room()
    code, out, err = Project(project.root, project.env, str(checker)).run(
        ["--verbose", MODULE], timeout, extra_path=folder)
    if not checker.is_file() or (_hash(checker), signal(checker.resolve())) != identity:
        return None, "leanchecker changed during replay"
    # LeanChecker.lean accepts module prefixes. Require exactly this module,
    # then distinguish a replay failure from an absent module or a failed launch.
    reported = out.strip() == f"replaying {MODULE}"
    if code == 0:
        if not reported or err.strip():
            return None, f"leanchecker did not confirm a clean replay of {MODULE}"
        return True, ""
    detail = (err or out).strip()[-800:] or f"exit code {code}"
    if code == 1 and reported and f"leanchecker found a problem in {MODULE}" in err.splitlines():
        return False, f"kernel replay failed: {detail}"
    return None, f"kernel replay could not finish: {detail}"


def compile_spec(project: Project, source: Path, setup: dict, workdir: Path, timeout: float, *,
                 negate: bool = False) -> Module:
    """Load the statements a proof has to match. `sorry` is expected here."""
    folder = workdir / "spec"
    folder.mkdir(exist_ok=True)
    spec, _, errors = _compile(project, source, setup, folder, timeout, negate=negate)
    if spec is None:
        first = errors[0]
        raise leantool.LeanToolError(f"{source.name}:{first.line}: the spec does not compile: {first.text}")
    return spec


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
    return {"sha256": {str(f): _hash(f) for f in files}, "lean": lean, "packages": revisions,
            "project_sha256": project_digest(project.root)}


def project_digest(root: Path) -> str:
    """Content identity of the pinned toolchain and Lake resolution inputs."""
    project_hash = hashlib.sha256()
    for name in ("lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"):
        path = root / name
        if path.is_file():
            project_hash.update(name.encode())
            project_hash.update(bytes.fromhex(_hash(path)))
    return project_hash.hexdigest()


def check_path(path: Path, against: Path | None = None, *, replay: bool = True,
               timeout: float = 300) -> Report:
    """`prover check`: verify a file in the project that owns it."""
    if against and path.samefile(against):
        raise leantool.LeanToolError("the specification must be a separate file")
    files = [path, against] if against else [path]
    revisions = [(f.resolve(), signal(f.resolve())) for f in files]
    hashes = {str(f): _hash(f) for f in files}
    pin = os.environ.get("PROVER_SPEC_SHA256", "").strip()
    if pin and (against is None or hashes[str(against)] != pin):
        raise leantool.LeanToolError("the approved specification digest requires a matching --against file")
    project = leantool.open_project(path)
    before = receipt(project, *files)
    candidate = path.read_bytes().decode(errors="replace")
    reference = against.read_bytes().decode(errors="replace") if against else ""
    watched = observe_project(project.root, candidate, reference)

    def unchanged() -> bool:
        return (receipt(project, *files) == before and current(project.root, watched)
                and revisions == [(f.resolve(), signal(f.resolve())) for f in files])

    setup = leantool.file_setup(project, path)
    if before["sha256"] != hashes or not unchanged():
        raise leantool.LeanToolError(f"{path} or its project changed during setup: run the check again")

    def load_spec() -> Module:
        spec = compile_spec(project, against.resolve(), setup, workdir, timeout)
        if not spec.written():
            raise leantool.LeanToolError(f"{against} states nothing to compare with: it needs named theorems")
        return spec

    with project.workdir() as workdir, ThreadPoolExecutor(1) as pool:
        spec = pool.submit(load_spec).result if against else None
        report = verify(project, path.resolve(), setup, workdir, spec=spec, replay=replay, timeout=timeout)
    if not unchanged():
        raise leantool.LeanToolError(f"{path} or its project changed while it was being checked: run the check again")
    report.file, report.spec, report.receipt = str(path), str(against) if against else None, before
    return report


def verified_reply(report: dict, source_sha256: str, spec_sha256: str) -> bool:
    """Require an explicit proof verdict from this invocation for these exact inputs.

    This checks transport consistency. Never use it to import a saved verdict.
    """
    return matches_theorem_reply(report, source_sha256, spec_sha256)


# ---- output ----

def _display_names(report: Report) -> list[str]:
    """Do not count additional candidate lemmas as approved proof targets."""
    if report.scope in {"theorem", "declarations"}:
        return report.targets
    return [row["name"] for row in report.theorems]


def render(report: Report) -> str:
    """The report as plain text."""
    lines = []
    for f in sorted(report.findings, key=lambda f: f.line or 0):
        where = f"{report.file}:{f.line}: " if f.line else ""
        lines.append(f"  {where}{f.text}")
    if report.ok:
        names = _display_names(report)
        n = len(names)
        label = "verified" if report.verified else f"{report.scope} checked"
        head = f"{label}: {report.file} ({n} theorem{'' if n == 1 else 's'})"
        lines += [f"  {name}" for name in names[:50]]
        lines.append(f"  axioms: {', '.join(report.axioms) or 'none'}")
        if report.partial:
            lines.append("  preview retains unfinished proofs")
        if report.spec and report.target_matched:
            lines.append(f"  statements: same as {report.spec}")
        if report.replayed:
            lines.append("  kernel: target module replayed against trusted imports")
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

    label = "verified" if report.verified else f"{report.scope} checked"
    return "\n".join(
        f"::error file={report.file},line={f.line or 1},title=prover check::{escape(f.text)}" for f in report.findings
    ) or f"::notice file={report.file},title=prover check::{label}, {len(_display_names(report))} theorems"


def render_json(report: Report) -> str:
    return json.dumps(report.as_dict(), indent=2, ensure_ascii=False)
