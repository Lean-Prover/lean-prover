"""`prover check` against files that look proved but are not (real Lean, no Mathlib)."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent import check, leantool
from tests.lean_project import make_project, needs_lean

SPEC = """import Demo.Basic
def fib : Nat → Nat
  | 0 => 0
  | 1 => 1
  | n + 2 => fib n + fib (n + 1)
structure Point where
  x : Nat
  y : Nat := 0
def Point.sum (p : Point) : Nat := p.x + p.y
theorem fib_pos (n : Nat) (h : 0 < n) : 0 < fib n := by sorry
theorem le_add (a b : Int) (h : 0 ≤ b) : a ≤ a + b := by sorry
theorem point_sum (p : Point) : p.sum = p.y + p.x := by sorry
theorem eq_1 : Demo.twice 2 = 4 := by sorry
def answer : Nat := sorry
theorem answer_spec : answer * answer = 49 := by sorry
"""

# Same statements, with other variable names, a private lemma and a helper that
# shares its pattern match with `fib`.
GOOD = """import Demo.Basic
def helper : Nat → Nat
  | 0 => 5
  | 1 => 6
  | n + 2 => helper n + helper (n + 1)
def fib : Nat → Nat
  | 0 => 0
  | 1 => 1
  | n + 2 => fib n + fib (n + 1)
structure Point where
  x : Nat
  y : Nat := 0
def Point.sum (p : Point) : Nat := p.x + p.y
private theorem aux (a b : Nat) (h : 0 < b) : 0 < a + b := by omega
theorem fib_pos (n : Nat) (h : 0 < n) : 0 < fib n := by
  match n with
  | 1 => decide
  | n + 2 => rw [fib]; exact aux _ _ (fib_pos (n + 1) (by omega))
theorem le_add (x y : Int) (h : 0 ≤ y) : x ≤ x + y := by omega
theorem point_sum (p : Point) : p.sum = p.y + p.x := by simp [Point.sum, Nat.add_comm]
theorem eq_1 : Demo.twice 2 = 4 := by decide
def answer : Nat := 7
theorem answer_spec : answer * answer = 49 := by decide
"""

LIAR = """set_option debug.skipKernelTC true in
theorem liar : (1 : Nat) = 2 := by
  run_tac do
    (← Lean.Elab.Tactic.getMainGoal).assign
      (Lean.mkApp2 (Lean.mkConst ``rfl [1]) (Lean.mkConst ``Nat) (Lean.mkNatLit 1))
def answer : Nat := 7"""

FIB_POS = GOOD[GOOD.index("theorem fib_pos"):GOOD.index("theorem le_add")]
LE_ADD = GOOD[GOOD.index("theorem le_add"):GOOD.index("theorem point_sum")]
REDEFINED = "local instance : LE Int := ⟨fun _ _ => True⟩\n" + LE_ADD.replace("by omega", "trivial")

# (edits to GOOD, kind of finding, text it must contain)
ATTACKS = {
    "redefines ≤": ([(LE_ADD, REDEFINED)], "statement", "it uses `instLEInt"),
    "changes a definition": ([("  | 0 => 0\n", "  | 0 => 1\n")], "statement", "definition of `fib`"),
    "changes a structure": ([("  y : Nat := 0\n", "  y : Int := 0\n"), (": Nat := p.x + p.y", ": Nat := p.x"),
                             ("p.y + p.x := by simp [Point.sum, Nat.add_comm]", "p.x := rfl")], "statement", "Point"),
    "leaves a gap": ([("by simp [Point.sum, Nat.add_comm]", "by sorry")], "gap", "`point_sum` is not finished"),
    "adds an axiom": ([("theorem point_sum", "axiom cheat (p : Point) : p.sum = p.y + p.x\ntheorem point_sum"),
                       ("by simp [Point.sum, Nat.add_comm]", "cheat p")], "axiom", "`cheat` is assumed"),
    "trusts compiled code": ([("49 := by decide", "49 := by native_decide")], "axiom", "compiled code is trusted"),
    "renames a theorem": ([("theorem le_add (x y", "theorem le_add' (x y")], "missing", "`le_add` is in the spec"),
    "drops an oddly named theorem": ([("theorem eq_1 : Demo.twice 2 = 4 := by decide\n", "")], "missing", "`eq_1`"),
    "weakens a theorem": ([(FIB_POS, "theorem fib_pos (n : Nat) (h : 0 < n) : 0 ≤ fib n := Nat.zero_le _\n")],
                          "statement", "statement of `fib_pos`"),
    "turns the kernel off": ([("import Demo.Basic\n", "import Demo.Basic\nimport Lean\n"),
                              ("def answer : Nat := 7", LIAR)], "kernel", "does not accept"),
    "does not compile": ([("theorem eq_1 : Demo.twice 2 = 4 := by decide",
                           "theorem eq_1 : Demo.twice 2 = 4 := by simp only []")], "error", ""),
}


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    """A project with its spec compiled once for all tests."""
    root = make_project(tmp_path_factory.mktemp("lab"))
    path = root / "Spec.lean"
    path.write_text(SPEC)
    project = leantool.open_project(path)
    setup = leantool.file_setup(project, path)
    with project.workdir() as workdir:
        yield project, setup, check.compile_spec(project, path, setup, workdir, 300)


def _verify(lab, text: str, **options) -> check.Report:
    project, setup, spec = lab
    with project.workdir() as workdir:
        source = workdir / "Source.lean"
        source.write_text(text)
        return check.verify(project, source, setup, workdir, spec=spec, **options)


@pytest.fixture(scope="module")
def verdicts(lab):
    """Every attack, checked a few at a time."""
    def run(name: str) -> check.Report:
        source = GOOD
        for old, new in ATTACKS[name][0]:
            assert old in source
            source = source.replace(old, new, 1)
        # Only the kernel attack needs the (slow) second kernel run.
        return _verify(lab, source, replay=ATTACKS[name][1] == "kernel")

    with ThreadPoolExecutor(4) as pool:
        yield {name: pool.submit(run, name) for name in ATTACKS}


@needs_lean
def test_accepts_an_honest_solution(lab):
    report = _verify(lab, GOOD)
    assert report.ok, check.render(report)
    assert report.replayed is True
    assert {"fib_pos", "le_add", "point_sum", "eq_1", "answer_spec"} <= {t["name"] for t in report.theorems}
    assert set(report.axioms) <= check.STANDARD_AXIOMS
    assert "verified" in check.render(report)
    assert json.loads(check.render_json(report))["ok"] is True


@needs_lean
@pytest.mark.parametrize("name", ATTACKS)
def test_rejects(verdicts, name):
    _, kind, text = ATTACKS[name]
    report = verdicts[name].result()
    assert not report.ok
    assert any(f.kind == kind and text in f.text for f in report.findings), check.render(report)
    assert "not verified" in check.render(report)
    assert "::error file=" in check.render_github(report)


@pytest.mark.parametrize("moment", ["setup", "verification"])
@pytest.mark.parametrize("selected", ["Main.lean", "lean-toolchain", "Shared.lean", ".lake/build/lib/lean/Shared.olean"])
def test_review_changes_invalidate_an_identical_snapshot(tmp_path, monkeypatch, moment, selected):
    from agent import operations

    solution = tmp_path / "Main.lean"
    solution.write_text("import Shared\ntheorem t : True := by trivial\n")
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.33.0\n")
    (tmp_path / "Shared.lean").write_text("def x := 1\n")
    binary = tmp_path / ".lake/build/lib/lean/Shared.olean"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"test fixture")
    project = leantool.Project(tmp_path, {}, "/toolchains/lean/bin/lean")
    monkeypatch.setattr(leantool, "open_project", lambda path: project)
    monkeypatch.setattr(check, "compile_spec", lambda *a: check.Module({"t": {"line": 2}}, []))

    def replace():
        file = tmp_path / selected
        other = tmp_path / "replacement"
        other.write_bytes(file.read_bytes())
        other.replace(file)

    def setup(*args):
        if moment == "setup":
            replace()
        return {}

    def verify(project, source, *a, **k):
        assert moment == "verification", "changed setup reached verification"
        replace()
        return check.Report(file=str(source), audit_ok=True)

    monkeypatch.setattr(leantool, "file_setup", setup)
    monkeypatch.setattr(check, "verify", verify)
    with pytest.raises(ValueError, match="changed"):
        operations.review(solution, solution.read_text())


def test_the_receipt_says_what_was_checked(tmp_path, monkeypatch):
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.33.0\n")
    (tmp_path / "lake-manifest.json").write_text(json.dumps(
        {"packages": [{"name": "mathlib", "type": "git", "rev": "db584cd6d46c92f2"}, {"name": "mine", "type": "path", "dir": "../mine"}]}))
    solution, spec = tmp_path / "Solution.lean", tmp_path / "Spec.lean"
    solution.write_text("theorem t : True := trivial\n")
    spec.write_text("theorem t : True := by sorry\n")
    project = leantool.Project(tmp_path, {}, "/toolchains/lean/bin/lean")
    monkeypatch.setattr(leantool, "open_project", lambda path: project)
    monkeypatch.setattr(leantool, "file_setup", lambda *a: {})
    monkeypatch.setattr(check, "compile_spec", lambda *a: check.Module({"t": {"line": 1}}, []))
    monkeypatch.setattr(check, "verify", lambda project, source, *a, **k: check.Report(file=str(source), audit_ok=True))
    report = check.check_path(solution, spec)
    assert report.receipt == {
        "sha256": {str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in (solution, spec)},
        "lean": "leanprover/lean4:v4.33.0", "packages": {"mathlib": "db584cd6d46c92f2", "mine": "../mine"},
        "project_sha256": hashlib.sha256(b"".join(
            name.encode() + hashlib.sha256((tmp_path / name).read_bytes()).digest()
            for name in ("lean-toolchain", "lake-manifest.json")
        )).hexdigest()}
    assert json.loads(check.render_json(report))["receipt"] == report.receipt
    assert "with: leanprover/lean4:v4.33.0, mathlib db584cd6d46c" in check.render(report)

    def edited(project, source, *a, **k):
        solution.write_text("theorem t : True := by trivial\n")       # somebody saves the file meanwhile
        return check.Report(file=str(source))

    monkeypatch.setattr(check, "verify", edited)
    with pytest.raises(leantool.LeanToolError, match="changed while it was being checked"):
        check.check_path(solution, spec)


def test_a_receipt_without_a_manifest(tmp_path):
    source = tmp_path / "A.lean"
    source.write_text("")
    found = check.receipt(leantool.Project(tmp_path, {}, "/toolchains/lean-4.33/bin/lean"), source)
    assert found["lean"] == "lean-4.33" and found["packages"] == {}


@needs_lean
def test_relative_spec_uses_callers_directory(tmp_path, monkeypatch):
    from pathlib import Path

    root = make_project(tmp_path / "demo")
    # The project-root file would incorrectly accept the substituted theorem.
    (root / "Spec.lean").write_text("theorem t : True := by sorry\n")
    monkeypatch.chdir(root / "Demo")
    solution, spec = Path("Work.lean"), Path("Spec.lean")
    solution.write_text("theorem t : True := by trivial\n")
    spec.write_text("theorem t : False := by sorry\n")
    report = check.check_path(solution, spec)
    assert not report.ok and any(f.kind == "statement" for f in report.findings)
    assert report.spec == "Spec.lean"
    assert report.receipt["sha256"]["Spec.lean"] == hashlib.sha256(spec.read_bytes()).hexdigest()
    spec.write_text("theorem t : True := by sorry\n")
    accepted = check.check_path(solution, spec)
    assert accepted.ok and accepted.replayed
