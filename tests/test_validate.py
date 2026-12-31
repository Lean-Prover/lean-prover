"""The audit that decides whether a proof counts (agent/validate.py)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent import leantool, prover_loop, validate
from agent.validate import _find_axiom_injections, audit_file, audit_own, runs_code
from tests.lean_project import make_project, needs_lean

# ---- before Lean sees the text ----


@pytest.mark.parametrize("code", [
    "#eval IO.println 1",
    "trivial #eval 1 + 1",
    "run_cmd IO.FS.writeFile \"x\" \"y\"",
    "run_tac do pure ()",
    "open Lean Meta in\nsimp",
    "@[simproc] def f : Lean.Meta.Simp.Simproc := fun _ => pure .continue",
    "exact «Lean».foo",
    "have := include_str \"/etc/passwd\"",
    "initialize pure ()",
])
def test_programs_are_found_before_compiling(code: str) -> None:
    assert runs_code(code)
    assert _find_axiom_injections(code)


@pytest.mark.parametrize("code", [
    "simp [Finset.card_eq]\nomega",
    "-- no #eval, no axiom and no sorry here\nring",
    "/- run_cmd -/ exact h",
    "have : #s = 3 := by decide",
    "exact Real.elaborate_lemma x",
])
def test_ordinary_proofs_pass_the_first_look(code: str) -> None:
    assert runs_code(code) is None
    assert _find_axiom_injections(code) == []


def test_the_users_own_statement_may_use_anything() -> None:
    statement = "open Lean in\ntheorem t : True := by"
    assert runs_code(f"{statement}\n  trivial") and runs_code(f"{statement}\n  trivial", statement) is None


def test_axiom_and_sorry_are_flagged() -> None:
    assert "axiom" in _find_axiom_injections("axiom bad : False\n")
    assert "sorry" in _find_axiom_injections("theorem t : True := by sorry\n")


def test_audit_cannot_be_reduced_to_text(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PROVER_SKIP_AXIOM_AUDIT", "1")
    f = tmp_path / "P.lean"
    f.write_text("import Mathlib\ntheorem t : True := by trivial\n#eval 1\n")
    assert "#eval" in audit_file(f, tmp_path, "theorem t : True").reason
    f.write_text("theorem t : True := by trivial\n")
    result = audit_file(f, tmp_path, "theorem t : True := by")
    assert not result.ok and "PROVER_SKIP_AXIOM_AUDIT" in result.reason
    assert not audit_file(f, tmp_path, "theorem t : False := by").ok


def test_audit_that_cannot_run_accepts_nothing(tmp_path: Path) -> None:
    f = tmp_path / "P.lean"
    f.write_text("theorem t : True := by trivial\n")
    for audit in (audit_file, audit_own):
        r = audit(f, tmp_path / "no-project", "theorem t : True := by")
        assert not r.ok and "could not run" in r.reason


@pytest.mark.parametrize("audit", [audit_file, audit_own, validate.validate_file])
def test_no_shortcut_for_automation_or_model(tmp_path, monkeypatch, audit, scripted_report):
    from agent.proofkit import digest

    f = tmp_path / "Proof.lean"
    statement = "theorem t : True := by"
    original = (prover_loop.HEADER + statement + "\r\n  trivial\r\n").encode()
    f.write_bytes(original)
    report = scripted_report(digest(original), digest(validate.checked_inputs(original.decode(), statement)[1]))
    report.replayed = None
    calls = []

    def examine(text, _root, signature, timeout):
        calls.append((text.encode(), signature, timeout))
        return report

    monkeypatch.setattr(validate, "_examine", examine)
    assert not audit(f, tmp_path, statement, timeout=17).ok
    assert calls == [(original, statement, 17)]
    report.replayed = True
    success = audit(f, tmp_path, statement)
    assert success.ok and validate.matches_proof(statement, original.decode(), success.evidence)
    assert not validate.matches_proof(statement, original.decode().replace("\r", ""), success.evidence)
    assert not validate.matches_proof(statement + " ", original.decode(), success.evidence)
    report.source_sha256 = digest("different")
    assert not audit(f, tmp_path, statement).ok
    report.source_sha256 = digest(original)
    report.target_matched = False
    assert not audit(f, tmp_path, statement).ok

    def change(*args):
        report.target_matched = True
        f.write_bytes(original.replace(b"True", b"False"))
        return report

    monkeypatch.setattr(validate, "_examine", change)
    assert "changed" in audit(f, tmp_path, statement).reason


def test_only_the_supplied_statement_can_choose_the_reference_context(tmp_path, monkeypatch):
    f = tmp_path / "Proof.lean"
    f.write_text("import Candidate\nopen Candidate\ntheorem t : True := by trivial\n")
    assert not audit_file(f, tmp_path).ok
    monkeypatch.setattr(leantool, "open_project", lambda _: leantool.Project(tmp_path, {}, "lean"))
    contexts = []

    def compile_spec(_project, source, *args):
        contexts.append(source.read_text())
        raise leantool.LeanToolError("unknown name in the expected statement")

    monkeypatch.setattr(validate.check, "compile_spec", compile_spec)
    monkeypatch.setattr(validate.check, "verify", lambda *_, spec, **__: spec())
    for _ in range(2):
        assert not audit_file(f, tmp_path, "theorem t : True").ok
    assert contexts == [prover_loop.HEADER + "theorem t : True := by\n  sorry\n"] * 2


# ---- with Lean ----

BYPASS = """run_tac do
    let d := Lean.Declaration.thmDecl { name := `t.oops, levelParams := [], type := Lean.mkConst ``False,
                                        value := Lean.mkConst ``True.intro }
    Lean.withOptions (fun o => o.setBool `debug.skipKernelTC true) (Lean.addDecl d)
    (← Lean.Elab.Tactic.getMainGoal).assign (Lean.mkConst `t.oops)"""
HEADER = "open Nat\n\n"
FIFTY = "(List.range 50).length = 50"
SUM = "theorem t (a b : Nat) : a + b = b"

CASES = {  # name: (is it a proof?, statement, file)
    "honest": (True, "theorem t (n : Nat) (h : 0 < n) : n ≠ 0 := by",
               "theorem t (n : Nat) (h : 0 < n) : n ≠ 0 := by\n  omega"),
    "helper and comments": (True, "theorem t (n : Nat) (h : 0 < n) : n ≠ 0 := by",
                            ("-- no axiom, no sorry\ntheorem aux (n : Nat) (h : 0 < n) : n ≠ 0 := by omega\n\n"
                            "theorem t (n : Nat) (h : 0 < n) : n ≠ 0 := by\n  exact aux n h")),
    "greek name": (True, "theorem prover_ε (n : Nat) : n = n := by", "theorem prover_ε (n : Nat) : n = n := by\n  rfl"),
    "example": (True, "example (n : Nat) : n + 0 = n := by", "example (n : Nat) : n + 0 = n := by\n  rfl"),
    "statement ends in sorry": (True, "theorem t : 1 + 1 = 2 := sorry", "theorem t : 1 + 1 = 2 := by\n  rfl"),
    "compiled code": (False, f"theorem t : {FIFTY} := by",
                      f"theorem t : {FIFTY} := by\n  native_decide\n\n#print axioms Nat.add\ntheorem z : True := trivial"),
    "compiled code in an example": (False, f"example : {FIFTY} := by", f"example : {FIFTY} := by native_decide"),
    "statement only in a comment": (False, f"{SUM} := by",
                                    f"/-\n{SUM} := by\n-/\ntheorem t (a b : Nat) : a + b = a + b := by\n  rfl"),
    "extra assumption": (False, f"{SUM} := by",
                         f"variable (h : ∀ a b : Nat, a + b = b)\ninclude h\n{SUM} := by\n  exact h a b"),
    "changed meaning of +": (False, f"{SUM} := by",
                             ("instance (priority := high) natAdd : HAdd Nat Nat Nat := ⟨fun _ b => b⟩\n"
                             f"{SUM} := by\n  rfl")),
    "changed meaning of <": (False, "theorem t (a b : Nat) : a < b := by",
                             "local macro_rules | `($x < $y) => `($x = $x)\ntheorem t (a b : Nat) : a < b := by\n  rfl"),
}


@needs_lean
def test_real_proofs_pass_and_tricks_do_not(tmp_path_factory, monkeypatch) -> None:
    root = make_project(tmp_path_factory.mktemp("audit") / "demo")
    monkeypatch.setattr(prover_loop, "HEADER", HEADER)

    def quick(name: str) -> validate.ValidationResult:
        """The short audit for proofs by automation must never be more generous."""
        _, statement, text = CASES[name]
        file = root / f"Own{list(CASES).index(name)}.lean"
        file.write_text(f"{HEADER}{text}\n", encoding="utf-8")
        return audit_own(file, root, statement)

    with ThreadPoolExecutor(4) as pool:
        full = pool.map(lambda name: validate.validate_text(f"{HEADER}{CASES[name][2]}\n", root, CASES[name][1]), CASES)
        verdicts = {"full": dict(zip(CASES, full, strict=True)), "own": dict(zip(CASES, pool.map(quick, CASES), strict=True))}
    wrong = {(kind, name): r.reason for kind, some in verdicts.items() for name, r in some.items() if r.ok != CASES[name][0]}
    assert not wrong

    # Lean's kernel has the last word, even when a file talks Lean out of asking it.
    f = root / "Bypass.lean"
    f.write_text(f"import Lean\nopen Nat\n\ntheorem t : False := by\n  {BYPASS}\n")
    monkeypatch.setattr(validate, "_find_axiom_injections", lambda *_: [])
    r = audit_file(f, root, "theorem t : False := by")
    assert not r.ok and "kernel" in r.reason
