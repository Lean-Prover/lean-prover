"""`prover status`: which theorems of a project are finished, and what the others wait for."""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from agent import main, status
from tests.lean_project import make_project, needs_lean

BASIC = """\
/-- Nobody has proved this. -/
axiom Demo.assumed : 1 + 1 = 2

theorem Demo.gap (a b : Nat) : a + b = b + a := by
  sorry

theorem Demo.done (a : Nat) : a + 0 = a := rfl

def Demo.value : { n : Nat // n + 0 = n } := ⟨3, Demo.done 3⟩
"""
MORE = """\
import Demo.Basic

theorem uses_gap (a b : Nat) : b + a = a + b := by
  have h : a + b = b + a ∧ True := ⟨Demo.gap a b, trivial⟩
  exact h.1.symm

theorem on_top (a : Nat) : a + 1 = 1 + a := uses_gap 1 a

private theorem small_gap : 2 + 2 = 4 := sorry

theorem from_axiom : 2 = 1 + 1 := Demo.assumed.symm

theorem computed : 10 + 10 = 20 := by native_decide

theorem same_name : True := trivial
"""
OTHER = """\
/-- Two files that never meet may use the same names. -/
theorem same_name : 1 = 2 := sorry

theorem alone : 1 = 2 := same_name
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    root = make_project(tmp_path_factory.mktemp("status") / "demo")
    (root / "Demo" / "Basic.lean").write_text(BASIC, encoding="utf-8")
    (root / "Demo" / "More.lean").write_text(MORE, encoding="utf-8")
    (root / "Demo" / "Other.lean").write_text(OTHER, encoding="utf-8")
    (root / "scratch").mkdir()
    (root / "scratch" / "Notes.lean").write_text("theorem x : 1 = 2 := sorry\n", encoding="utf-8")
    subprocess.run(["lake", "build", "Demo.Basic", "Demo.More", "Demo.Other"], cwd=root, check=True,
                   capture_output=True, timeout=300)
    (root / "Demo.lean").unlink()
    return root


def _run(capsys, *argv: str) -> tuple[int, str]:
    with pytest.raises(SystemExit) as done:
        main.cli(["status", *argv])
    out = capsys.readouterr()
    return done.value.code, out.out + out.err


@needs_lean
def test_gaps_come_with_the_theorems_that_wait_for_them(project, capsys) -> None:
    found = status.project_status(project)
    assert [(g.name, g.place, g.needed_by) for g in found.gaps] == [
        ("Demo.gap", "Demo/Basic.lean:4", ["on_top", "uses_gap"]),
        ("same_name", "Demo/Other.lean:2", ["alone"]),              # not the one in More.lean
        ("small_gap", "Demo/More.lean:9", [])]
    assert [(a.name, a.needed_by) for a in found.assumed] == [("Demo.assumed", ["from_axiom"])]
    assert [c.name for c in found.compiled] == ["computed"]
    assert (found.theorems, found.finished) == (10, 4)               # done, from_axiom, computed, same_name
    assert found.changed == [] and found.missing == ["scratch/Notes.lean"]

    code, text = _run(capsys, str(project / "Demo" / "Basic.lean"))          # a file finds its project
    assert code == 1 and text == """\
demo: 4 of 10 theorems are finished.

Left to prove, the most needed first:
  Demo/Basic.lean:4  Demo.gap   holds up on_top, uses_gap
  Demo/Other.lean:2  same_name  holds up alone
  Demo/More.lean:9   small_gap

Assumed without proof:
  Demo/Basic.lean:2  Demo.assumed  used by from_axiom

Trusts compiled code (`native_decide`):
  Demo/More.lean:13  computed

Not part of the build: scratch/Notes.lean
"""


@needs_lean
def test_files_changed_since_the_build(project, capsys) -> None:
    file = project / "Demo" / "Other.lean"
    before = file.stat()
    os.utime(file, (time.time() + 5, time.time() + 5))
    try:
        code, text = _run(capsys, str(project), "--json")
    finally:
        os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
    answer = json.loads(text)
    assert code == 1 and answer["ok"] is False and answer["changed"] == ["Demo/Other.lean"]


def test_places_without_a_project(tmp_path, capsys) -> None:
    code, text = _run(capsys, str(tmp_path))
    assert code == 2 and "no Lean project in" in text
    code, text = _run(capsys, str(tmp_path / "none"))
    assert code == 2 and "no such file or folder" in text


def test_long_lists_are_cut_short() -> None:
    found = status.Status(status.Path("/x/demo"), 9, 2, gaps=[
        status.Item("a", "theorem", "A.lean", 1, ["b", "c", "d", "e", "f"])])
    assert status.render(found).endswith("  A.lean:1  a  holds up b, c, d and 2 more")
