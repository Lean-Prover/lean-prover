"""A model's correct proof must reach Lean exactly as it was laid out.

Lean is indentation-sensitive: which `have`, bullet or `case` a tactic belongs
to is decided by its column. Flattening a reply turns correct proofs into
failures the model cannot explain, so these tests pin the layout.
"""

from __future__ import annotations

import pytest

from agent import llm, loop

NESTED = """\
  have h : a = b := by
    rw [hab]
  constructor
  · exact h
  · have h2 : b = a := by
      exact h.symm
    exact h2"""


@pytest.mark.parametrize("fence", ["lean", "lean4", "Lean", "Lean4", "lean title=x", ""])
def test_every_lean_fence_is_recognised(fence: str) -> None:
    reply = f"Here is the proof.\n\n```{fence}\n{NESTED}\n```\nDone."
    assert loop._extract_body(reply) == NESTED


def test_nested_blocks_keep_their_columns() -> None:
    dedented = "\n".join(ln[2:] for ln in NESTED.splitlines())
    deeper = "\n".join("      " + ln for ln in NESTED.splitlines())
    for block in (NESTED, dedented, deeper):
        assert loop._extract_body(f"```lean\n{block}\n```") == NESTED


def test_labelled_block_wins_over_an_earlier_unlabelled_one() -> None:
    reply = "The goal is\n```\n⊢ 1 = 1\n```\nso\n```lean\n  rfl\n```"
    assert loop._extract_body(reply) == "  rfl"
    # Other languages are never mistaken for the proof.
    assert loop._extract_body("```python\nprint(1)\n```\n```lean\n  rfl\n```") == "  rfl"


def test_reasoning_drafts_are_ignored() -> None:
    draft = "<think>try\n```lean\n  simp\n```\nno</think>\n```lean\n  omega\n```"
    assert loop._extract_body(draft) == "  omega"
    # Some chat templates only emit the closing tag.
    assert loop._extract_body(draft.removeprefix("<think>")) == "  omega"


def test_unclosed_block_runs_to_the_end() -> None:
    assert loop._extract_body("```lean\n  intro h\n  exact h") == "  intro h\n  exact h"


def test_trailing_fence_is_not_an_opening_one() -> None:
    # plan.py passes chunks that begin inside a block and end with its fence.
    chunk = "theorem a : True := by\n  sorry\n```\nThat is all."
    assert llm.extract_lean_code(chunk) == chunk


@pytest.mark.parametrize("restated", [
    "theorem prover_x (a b : ℕ)\n    (h : a = b) :\n    b = a := by\n  exact h.symm",
    "import Mathlib\nopen Nat\n\nlemma prover_x (h : a = b) : b = a := by\n  exact h.symm",
    "@[simp] theorem prover_x (h : a = b) : b = a := by exact h.symm",
    "by\n  exact h.symm",
    "by exact h.symm",
])
def test_restated_theorem_never_leaks_into_the_body(restated: str) -> None:
    assert loop._extract_body(f"```lean\n{restated}\n```") == "  exact h.symm"


def test_tactics_starting_with_by_are_kept() -> None:
    body = "  by_contra h\n  exact h rfl"
    assert loop._extract_body(f"```lean\n{body}\n```") == body


def test_corpus_examples_keep_their_layout() -> None:
    assert loop._proof_body("theorem t : P := by\n" + NESTED) == NESTED
    assert loop._proof_body("by\n" + NESTED) == NESTED
