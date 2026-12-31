"""What automation says about a file, and how `prove` weighs it (agent/automation.py)."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent import automation, leantool, race
from agent.automation import Automation, Look
from agent.fill import Gap
from agent.prover_loop import WORST, Result, _distance

TEXT = "theorem t (n : Nat) : n < 5 := by\n  sorry\n"
FALSE = {"values": [["n", "5"]], "proof": "fun h => absurd (h 5) (by decide)"}


def gap(**fields) -> Gap:
    start = TEXT.index("sorry")
    return Gap(**{"index": 0, "start": start, "stop": start + 5, "line": 2, "tactic": True, "decl": "t",
                  "goals": ["⊢ a"], "provable": True, **fields})


def error(text: str, line: int = 1) -> dict:
    return {"severity": "error", "line": line, "col": 4, "text": text}


def test_what_a_look_says() -> None:
    solved, two_goals = gap(solution="omega"), gap(goals=["⊢ a", "n : Nat\n⊢ b"])
    assert Look("", gaps=[solved]).done
    assert not any(look.done for look in (Look(""), Look("", gaps=[solved, two_goals]), Look("", [error("no")], [solved])))
    assert Look("", gaps=[solved, two_goals]).goals == "⊢ a\n\nn : Nat\n⊢ b"           # only what is left
    broken = Look("", [error("unsolved goals\nn : Nat\n⊢ c"), error("Unknown identifier `x`", 3)])
    assert broken.goals == "n : Nat\n⊢ c"
    assert broken.report("A.lean") == ("A.lean:1:4: error: unsolved goals\nn : Nat\n⊢ c\n"
                                       "A.lean:3:4: error: Unknown identifier `x`\n")


def test_doubts_about_a_statement() -> None:
    assert Look("", gaps=[gap()]).doubt == "" and Look("", gaps=[gap()]).refuted is None
    false = Look("", gaps=[gap(), gap(refutation=FALSE)])
    assert false.refuted is false.gaps[1] and false.doubt.startswith("possible counterexample to this goal: ") and "n = 5" in false.doubt
    empty = Look("", gaps=[gap(solution="omega", contradiction="omega")]).doubt
    assert "contradict each other (`omega` shows it)" in empty and "says nothing" in empty


@pytest.fixture
def session(monkeypatch):
    """Automation on a project that does not exist: `outcome` is what Lean answers or raises."""
    given = SimpleNamespace(outcome=None, asked={})

    class FakeSession:
        def __init__(self, *_args, **_options) -> None: ...

        def automate(self, text, **options):
            given.asked = options
            if isinstance(given.outcome, Exception):
                raise given.outcome
            return given.outcome

        def corrections(self, _text, errors):
            return "`foo` does not exist." if "foo" in errors else ""

    monkeypatch.setattr(automation, "Session", FakeSession)
    monkeypatch.setattr(leantool, "open_project", lambda _path: SimpleNamespace(workdir=lambda: nullcontext("work")))
    return given


def test_what_automation_found_is_written_into_the_file(session, tmp_path) -> None:
    session.outcome = {"messages": [{**error("declaration uses `sorry`"), "severity": "warning"}]}, [gap(solution="omega")]
    look = Automation(tmp_path).look(TEXT, vacuous=True)
    assert look.done and not look.stopped and look.text == TEXT.replace("sorry", "omega")
    assert session.asked["vacuous"] is True
    session.outcome = {"messages": [error("Unknown identifier `foo`")]}, []
    look = Automation(tmp_path).look(TEXT)
    assert not look.done and look.corrections == "`foo` does not exist." and look.text == TEXT


@pytest.mark.parametrize("exc", [leantool.LeanTimeout("Lean did not answer within 600 s"), leantool.LeanCrash("Lean stopped")])
def test_lean_that_does_not_finish_is_no_reason_to_give_up(session, tmp_path, exc) -> None:
    session.outcome = exc
    lean = Automation(tmp_path)
    look = lean.look(TEXT)
    assert look.stopped and not look.done and str(exc) in look.report("A.lean") and "split the step" in look.report("A.lean")
    assert lean.available                                       # the next reply may be fine


def test_without_a_project_there_is_no_automation(session, tmp_path, monkeypatch) -> None:
    session.outcome = leantool.LeanToolError("no Lake project here")
    lean = Automation(tmp_path)
    assert lean.look(TEXT) is None and not lean.available and lean.problem == "no Lake project here"
    assert not lean.ready()
    monkeypatch.setenv("PROVER_AUTOMATION", "0")
    assert Automation(tmp_path).look(TEXT) is None


def test_how_far_an_attempt_is_from_a_proof() -> None:
    def diags(*texts: str) -> list:
        return [SimpleNamespace(message=t, severity="error") for t in texts]

    sketch = Look("", gaps=[gap(solution="omega"), gap()])
    ranked = [
        _distance([], "⊢ a", sketch),                                             # one step of a sketch is open
        _distance(diags("unsolved goals\n⊢ a\n⊢ b"), "⊢ a\n\n⊢ b", None),         # two goals are
        _distance(diags("Unknown identifier `x`"), "", None),                     # a lemma nobody has
        _distance(diags("Unknown identifier `x`", "unsolved goals\n⊢ a"), "⊢ a", None),
        _distance(diags("a", "b"), "", None),
        WORST,
    ]
    assert ranked == sorted(ranked) and len(set(ranked)) == len(ranked)
    assert _distance([], "", None) == WORST                                       # refused, or never finished


def test_a_race_nobody_wins_returns_the_closest_attempt() -> None:
    came = {"none": {}, "far": {"best_attempt": "x", "open_goals": "⊢ a\n\n⊢ b"},
            "near": {"best_attempt": "y", "open_goals": "⊢ a"}}

    def prove(statement, *, model_name=None, **_):
        return Result(statement=statement, proved=False, steps=3, seconds=0.1, model=model_name or "",
                      **came.get(model_name, {}))

    r = race.race(prove, "theorem t : a := by", list(came), verbose=False)
    assert r.model == "near" and len(r.attempts) == 3
    assert min(r.attempts, key=race._distance) is not next(a for a in r.attempts if a.model == "none")
