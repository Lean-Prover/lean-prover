"""The search for a proof in small steps (`Goal.search` in agent/leantools/ProverTool.lean).

No Mathlib here: a small world that automation cannot look into, and lemmas that
say all there is to know about it.
"""

from __future__ import annotations

import subprocess

import pytest

from agent import fill, leantool
from agent.fill import Session, splice
from tests.lean_project import make_project, needs_lean

pytestmark = needs_lean

# A world is given, so nobody can look into what is good or joined there.
WORLD = """\
structure World where
  Good : Nat → Prop
  Road : Nat → Nat → Prop
  Joined : Nat → Nat → Prop
  next : Nat → Nat
  three : Good 3
  add {a b : Nat} : Good a → Good b → Good (a + b)
  mul {a : Nat} (b : Nat) : Good a → Good (b * a)
  next_eq (n : Nat) : next n = n + 3
  joined {a b : Nat} : Road a b → Joined a b
  trans {a b c : Nat} : Joined a b → Joined b c → Joined a c

namespace World
variable (w : World)

theorem good_three : w.Good 3 := w.three
theorem good_add {a b : Nat} (ha : w.Good a) (hb : w.Good b) : w.Good (a + b) := w.add ha hb
theorem good_mul {a : Nat} (b : Nat) (ha : w.Good a) : w.Good (b * a) := w.mul b ha
theorem next_add (n : Nat) : w.next n = n + 3 := w.next_eq n
theorem road_joined {a b : Nat} (r : w.Road a b) : w.Joined a b := w.joined r
theorem joined_trans {a b c : Nat} (h : w.Joined a b) (h' : w.Joined b c) : w.Joined a c := w.trans h h'
theorem same {a : Nat} (h : w.Good a) : w.Good a := h

end World
"""
LEMMAS = [f"World.{name}" for name in ("good_add", "good_mul", "good_three", "next_add", "joined_trans", "road_joined")]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    root = make_project(tmp_path_factory.mktemp("search") / "demo")
    yield leantool.open_project(root / "X.lean")
    leantool.close_helpers()


def search(project, statement: str, lemmas: list[str] = LEMMAS, seconds: int = 20, before: str = WORLD) -> tuple[dict, str]:
    """What the search answers, and the file with the proof it found."""
    text = f"{before}\n{statement} := by\n  sorry\n"
    with project.workdir() as workdir:
        session = Session(project, dict(leantool.PLAIN_SETUP), workdir, "x")
        answer = session.scan(text, premises=[[0, lemmas]], search=seconds)
        (gap,), (attempt,) = answer["sorries"], answer["sorries"][0]["attempts"]
        if attempt["ok"]:
            # What it found has to work in the file as well.
            text = splice(text, [(gap["start"], gap["stop"], attempt["tactic"].replace("\n", "\n  "))])
            assert [m for m in session.scan(text)["messages"] if m["severity"] == "error"] == []
        return attempt, text


@pytest.mark.parametrize("statement, uses", [
    # several lemmas at once
    ("theorem t (w : World) (n a : Nat) (h : w.Good a) : w.Good (n * a + (3 + a))", ["add", "mul"]),
    # induction, and each part of the goal by itself, with a bullet for each
    ("theorem t (f : Nat → Nat) (h : ∀ x, f (x + 1) = f x) (n : Nat) : f n = f 0 ∧ f 0 = f n", ["induction n with", "· "]),
    # a rewrite, and then a lemma
    ("theorem t (w : World) (a : Nat) (h : w.Good a) : w.Good (w.next a)", ["next_", "add"]),
    # something in between that the goal does not mention
    ("theorem t (w : World) (a b c : Nat) (h : w.Road a b) (h' : w.Road b c) : w.Joined a c", ["trans", "joined"]),
    # assumptions that are part of the goal
    ("theorem t (w : World) (a b c : Nat) (r : w.Road a b) : (w.Road b c → w.Joined a c) ∧ (w.Good c → w.Good (c + 3))", ["trans", "add"]),
    # hypotheses that have to be taken apart first
    ("theorem t (w : World) (p : Nat → Prop) (h : ∃ a, w.Good a ∧ ∀ b, w.Good b → p (b + a)) : ∃ c, p (3 + c)", ["obtain ⟨"]),
])
def test_a_proof_in_several_steps(world, statement, uses) -> None:
    attempt, _ = search(world, statement)
    assert attempt["ok"], attempt["error"]
    assert all(word in attempt["tactic"] for word in uses), attempt["tactic"]


def test_a_lemma_is_told_what_its_conclusion_leaves_open(world) -> None:
    # What `t` says does not show which map it is about.
    attempt, _ = search(world, """\
structure Way (α β : Type) where
  go : α → β
class Small (α : Type) : Prop where
  small : ∃ n : Nat, ∀ f : α → Nat, ∃ x, f x < n
def Way.Full {α β : Type} (f : Way α β) : Prop := ∀ y, ∃ x, f.go x = y
axiom small_of_full {α β : Type} (f : Way α β) (full : f.Full) [Small α] : Small β

theorem t {α β : Type} [Small α] (way : Way α β) (h : ∀ y, ∃ x, way.go x = y) : Small β""", ["small_of_full"], before="")
    assert attempt["ok"] and "small_of_full (f := way)" in attempt["tactic"], attempt


def test_a_name_means_the_same_lemma_inside_a_namespace(world) -> None:
    # Within `World`, `same` is `World.same`; the lemma that is given is the other one.
    attempt, _ = search(world, """\
axiom same (w : World) {a : Nat} (h : w.Good a) : w.Good (a + 1)

namespace World
theorem t (w : World) (a : Nat) (h : w.Good a) : w.Good (a + 1)""", ["same"])
    assert attempt["ok"] and "_root_.same" in attempt["tactic"], attempt


def test_nothing_is_found_for_what_does_not_follow(world) -> None:
    attempt, _ = search(world, "theorem t (w : World) (a b : Nat) (h : w.Good a) : w.Good (a + b)", seconds=3)
    assert not attempt["ok"] and attempt["error"].startswith("nothing after ")


# Nothing but the first proof tells how the second one goes: there are no lemmas, and
# nothing else says that `pick_left` is worth unfolding.
FAMILY = """\
structure Side where
  left : Nat → Nat
  right : Nat → Nat
  left_two (n : Nat) : 5 < n → left n = left 2
  right_two (n : Nat) : 5 < n → right n = right 2

theorem left_same (s : Side) (m : Nat) (big : 7 < m) : s.left m = s.left (m + 1) := by
  have far : 5 < m := by omega
  rw [s.left_two m far, s.left_two (m + 1) (by omega)]
"""


def test_a_proof_above_is_used_again_with_other_names(world) -> None:
    attempt, _ = search(world, "theorem right_same (t : Side) (k : Nat) (h : 7 < k) : t.right k = t.right (k + 1)", [], before=FAMILY)
    assert attempt["ok"], attempt["error"]
    assert "t.right_two" in attempt["tactic"] and "left" not in attempt["tactic"], attempt["tactic"]


def test_what_does_not_fit_in_a_proof_above_is_left_open(world) -> None:
    # The lemma for `right` wants something else than what is given here.
    attempt, _ = search(world, """\
theorem right_big (s : Tool) (n : Nat) (h : s.Even n) : s.Big (s.right n)""", [], before="""\
structure Tool where
  left : Nat → Nat
  right : Nat → Nat
  Big : Nat → Prop
  Odd : Nat → Prop
  Even : Nat → Prop
  Late : Nat → Prop
  left_big {n : Nat} : Odd n → Big (left n)
  right_big {n : Nat} : Late n → Big (right n)
  late {n : Nat} : Even n → Late (n + 0)

theorem left_big (s : Tool) (n : Nat) (h : s.Odd n) : s.Big (s.left n) := by
  exact s.left_big h
""")
    assert attempt["ok"] and "s.right_big ?_" in attempt["tactic"], attempt


def test_a_single_step_from_a_proof_above_is_used_again(world) -> None:
    # The proof as a whole does not fit here: only its last step does.
    attempt, _ = search(world, """\
theorem other (t : Side) (k : Nat) (P : Nat → Prop) (h : 5 < k) (p : P (t.right 2)) : P (t.right k) ∧ True""", [], before=FAMILY + """
theorem right_when (s : Side) (Q : Nat → Prop) (n : Nat) (big : 5 < n) (q : Q (s.right 2)) : Q (s.right n) := by
  have unused := q
  rw [s.right_two n big]
  exact q
""")
    assert attempt["ok"] and "right_two" in attempt["tactic"], attempt


def test_the_proof_of_a_similar_theorem_in_another_file_is_used_again(world) -> None:
    # `Space.far_two` is just `far_two` there, and `Tools.enough` just `enough`.
    (world.root / "Demo" / "Sides.lean").write_text("""\
structure Space where
  left : Nat → Nat
  right : Nat → Nat
  left_two (n : Nat) : 5 < n → left n = left 2
  right_two (n : Nat) : 5 < n → right n = right 2

namespace Tools
theorem enough {m : Nat} (big : 7 < m) : 5 < m := by omega
end Tools

open Tools
namespace Space

theorem left_same (s : Space) (m : Nat) (big : 7 < m) : s.left m = s.left (m + 1) := by
  have far : 5 < m := enough big
  rw [left_two s m far, left_two s (m + 1) (by omega)]

end Space
""")
    subprocess.run(["lake", "build", "Demo.Sides"], cwd=world.root, check=True, capture_output=True, timeout=300)
    path = world.root / "Other.lean"
    path.write_text("import Demo.Sides\n\ntheorem right_same (t : Space) (k : Nat) (h : 7 < k) : t.right k = t.right (k + 1) := by\n  sorry\n")
    gap, = fill.fill_file(path).gaps
    assert gap.status == "filled", gap
    assert "Space.right_two t k" in gap.solution and "Tools.enough h" in gap.solution, gap.solution
