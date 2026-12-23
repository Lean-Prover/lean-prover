"""Unit tests for the standard-benchmark importer (benchmark/import_standard.py).

Parsing is tested against synthetic MiniF2F-style files. The `--verify` pass
is tested with `lean.compile_only` mocked — no real Lake/Mathlib or network.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from agent.problems import load_problems
from benchmark import import_standard as im
from tests.lean_project import TOOLCHAIN, make_project, needs_lean


def write_problem(root: Path, rel: str, body: str) -> Path:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(body, encoding="utf-8")
    return f


SAMPLE = """import Mathlib

set_option maxHeartbeats 0

open BigOperators Real Nat Topology Rat

theorem aime_1983_p1
  (x y z w : ℕ)
  (ht : 1 < x ∧ 1 < y ∧ 1 < z) :
  x + y + z = w := by
  sorry
"""


def test_parse_single_theorem(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "p.lean", SAMPLE)
    p = im.parse_problem_file(f)
    assert p["id"] == "minif2f_aime_1983_p1"
    assert p["source_name"] == "aime_1983_p1"
    assert p["statement"].startswith("set_option maxHeartbeats 0\nopen BigOperators Real Nat Topology Rat\n")
    assert "theorem prover_aime_1983_p1" in p["statement"]
    assert "theorem aime_1983_p1" not in p["statement"]


def test_parse_renames_and_normalizes_sorry(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "p.lean", SAMPLE)
    p = im.parse_problem_file(f)
    # source's `:= by\n  sorry` is normalized to the repo's canonical suffix
    assert p["statement"].endswith(" := by\n  sorry")
    assert ":= by\n  sorry" in p["statement"]


def test_parse_drops_imports_and_comments(tmp_path: Path) -> None:
    body = """-- a header comment
/- a block
comment -/
import Mathlib
import MiniF2F.Test.foo

set_option maxHeartbeats 0

open BigOperators Real Nat

theorem foo (a : ℕ) : a = a := by sorry
"""
    f = write_problem(tmp_path, "p.lean", body)
    p = im.parse_problem_file(f)
    assert "import " not in p["statement"]
    assert "comment" not in p["statement"]
    assert "set_option maxHeartbeats 0" in p["statement"]
    assert "open BigOperators Real Nat" in p["statement"]


def test_parse_rejects_zero_or_many_theorems(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "zero.lean", "import Mathlib\n\ndef x := 1\n")
    with pytest.raises(ValueError, match="exactly one theorem"):
        im.parse_problem_file(f)
    f2 = write_problem(tmp_path, "two.lean", "import Mathlib\n\ntheorem a : True := by sorry\ntheorem b : False := by sorry\n")
    with pytest.raises(ValueError, match="exactly one theorem"):
        im.parse_problem_file(f2)


def test_import_minif2f_collects_and_sorts(tmp_path: Path) -> None:
    write_problem(tmp_path, "MiniF2F/Test/alpha.lean",
                  "import Mathlib\n\nset_option maxHeartbeats 0\n\nopen BigOperators Real Nat Topology Rat\n\ntheorem alpha (a : ℕ) : a = a := by sorry\n")
    write_problem(tmp_path, "MiniF2F/Test/beta.lean",
                  "import Mathlib\n\nset_option maxHeartbeats 0\n\nopen BigOperators Real Nat Topology Rat\n\ntheorem beta (a b : ℕ) : a + b = b + a := by sorry\n")
    problems = im.import_minif2f(tmp_path, "test")
    assert [p["id"] for p in problems] == ["minif2f_alpha", "minif2f_beta"]
    assert all(p["difficulty"] == "minif2f_test" for p in problems)
    assert all(p["source"] == "minif2f" for p in problems)


def test_import_minif2f_limit(tmp_path: Path) -> None:
    for name in "abcdefg":
        write_problem(tmp_path, f"MiniF2F/Test/{name}.lean",
                      f"import Mathlib\n\ntheorem {name} (a : ℕ) : a = a := by sorry\n")
    assert len(im.import_minif2f(tmp_path, "test", limit=3)) == 3
    assert len(im.import_minif2f(tmp_path, "test")) == 7


def test_import_minif2f_missing_split(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="expected split directory"):
        im.import_minif2f(tmp_path, "valid")


def test_verify_marks_compiling_and_flags_errors(tmp_path: Path, monkeypatch) -> None:
    problems = [
        {"id": "minif2f_good", "difficulty": "minif2f_test", "statement": "theorem prover_good : True := by\n  sorry"},
        {"id": "minif2f_bad", "difficulty": "minif2f_test", "statement": "theorem prover_bad : False := by\n  sorry"},
    ]
    written: list[str] = []

    def fake_compile_only(file: Path, _dir: Path, timeout: int = 60) -> tuple[int, str]:
        text = file.read_text()
        written.append(text)
        return (0, "") if "prover_good" in text else (1, "boom")

    monkeypatch.setattr(im.lean, "compile_only", fake_compile_only)
    monkeypatch.setattr(im.lean, "error_report", lambda _d, out, max_diags=8, context=4: f"REPORT({out})")

    checked = im.verify(problems, tmp_path, timeout=30)
    assert checked[0]["compiles"] is True and checked[0]["error"] == ""
    assert checked[1]["compiles"] is False
    assert "REPORT(boom)" in checked[1]["error"]
    # originals untouched
    assert "compiles" not in problems[0]
    # each statement under the agent header; one that compiles is compared with the original too,
    # for one that does not Lean is asked what its names mean
    assert len(written) == 4 and "`prover_good |" in written[1] and "`«False»" in written[3]
    assert not list(tmp_path.rglob("*.lean"))


def test_verify_header_prepended(tmp_path: Path, monkeypatch) -> None:
    problems = [{"id": "minif2f_x", "difficulty": "minif2f_test", "statement": "theorem prover_x : True := by\n  sorry"}]
    captured: list[str] = []

    def fake_compile_only(file: Path, _dir: Path, timeout: int = 60) -> tuple[int, str]:
        captured.append(file.read_text())
        return 0, ""

    monkeypatch.setattr(im.lean, "compile_only", fake_compile_only)
    im.verify(problems, tmp_path)
    assert captured[0].startswith("import Mathlib")
    assert "theorem prover_x : True := by" in captured[0]


@needs_lean
def test_statements_lean_cannot_read_are_flagged(tmp_path: Path, monkeypatch) -> None:
    project = make_project(tmp_path / "demo")
    monkeypatch.setattr(im, "HEADER", "import Lean\nimport Demo.Basic\n\nopen Nat\n\n")
    texts = ["theorem prover_a (n : Nat) : 0 ≤ n := by", "theorem prover_b (n : Nat : n = n := by",
             "theorem prover_c : missing = 1 := by", "theorem prover_d (n : Nat) : succ n = n + 1 := by",
             "open Nat in\ntheorem prover_e (n : Nat) : succ n = n + 1 := by"]
    problems = [{"id": re.search(r"prover_.", t)[0], "statement": f"{t}\n  sorry"} for t in texts]
    checked = im.verify(problems, project, parallel=2)
    assert [(p["id"], p["compiles"]) for p in checked] == [
        ("prover_a", True), ("prover_b", False), ("prover_c", False), ("prover_d", False), ("prover_e", True)]
    assert "unexpected token" in checked[1]["error"] and "missing" in checked[2]["error"]
    assert "not the same as the original" in checked[3]["error"]           # it leans on what our header opens


NAMES = """import Lean

def Left.range (n : Nat) : Nat := n
def Nat.range (n : Nat) : Nat := n + 1
def Left.size (n : Nat) : Nat := n
def half (n : Nat) : Nat := n / 2
def Nat.half (n : Nat) : Nat := n - 1
def Nat.size (s : String) : Nat := s.length
namespace Nat
scoped notation "φ" => Nat.succ
end Nat
def Monoid.lcm (n : Nat) : Nat := n
def Nat.lcm' (n : Nat) : Nat := n + 1
export Monoid (lcm)
"""


@needs_lean
@pytest.mark.parametrize("alone", [False, True])
def test_statements_keep_their_meaning_below_our_header(tmp_path: Path, monkeypatch, alone: bool) -> None:
    project = make_project(tmp_path / "demo")
    (project / "Demo" / "Basic.lean").write_text(NAMES)
    subprocess.run(["lake", "build"], cwd=project, check=True, capture_output=True, timeout=300)
    monkeypatch.setattr(im, "HEADER", "import Demo.Basic\n\nopen Nat\n\n")
    if alone:
        monkeypatch.setattr(im.leantool, "find_root", lambda _: None)
    texts = {
        # `range` would quietly become `Nat.range`, and `size` be ambiguous
        "open Left\ntheorem prover_a (range' n : Nat) : range n = n ∧ size n = n := by":
            "open Left\ntheorem prover_a (range' n : Nat) : Left.range n = n ∧ Left.size n = n := by",
        "theorem prover_b (φ : Nat → Nat) (hφ : φ 1 = 2) : φ 1 = 2 := by":
            "theorem prover_b («φ» : Nat → Nat) (hφ : «φ» 1 = 2) : «φ» 1 = 2 := by",
        "theorem prover_c (n : Nat) : lcm n = n := by": "theorem prover_c (n : Nat) : Monoid.lcm n = n := by",
        "theorem prover_i (n : Nat) : half n ≤ n := by": "theorem prover_i (n : Nat) : _root_.half n ≤ n := by",
        "universe u\ntheorem prover_d (α : Type u) (x : α) : x = x := by": None,
        "def twos : Nat → Nat\n  | 0 => 1\n  | n + 1 => 2 * twos n\ntheorem prover_e (n : Nat) : 0 < twos n := by": None,
        "structure Pair where\n  a : Nat\n  b : Fin a\ntheorem prover_f (p : Pair) : p.b.1 < p.a := by": None,
        "open Left\ndef f (n : Nat) := range n\ntheorem prover_g : f 1 = 1 := by":
            "open Left\ndef f (n : Nat) := Left.range n\ntheorem prover_g : f 1 = 1 := by",
        "namespace Own\ndef g (φ : Nat) := φ\nend Own\nopen Own in\ntheorem prover_h : g 1 = 1 := by":
            "namespace Own\ndef g («φ» : Nat) := «φ»\nend Own\nopen Own in\ntheorem prover_h : g 1 = 1 := by",
        "open Left\nnamespace Open\nsection\ndef own := 1\nend\ntheorem prover_j : range own = 1 := by":
            "open Left\nnamespace Open\nsection\ndef own := 1\nend\ntheorem prover_j : Left.range own = 1 := by",
    }
    if alone:
        texts = dict(list(texts.items())[:1])                      # a Lean of its own for every question
    problems = [{"id": str(i), "statement": f"{text}\n  sorry"} for i, text in enumerate(texts)]
    for (text, changed), p in zip(texts.items(), im.verify(problems, project, timeout=300), strict=True):
        assert p["error"] == "" and p["statement"] == f"{changed or text}\n  sorry"


@needs_lean
@pytest.mark.parametrize(("imported", "same"), [
    ("abbrev Original (n : Nat) := n + 1\ntheorem t (n : Nat) : n < Original n", True),
    ("theorem t (n : Nat) : n < n + 1", True),
    ("theorem t (n : Nat) : n < n + 2", False),
    ("theorem t (n : Nat) (h : n = n) : n < n + 1", False),
    ("def Original (n : Nat) := n + 2\ntheorem t (n : Nat) : n < Original n", False),
])
def test_both_versions_must_mean_the_same(tmp_path: Path, monkeypatch, imported: str, same: bool) -> None:
    monkeypatch.setattr(im, "HEADER", "import Lean\n\nopen Nat\n\n")
    text = im._both("abbrev Original (n : Nat) := n + 1\ntheorem t (n : Nat) : n < Original n := by\n  sorry", f"{imported} := by\n  sorry")
    file = tmp_path / "Both.lean"
    file.write_text(text)
    done = subprocess.run(["lean", f"+{TOOLCHAIN}", str(file)], capture_output=True, text=True, timeout=300, check=False)
    assert (done.returncode == 0) is same, done.stdout


# --------------------------------------------------------------- PutnamBench

PUTNAM_PLAIN = """import Mathlib

/-- A docstring. -/
theorem putnam_1962_a1 : 1 + 1 = 2 :=
sorry
"""

PUTNAM_SCAFFOLD = """import Mathlib

open MeasureTheory Set

noncomputable abbrev putnam_1962_a2_solution : Set (ℝ → ℝ) := sorry
-- {f | f = 0 ∨ f = 1}
/-- Find every real-valued function ... -/
theorem putnam_1962_a2
    (P : Prop) :
    P :=
  sorry
"""

PUTNAM_MULTILINE_DOC = """import Mathlib

/--
multi-line
docstring -/
theorem putnam_1988_b6 : True :=
sorry
"""


def test_a_line_that_starts_with_the_size_of_a_set_stays(tmp_path: Path) -> None:
    body = "import Mathlib\n\ndef size (p : ℕ) : ℕ :=\n  #{k ∈ Finset.Icc 1 p | k < 2}\n\n#eval size 3\n\ntheorem putnam_2025_b5 : size 0 = 0 := by\n  sorry\n"
    statement = im.parse_putnam_file(write_problem(tmp_path, "putnam_2025_b5.lean", body))["statement"]
    assert "#{k ∈ Finset.Icc 1 p | k < 2}" in statement and "#eval" not in statement


def test_parse_putnam_plain(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "putnam_1962_a1.lean", PUTNAM_PLAIN)
    p = im.parse_putnam_file(f)
    assert p["id"] == "putnam_1962_a1"
    assert p["difficulty"] == "putnam_1962"
    assert p["source"] == "putnambench"
    assert p["statement"] == "theorem prover_putnam_1962_a1 : 1 + 1 = 2 := by\n  sorry"
    assert "docstring" not in p["statement"]
    assert "import" not in p["statement"]


def test_parse_putnam_fills_in_the_official_answer(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "putnam_1962_a2.lean", PUTNAM_SCAFFOLD)
    p = im.parse_putnam_file(f)
    assert p["statement"].startswith("open MeasureTheory Set\n")
    assert "noncomputable abbrev putnam_1962_a2_solution : Set (ℝ → ℝ) := {f | f = 0 ∨ f = 1}\n" in p["statement"]
    assert p["statement"].count("sorry") == 1, "only the proof is open"
    path = tmp_path / "putnam.json"
    im._write(path, [{**p, "compiles": True}])
    assert [q.status for q in load_problems(path)] == ["active"]
    assert p["statement"].endswith("theorem prover_putnam_1962_a2\n    (P : Prop) :\n    P := by\n  sorry")


def test_parse_putnam_drops_multiline_docstring(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "putnam_1988_b6.lean", PUTNAM_MULTILINE_DOC)
    p = im.parse_putnam_file(f)
    assert "multi-line" not in p["statement"]
    assert p["statement"] == "theorem prover_putnam_1988_b6 : True := by\n  sorry"


def test_parse_putnam_rejects_bad_name(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "p.lean", "import Mathlib\n\ntheorem not_putnam : True := sorry\n")
    with pytest.raises(ValueError, match="unexpected theorem name"):
        im.parse_putnam_file(f)


def test_parse_putnam_rejects_two_theorems(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "p.lean", "theorem putnam_1962_a1 : True := sorry\ntheorem putnam_1962_a2 : True := sorry\n")
    with pytest.raises(ValueError, match="exactly one theorem"):
        im.parse_putnam_file(f)


def test_parse_putnam_rejects_decl_before_theorem(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "p.lean", "lemma hidden : True := by sorry\ntheorem putnam_1962_a1 : True := sorry\n")
    with pytest.raises(ValueError, match="unexpected declaration"):
        im.parse_putnam_file(f)


def test_import_putnam_collects_and_sorts(tmp_path: Path) -> None:
    write_problem(tmp_path, "lean4/src/putnam_1963_b1.lean", PUTNAM_PLAIN.replace("putnam_1962_a1", "putnam_1963_b1"))
    write_problem(tmp_path, "lean4/src/putnam_1962_a1.lean", PUTNAM_PLAIN)
    write_problem(tmp_path, "lean4/src/other.lean", "def x := 1\n")  # skipped
    problems = im.import_putnam(tmp_path)
    assert [p["id"] for p in problems] == ["putnam_1962_a1", "putnam_1963_b1"]
    assert problems[0]["difficulty"] == "putnam_1962"
    assert problems[1]["difficulty"] == "putnam_1963"


def test_import_putnam_limit_and_errors(tmp_path: Path) -> None:
    for name in ("putnam_1962_a1", "putnam_1962_a2", "putnam_1963_b1"):
        write_problem(tmp_path, f"lean4/src/{name}.lean", PUTNAM_PLAIN.replace("putnam_1962_a1", name))
    assert len(im.import_putnam(tmp_path, limit=2)) == 2
    with pytest.raises(FileNotFoundError, match="lean4/src"):
        im.import_putnam(tmp_path / "nope")
    empty = tmp_path / "empty"
    (empty / "lean4" / "src").mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match=r"no putnam_\*\.lean"):
        im.import_putnam(empty)


# ------------------------------------------------------------ FormalQualBench

FQ_SAMPLE = """import Mathlib
import Mathlib.Data.Nat.Prime.Basic

namespace TernaryGoldbachTheorem

/-- Helfgott's ternary Goldbach theorem. -/
theorem MainTheorem :
    ∀ n : ℕ,
      n % 2 = 1 →
        5 < n → ∃ p q r : ℕ, p.Prime ∧ q.Prime ∧ r.Prime ∧ n = p + q + r := by
  sorry

end TernaryGoldbachTheorem
"""

FQ_WITH_DEFS = """import Mathlib

namespace CollatzMapAlmostBoundedValues

/-- Collatz map. -/
def collatz (n : ℕ) : ℕ :=
  if Even n then n / 2 else 3 * n + 1

theorem MainTheorem :
    True := by
  sorry

end CollatzMapAlmostBoundedValues
"""


def test_parse_formalqual(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "TernaryGoldbachTheorem/Main.lean", FQ_SAMPLE)
    p = im.parse_formalqual_file(f)
    assert p["id"] == "formalqual_TernaryGoldbachTheorem"
    assert p["difficulty"] == "formalqual"
    assert p["source"] == "formalqualbench"
    assert p["source_name"] == "TernaryGoldbachTheorem"
    assert "import " not in p["statement"]
    assert p["statement"].startswith("namespace TernaryGoldbachTheorem\n")
    assert "theorem prover_MainTheorem :" in p["statement"]
    assert "theorem MainTheorem :" not in p["statement"]
    assert p["statement"].endswith(" := by\n  sorry")


def test_parse_formalqual_keeps_scaffolding_defs(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "CollatzMapAlmostBoundedValues/Main.lean", FQ_WITH_DEFS)
    p = im.parse_formalqual_file(f)
    assert "def collatz" in p["statement"]
    assert "namespace CollatzMapAlmostBoundedValues" in p["statement"]
    assert "end CollatzMapAlmostBoundedValues" not in p["statement"]
    # the theorem is the last declaration; only the final `:= by` gets the
    # canonical sorry appended by consumers splitting at the last `:= by`
    assert p["statement"].count("prover_MainTheorem") == 1


def test_parse_formalqual_rejects_missing_theorem(tmp_path: Path) -> None:
    f = write_problem(tmp_path, "X/Main.lean", "def x := 1\n")
    with pytest.raises(ValueError, match="exactly one MainTheorem"):
        im.parse_formalqual_file(f)


def test_import_formalqual_collects_and_sorts(tmp_path: Path) -> None:
    write_problem(tmp_path, "FormalQualBench/Zzz/Main.lean", FQ_SAMPLE.replace("TernaryGoldbachTheorem", "Zzz"))
    write_problem(tmp_path, "FormalQualBench/Aaa/Main.lean", FQ_SAMPLE.replace("TernaryGoldbachTheorem", "Aaa"))
    problems = im.import_formalqual(tmp_path)
    assert [p["id"] for p in problems] == ["formalqual_Aaa", "formalqual_Zzz"]


def test_import_formalqual_limit_and_errors(tmp_path: Path) -> None:
    for name in ("Aaa", "Bbb", "Ccc"):
        write_problem(tmp_path, f"FormalQualBench/{name}/Main.lean",
                      FQ_SAMPLE.replace("TernaryGoldbachTheorem", name))
    assert len(im.import_formalqual(tmp_path, limit=2)) == 2
    assert len(im.import_formalqual(tmp_path)) == 3
    with pytest.raises(FileNotFoundError, match="expected FormalQualBench directory"):
        im.import_formalqual(tmp_path / "nope")
    empty = tmp_path / "empty"
    (empty / "FormalQualBench").mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="no <Name>/Main.lean"):
        im.import_formalqual(empty)
