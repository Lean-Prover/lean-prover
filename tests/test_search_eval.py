from types import SimpleNamespace

import pytest

from agent import search_eval


def gap(goal):
    return SimpleNamespace(goals=[goal], provable=True, line=2)


def test_candidate_caps_and_geometry():
    plans = search_eval._plans([gap("x y : E\n⊢ ‖x + y‖ ^ 2 = ‖x‖ ^ 2")], 3, {"mine": {"2": ["simp", "rfl", "ring"]}})
    assert all(len(plan[0]) == 3 for plan in plans.values())
    assert "real_inner_self_eq_norm_sq" in plans["guided"][0][0]


def test_incomplete_or_unsafe_submissions_are_rejected_before_search():
    for group in ([], ["simp"], ["simp", "simp"], ["exact?", "rfl"], ['#eval IO.println "no"', "rfl"]):
        with pytest.raises(ValueError):
            search_eval._plans([gap("⊢ True")], 2, {"my-agent": {"2": group}})


def test_guided_inequality_uses_new_certificate():
    plans = search_eval._plans([gap("x y : ℝ\n⊢ 0 ≤ x ^ 4 + 4 * x ^ 3 * y + 6 * x ^ 2 * y ^ 2 + 4 * x * y ^ 3 + y ^ 4")],
                               2, None)
    assert "sq_nonneg (x ^ 2 + 2 * x * y + y ^ 2)" in plans["guided"][0][0]


def test_explore_overrides_only_requested_seeds():
    gaps = [gap("h : P\n⊢ P ∧ P")]
    plans = search_eval._plans(gaps, 2, {"beam": {"2": ["constructor"]}}, explore=True)
    assert plans["beam"] == [["constructor"]] and plans["sketch"] == [["refine ⟨?_, ?_⟩"]]
    assert set(plans) == {"beam", "sketch", "baseline", "guided", "best_of_n"}
    for label, seeds in [("beam", ["simp", "rfl", "ring"]), ("best_of_n", ["simp"]), ("sketch", ["sorry"])]:
        with pytest.raises(ValueError):
            search_eval._plans(gaps, 2, {label: {"2": seeds}}, explore=True)


def test_cannot_export_partial_strategy_with_shared_replay(tmp_path):
    report = {"gaps": 2, "strategies": {"beam": {"verified": 1, "replay_sha256": "shared",
                                                 "gaps": [{"solution": "simp"}, {"solution": None}]}}}
    assert not search_eval.proposal(report, "beam", tmp_path / "X.lean")["ok"]
