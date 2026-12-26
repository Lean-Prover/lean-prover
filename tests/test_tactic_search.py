from types import SimpleNamespace

import pytest

from agent import mcp, sdk, tactic_search
from tests.lean_project import make_project, needs_lean

GAP = SimpleNamespace(index=0, start=10, goals=["h : P\n⊢ Q ∧ P"], line=2, provable=True)


class Session:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def scan(self, text, *, tries, seconds):
        index, [proof] = tries[0]
        assert index == 0 and seconds == 5
        self.calls.append(proof)
        goals = self.answers[proof]
        attempt = {"tactic": proof, "goals": goals, "ok": not goals, "error": "", "sketch": False}
        return {"sorries": [{"start": 10, "goals": GAP.goals, "attempts": [attempt]}]}


def run(session, seeds, mode="beam", limit=4, **kwargs):
    return tactic_search.explore(session, "", GAP, seeds, mode, limit, 5, **kwargs)


def test_branch_trace_and_early_stop():
    session = Session({"skip": GAP.goals, "left": ["⊢ Q"], "right": ["h : P\n⊢ P"],
                       "left\nassumption": ["⊢ Q"], "right\nassumption": []})
    result = run(session, ["skip", "left", "right", "right"], limit=8)
    assert result["termination"] == "closed" and result["solution"] == "right\nassumption"
    assert [row["parent"] for row in result["results"]] == [None, None, None, 2, 3]
    assert len(session.calls) == result["attempts_used"] == 5


def test_sketch_and_limits():
    outline = "refine ⟨?_, ?_⟩"
    session = Session({outline: ["⊢ Q", "⊢ P"], outline + "\nall_goals assumption": []})
    assert run(session, [outline], "sketch", 1)["termination"] == "attempt_limit"
    assert run(session, [outline], "best_of_n")["termination"] == "exhausted"
    assert run(session, [outline], "sketch")["solution"] == outline + "\nall_goals assumption"
    assert run(session, [outline], stop=lambda: True)["attempts_used"] == 0
    assert len(session.calls) == 4


def test_verify_goal_identity_and_validate_all_seeds():
    session = Session({"simp": []})
    for invalid in ("sorry", "exact?", "run_tac foo", "admit", "native_decide", " ", "x" * 2501):
        with pytest.raises(ValueError):
            run(session, ["simp", invalid])
    assert not session.calls
    with pytest.raises(ValueError, match="goal changed"):
        run(SimpleNamespace(scan=lambda *a, **kw: {"sorries": []}), ["simp"])


def test_search_contract():
    def error(**args):
        return mcp._validate_args("try_proofs", {"path": "X.lean", "line": 1, **args})

    assert error() and error(proofs=["simp"], attempts=2)
    assert error(search="unknown") and error(search="sketch", beam_width=1)
    assert error(search="beam", attempts=25) and error(search="beam", proofs=[])
    assert error(search="beam") is None and error(proofs=["simp"]) is None


@needs_lean
def test_real_search_to_review(tmp_path):
    root = make_project(tmp_path / "demo")
    path = root / "Demo" / "Gap.lean"
    original = "theorem chain (P Q R : Prop) (f : P → Q) (g : Q → R) (h : P) : R := by\n  sorry\n"
    path.write_text(original)
    args = {"path": "Demo/Gap.lean", "line": 2, "search": "beam", "proofs": ["apply g"], "attempts": 6}
    reply = sdk.call("try_proofs", args, workspace=root)
    assert reply["ok"], reply
    result = reply["result"]
    assert result["solution"] == "apply g\napply f\nassumption"
    assert not result["written"] and not result["verified"] and not result["model_calls"]
    review = sdk.call("review_patch", {"path": args["path"], "base_sha256": result["base_sha256"],
                                          "source": result["source"]}, workspace=root)
    assert review["ok"] and review["result"]["ok"] and review["result"]["check"]["replayed"], review
    assert not review["result"]["written"] and path.read_text() == original
    stale = sdk.call("try_proofs", dict(args, base_sha256="0" * 64), workspace=root)
    assert not stale["ok"] and "changed" in stale["error"]
