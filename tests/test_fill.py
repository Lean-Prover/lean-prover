"""`prover fill`: where a proof goes in the text, and the whole command on real Lean."""

from __future__ import annotations

import subprocess

import pytest

from agent import fill
from tests.lean_project import make_project, needs_lean


def _gap(text: str, tactic: bool = True) -> fill.Gap:
    at = len(text[:text.index("sorry")].encode())
    return fill.Gap(0, at, at + 5, 1, tactic, "t", ["⊢ p"], True)


def _put(text: str, proof: str, tactic: bool = True) -> str:
    gap = _gap(text, tactic)
    return fill.splice(text, [fill.replacement(text, gap, proof)])


TWO = "have h := x\nexact h"


@pytest.mark.parametrize("text, proof, tactic, expected", [
    ("theorem t : p := by sorry", "omega", True, "theorem t : p := by omega"),
    ("theorem t : p := by sorry", TWO, True, "theorem t : p := by\n  have h := x\n  exact h"),
    ("theorem t : p := by\n  sorry\n", TWO, True, "theorem t : p := by\n  have h := x\n  exact h\n"),
    ("  · sorry -- why", TWO, True, "  · have h := x\n    exact h -- why"),
    # inside a bullet the block has to start right of the enclosing tactics
    ("  · have q : r := by sorry\n    simp", TWO, True, "  · have q : r := by\n      have h := x\n      exact h\n    simp"),
    ("  | zero => sorry", TWO, True, "  | zero =>\n    have h := x\n    exact h"),
    ("  constructor <;> sorry", "omega", True, "  constructor <;> omega"),
    ("  constructor <;> sorry", "a; b", True, "  constructor <;> (a; b)"),
    ("  constructor <;> sorry", TWO, True, "  constructor <;> (have h := x\n                   exact h)"),
    ("theorem t : p := sorry", "omega", False, "theorem t : p := by omega"),
    ("theorem t : p := sorry", TWO, False, "theorem t : p := by\n  have h := x\n  exact h"),
    ("  exact sorry", TWO, False, "  have h := x\n  exact h"),
    ("  exact foo sorry x", "omega", False, "  exact foo (by omega) x"),
    ("  exact ⟨sorry, y⟩", "omega", False, "  exact ⟨by omega, y⟩"),
    ("theorem α : p := by sorry", "omega", True, "theorem α : p := by omega"),
])
def test_replacement_fits_its_place(text, proof, tactic, expected):
    assert _put(text, proof, tactic) == expected


def test_steps_of_a_sketch_are_found_in_order():
    sketch = "have α : p := by sorry -- not this sorry\n/- nor sorry -/\nexact foo sorry sorry' x.sorry"
    data = sketch.encode()
    assert [data[a:b] for a, b in fill._sorries(sketch)] == [b"sorry", b"sorry"]


@pytest.mark.parametrize("reply, expected", [
    ("Sure:\n```lean\n  have h := x\n  exact h\n```", TWO),
    ("```lean\nby\n  have h := x\n  exact h\n```", TWO),
    ("```lean4\ntheorem t : p := by\n    have h := x\n    exact h\n```", TWO),
    ("```lean\nomega\n```", "omega"),
])
def test_tactics_from_a_reply(reply, expected):
    assert fill._tactics(reply) == expected


@pytest.mark.parametrize("target, expected", [
    ("A.lean", (None, None)), ("A.lean:foo.bar", (None, "foo.bar")), ("A.lean:12", (12, None)),
    ("A.lean:12:5", (12, None)), ("A.lean#L7", (7, None)),
])
def test_targets(tmp_path, monkeypatch, target, expected):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "A.lean").write_text("")
    _, line, name = fill.parse_target(target)
    assert (line, name) == expected


def test_bad_targets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for bad in ("missing.lean", "A.txt", ""):
        with pytest.raises(ValueError):
            fill.parse_target(bad)


@pytest.mark.parametrize("suggestion, found", [
    ("Try this: exact Nat.le_add_right a b", "exact Nat.le_add_right a b"),
    ("Try this:\n  [apply] exact Nat.le_add_right a b", "exact Nat.le_add_right a b"),
])
def test_search_results_replace_the_search(suggestion, found):
    assert fill.winner([{"ok": False, "tactic": "simp", "suggestions": []},
                        {"ok": True, "tactic": "exact?", "suggestions": [suggestion]}]) == found


def test_write_keeps_permissions(tmp_path):
    path = tmp_path / "a.lean"
    path.write_text("old")
    path.chmod(0o640)
    link = tmp_path / "link.lean"
    link.symlink_to(path)
    fill.write_file(link, "nëw")
    assert path.read_text() == "nëw"
    assert path.stat().st_mode & 0o777 == 0o640
    assert link.is_symlink()


FILE = """import Demo.Basic
/-- keep me -/
def answer : Nat := sorry

theorem easy (a b : Nat) (h : a ≤ b) : a < b + 1 := by sorry

theorem nested (p q r : Prop) (hp : p) (h : p → q) (g : q → r) : q ∧ r := by
  have hq : q := by
    sorry
  constructor
  · exact hq
  · sorry -- why

theorem wrong (a b : Nat) (h : a ≤ b) : a < b := by sorry

namespace Space
def go : Nat → Nat → Nat
  | 0, sum => sum
  | n + 1, sum => go n (sum + 2)
theorem hard (n : Nat) : go n 0 = 2 * n := by sorry
end Space
theorem uses : Demo.twice 2 = 4 := sorry
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    return make_project(tmp_path_factory.mktemp("fill"))


class Model:
    """Plays back replies and records what it was asked."""

    def __init__(self, *replies: str):
        self.replies, self.seen = list(replies), []

    def __call__(self, system: str, messages: list[dict]) -> str:
        self.seen.append(messages[-1]["content"])
        return self.replies.pop(0) if self.replies else "[LLM error: no more replies]"


@needs_lean
def test_automation_fills_what_it_can(project):
    path = project / "Work.lean"
    path.write_text(FILE)
    outcome = fill.fill_file(path)
    status = {(g.decl, g.line): g.status for g in outcome.gaps}
    assert status == {("answer", 3): "data", ("easy", 5): "filled", ("nested", 9): "filled", ("nested", 12): "filled",
                      ("wrong", 14): "counterexample", ("Space.hard", 20): "open", ("uses", 22): "filled"}
    assert outcome.report is not None and outcome.report.ok
    assert outcome.report.file == str(path)   # not a copy in a temporary folder
    assert outcome.text.count("sorry") == 3
    assert "-- why" in outcome.text and "/-- keep me -/" in outcome.text
    wrong = next(g for g in outcome.gaps if g.decl == "wrong")
    assert wrong.refutation["values"] == [["a", "0"], ["b", "0"]]
    assert path.read_text() == FILE           # writing is a separate step


@needs_lean
def test_model_works_in_small_steps(project):
    path = project / "Steps.lean"
    path.write_text(FILE)
    model = Model(
        "```lean\nsimp [go]\n```",                                             # fails
        "```lean\nhave bad : go n 0 = n := by sorry\nexact absurd bad sorry\n```",   # one false step
        # Automation finishes this one. It takes a claim about every sum, not only about 0.
        "```lean\nhave key : ∀ m sum, go m sum = sum + 2 * m := by\n  intro m\n  induction m with\n"
        "  | zero => sorry\n  | succ m ih => sorry\nsorry\n```",
    )
    outcome = fill.fill_file(path, name="hard", ask=model, rounds=5, notes="use induction")
    gap, = outcome.gaps
    assert gap.status == "filled", gap
    assert "use induction" in model.seen[0] and "THE GAP" in model.seen[0]
    assert "Possible counterexample to this goal" in model.seen[2]
    assert outcome.report is not None and outcome.report.ok
    assert "induction m with" in outcome.text
    # the other gaps were not asked for
    assert outcome.text.count("sorry") == FILE.count("sorry") - 1


@needs_lean
def test_a_goal_is_taken_apart_when_its_parts_need_different_proofs(project, monkeypatch):
    monkeypatch.setattr(fill, "LONGEST", 1)       # one way to take it apart is enough
    path = project / "Parts.lean"
    path.write_text("theorem both (n : Nat) : n ^ 2 % 4 ≤ 1 ∧ n < 2 ^ n := by\n  sorry\n\n"
                    "theorem half (f : Nat → Nat) (h : ∀ x, f (f x) = x) (n : Nat) : n ^ 2 % 4 ≤ 1 ∧ f n ≤ n + f 0 := by sorry\n")
    outcome = fill.fill_file(path)
    both, half = outcome.gaps
    assert both.status == "filled" and both.solution.startswith("refine ⟨?_, ?_⟩\n· "), both
    assert outcome.report is not None and outcome.report.ok
    # What is done is kept, and only the rest is left for a model.
    assert half.status == "open" and half.sketch.startswith("refine ⟨?_, ?_⟩\n· ") and half.sketch.count("sorry") == 1
    # A model starts from there.
    model = Model("```lean\nomega\n```")
    fill.fill_file(path, name="half", ask=model, rounds=1)
    assert "Automation took the goal apart" in model.seen[0] and "refine ⟨?_, ?_⟩" in model.seen[0]


def test_one_limit_for_a_goal_and_all_its_parts(monkeypatch):
    clock, tried = [0.0], []

    def slow(session, text, gap, sketch, split):
        tried.append(sketch)
        clock[0] += 100
        if split:
            session._take_apart(text, gap, split - 1)
        return None, "", None

    monkeypatch.setattr(fill.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(fill.leantool, "busy", lambda: 1.0)
    monkeypatch.setattr(fill, "outlines", lambda goal: ["a", "b", "c"])
    monkeypatch.setattr(fill, "_solve_steps", slow)
    session = object.__new__(fill.Session)
    session.until = None
    session._take_apart("sorry", _gap("sorry"), 1)
    assert tried == ["a", "a"]            # 200 s: nothing new is started
    session._take_apart("sorry", _gap("sorry"), 0)
    assert tried[2:] == ["a", "b"]        # the next gap has its own time


@needs_lean
def test_automation_unfolds_the_definitions_of_a_project(project):
    path = project / "Unfold.lean"
    path.write_text("import Demo.Basic\n\nprivate def thrice (n : Nat) : Nat := Demo.twice n + n\n\n"
                    "theorem t (n : Nat) (h : 1 < thrice n) : Demo.twice n = 2 * n ∧ 0 < n := by\n  sorry\n")
    outcome = fill.fill_file(path)
    (gap,) = outcome.gaps
    assert gap.formulas == ["Demo.twice", "thrice"]
    assert gap.unfolded.splitlines() == ["n : Nat", "h : 1 < n + n + n", "⊢ n + n = 2 * n ∧ 0 < n"]
    assert gap.solution == "simp only [Demo.twice, thrice] at *\nomega"
    assert outcome.report is not None and outcome.report.ok


@needs_lean
def test_the_model_sees_definitions_from_other_files(project):
    (project / "Demo" / "Shapes.lean").write_text(
        "import Demo.Basic\n\n/-- Twice is not enough. -/\ndef Demo.four (n : Nat) : Nat :=\n  Demo.twice (Demo.twice n)\n\n"
        "structure Demo.Box where\n  width : Nat\n  wide : 0 < width\n\ndef Demo.unused : Nat := 3\n")
    subprocess.run(["lake", "build", "Demo.Shapes"], cwd=project, check=True, capture_output=True, timeout=300)
    path = project / "Uses.lean"
    path.write_text("import Demo.Shapes\n\ntheorem t (b : Demo.Box) (f : Nat → Nat) : f (Demo.four b.width) = f 1 := by\n  sorry\n")
    model = Model("```lean\nomega\n```")
    fill.fill_file(path, ask=model, rounds=1)
    asked = model.seen[0]
    # The text as written, in an order in which it can be read, and nothing that is not needed.
    twice, four, box = (asked.index(x) for x in ("def Demo.twice (n : Nat)", "/-- Twice is not enough. -/\ndef Demo.four", "structure Demo.Box where\n  width"))
    assert twice < four and box and "Demo.unused" not in asked
