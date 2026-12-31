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


@pytest.fixture
def comparison(monkeypatch, tmp_path, scripted_report):
    """Exercise comparison and proposal code with scripted tactic and replay processes."""
    from agent import check, fill, leantool
    from agent.operations import digest

    source = tmp_path / "Target.lean"
    original = "import Shared\ntheorem t : True := by sorry\n"
    source.write_text(original)
    dependency = tmp_path / "Shared.lean"
    dependency.write_text("def n := 1\n")
    project = leantool.Project(tmp_path, {}, str(tmp_path / "lean"))
    monkeypatch.setattr(leantool, "open_project", lambda _: project)
    monkeypatch.setattr(leantool, "file_setup", lambda *_: {})
    state = SimpleNamespace(path=source, dependency=dependency, name="t", partial=False, replace=None, wrong_spec=False, times=None)
    start = original.index("sorry")

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        def gaps(self, *_):
            return [fill.Gap(0, start, start + 5, 2, True, state.name, ["⊢ True"], True)]

        def scan(self, *_args, **_options):
            if state.replace:
                copy = tmp_path / "copy"
                copy.write_bytes(state.replace.read_bytes())
                copy.replace(state.replace)
                state.replace = None
            group = _options.get("scripts", [(0, ["simp"])])[0][1]
            times = {t: 1 for t in group} if state.times is None else state.times
            return {"messages": [], "sorries": [{"start": start, "stop": start + 5, "decl": state.name,
                    "goals": ["⊢ True"], "times": times, "attempts": [{"ok": True, "tactic": group[-1]}]}]}

    def replay(_project, file, *_rest, **_options):
        audit = scripted_report(digest(file.read_text()), digest("wrong" if state.wrong_spec else original))
        audit.partial = state.partial
        return audit

    monkeypatch.setattr(fill, "Session", Session)
    monkeypatch.setattr(check, "compile_spec", lambda *_: SimpleNamespace(written=lambda: [1]))
    monkeypatch.setattr(check, "verify", replay)
    return state


@pytest.mark.parametrize("case", ("unbound", "partial", "wrong_spec"))
def test_only_matching_theorem_gaps_count(comparison, case):
    if case == "unbound":
        comparison.name = "other"
    else:
        setattr(comparison, case, True)
    result = search_eval.compare(comparison.path, 1, 1)
    for strategy in result["strategies"].values():
        assert strategy["closed"] == 1 and strategy["verified"] == 0
        assert strategy["completed_targets"] == []
    assert not search_eval.proposal(result, "guided", comparison.path)["ok"]


@pytest.mark.parametrize("item", ("path", "dependency"))
def test_search_discards_identical_replacements(comparison, item):
    comparison.replace = getattr(comparison, item)
    with pytest.raises(ValueError, match="changed during search"):
        search_eval.compare(comparison.path, 1, 1)


def test_timings_count_failed_attempts_before_a_winner(comparison):
    report = search_eval.compare(comparison.path, 3, 1)
    assert report["strategies"]["baseline"]["attempts_used"] == 3


@pytest.mark.parametrize("times", [{"ring": True}, {"ring": -1}, {"other": 0}, None, {}])
def test_inconsistent_search_timings_are_rejected(comparison, times):
    comparison.times = [] if times is None else times
    with pytest.raises(ValueError, match="timing"):
        search_eval.compare(comparison.path, 1, 1)


def test_proposal_requires_the_exact_base_and_replay(comparison):
    path = comparison.path
    report = search_eval.compare(path, 1, 1)
    assert report["strategies"]["guided"]["completed_targets"] == ["t"]
    assert search_eval.proposal(report, "guided", path)["ok"]
    replay, = report["replays"].values()
    previous = replay["source"]
    replay["source"] += "-- changed"
    assert not search_eval.proposal(report, "guided", path)["ok"]
    replay["source"] = previous
    path.write_text("-- edited")
    assert not search_eval.proposal(report, "guided", path)["ok"]
