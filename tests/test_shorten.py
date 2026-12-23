"""`prover shorten`: the same theorems, with shorter proofs (real Lean)."""

from __future__ import annotations

import json

import pytest

from agent import main, shorten
from agent.leantool import LeanToolError
from tests.lean_project import make_project, needs_lean

pytestmark = needs_lean

FILE = """\
/-- A comment that stays. -/
theorem long (a b : Nat) (h : a < b) : a + 1 ≤ b := by
  have first : a < b := h
  have second : a + 1 ≤ b := first
  exact second

theorem other (a : Nat) : a * 1 + 0 = a := by
  have unused : 1 + 1 = 2 := rfl
  simp

theorem short : 1 = 1 := rfl
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    return make_project(tmp_path_factory.mktemp("shorten") / "demo")


@pytest.fixture
def file(project):
    path = project / "Long.lean"
    path.write_text(FILE, encoding="utf-8")
    return path


def test_the_same_theorems_with_shorter_proofs(file) -> None:
    outcome = shorten.shorten_file(file, seconds=60)
    assert file.read_text(encoding="utf-8") == FILE                 # only the command writes
    assert {n for c in outcome.changes for n in c["declarations"]} == {"long", "other"}
    assert all(c["saved"] > 0 and c["steps"] for c in outcome.changes)
    assert outcome.report is not None and outcome.report.ok
    for kept in ("/-- A comment that stays. -/", "theorem long (a b : Nat) (h : a < b) : a + 1 ≤ b := ",
                 "theorem other (a : Nat) : a * 1 + 0 = a := ", "theorem short : 1 = 1 := rfl"):
        assert kept in outcome.text
    assert "second" not in outcome.text and "unused" not in outcome.text


def _run(*argv: str) -> int:
    with pytest.raises(SystemExit) as done:
        main.cli(["shorten", *argv])
    return done.value.code


def test_one_theorem_and_a_dry_run(file, capsys) -> None:
    assert _run(f"{file}:other", "--dry-run", "--json", "--seconds", "60") == 0
    answer = json.loads(capsys.readouterr().out)
    assert [c["declarations"] for c in answer["changes"]] == [["other"]]
    assert "exact second" in answer["text"] and "unused" not in answer["text"]
    assert file.read_text(encoding="utf-8") == FILE
    assert _run(f"{file}:other", "--seconds", "60") == 0
    assert "unused" not in file.read_text(encoding="utf-8")
    assert "1 shorter" in capsys.readouterr().out


@pytest.mark.parametrize("wrong", ["theorem t : 1 = 2 := by omega\n", "theorem t : missing := by simp\n"])
def test_a_broken_file_is_left_alone(file, capsys, wrong) -> None:
    broken = FILE + "\n" + wrong
    file.write_text(broken, encoding="utf-8")
    with pytest.raises(LeanToolError, match=r"Long\.lean:13: "):
        shorten.shorten_file(file, seconds=30)
    assert _run(str(file), "--seconds", "30") == 2
    assert "Long.lean:13: " in capsys.readouterr().err
    assert file.read_text(encoding="utf-8") == broken
