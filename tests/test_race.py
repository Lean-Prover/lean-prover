"""Several models on one theorem (agent/race.py), and what `prove` prints."""

from __future__ import annotations

import json
import threading
import time

import pytest

from agent import main, race
from agent.prover_loop import Result


def _result(statement: str, **fields) -> Result:
    return Result(statement=statement, **{"proved": False, "steps": 1, "seconds": 0.1, **fields})


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr("agent.cli.prove._warn_model_mismatch", lambda: None)


def test_first_proof_wins_and_stops_the_others(monkeypatch) -> None:
    monkeypatch.setattr(race, "GRACE_SECONDS", 2)
    stopped = threading.Event()

    def prove(statement, *, model_name=None, should_stop=None, max_steps=0, **options):
        if model_name is None:
            assert max_steps == 0 and not options.get("skip_hammers")     # automation, once
            return _result(statement)
        assert options["skip_hammers"] and max_steps == 9
        if model_name == "fast":
            return _result(statement, proved=True, proof="done", model="fast", total_tokens=10)
        while not should_stop():
            time.sleep(0.01)
        stopped.set()
        return _result(statement, model="slow", total_tokens=7, stopped=True)

    r = race.race(prove, "theorem t : True := by", ["slow", "fast"], max_steps=9, verbose=False)
    assert r.proved and r.model == "fast"
    assert stopped.wait(2)
    assert r.total_tokens == 17 and len(r.attempts) == 2


def test_race_ends_with_automation_and_survives_a_broken_model() -> None:
    def easy(statement, **options):
        assert options.get("model_name") is None
        return _result(statement, refutation={"values": [["n", "5"]], "proof": "x"})

    assert race.race(easy, "s", ["a", "b"], verbose=False).refutation

    def one_broken(statement, *, model_name=None, **_):
        if model_name == "bad":
            raise RuntimeError("no such model")
        return _result(statement, best_attempt="x" if model_name else "", open_goals="⊢ a")

    assert race.race(one_broken, "s", ["bad", "ok"], verbose=False).best_attempt == "x"

    def all_broken(statement, *, model_name=None, **_):
        if model_name:
            raise RuntimeError("no such model")
        return _result(statement)

    with pytest.raises(RuntimeError, match="no such model"):
        race.race(all_broken, "s", ["a", "b"], verbose=False)


def _prove(monkeypatch, capsys, result: Result, *flags: str) -> tuple[int, str, dict]:
    seen: dict = {}
    monkeypatch.setattr(main, "prove", lambda statement, **options: (seen.update(options), result)[1])
    args = main._build_parser().parse_args(["prove", "theorem t : True := by", *flags])
    code = args.fn(args)
    out = capsys.readouterr()
    return code, out.out + out.err, seen


def test_prove_passes_hints_and_context(monkeypatch, capsys, tmp_path, scripted_audit) -> None:
    paper = tmp_path / "paper.txt"
    paper.write_text("Use induction.")
    statement = "theorem t : True := by"
    proof = statement + " trivial"
    result = _result(statement, proved=True, proof=proof, check=scripted_audit(statement, proof))
    code, out, seen = _prove(monkeypatch, capsys, result,
                             "--hint", "try omega", "--context", str(paper), "--models", "m1", "--link")
    assert code == 0
    assert "try omega" in seen["notes"] and "Use induction." in seen["notes"]
    assert seen["model_name"] == "m1"
    assert "https://live.lean-lang.org/#code=theorem%20t%20%3A%20True%20%3A%3D%20by%20trivial" in out


@pytest.mark.parametrize("output", ["json", "transcript"])
@pytest.mark.parametrize("flags", [("--models", "fast,slow"), ("--n-attempts", "2")])
def test_a_failed_attempt_does_not_hide_the_proof(monkeypatch, capsys, output, flags, scripted_audit) -> None:
    def prove(statement, *, on_event, **options) -> Result:
        for proved in (True, False):                # the slower one reports last
            on_event({"event": "result", "proved": proved, "steps": 1, "seconds": 0.1, "stopped": not proved})
        proof = statement + " trivial"
        return _result(statement, proved=True, proof=proof, check=scripted_audit(statement, proof))

    monkeypatch.setattr(main, "prove", prove)
    monkeypatch.setattr(main, "prove_best_of", lambda statement, n_attempts, **options: prove(statement, **options))
    args = main._build_parser().parse_args(["prove", "theorem t : True := by", "--output", output, *flags])
    assert args.fn(args) == 0
    assert capsys.readouterr().out


def test_prove_says_what_went_wrong(monkeypatch, capsys) -> None:
    false = _result("t", refutation={"values": [["n", "5"]], "proof": "p", "lean": "example : ¬ (∀ n, n < 5) := p"})
    code, out, _ = _prove(monkeypatch, capsys, false)
    assert code == 1 and "Unresolved" in out and "Refuted" not in out and "example : ¬" not in out

    code, out, _ = _prove(monkeypatch, capsys, _result("t", error="Mathlib is not built."))
    assert code == 2 and "Mathlib is not built." in out

    code, out, _ = _prove(monkeypatch, capsys, _result("t", best_attempt="  simp", open_goals="⊢ x = y"))
    assert code == 1 and "Best attempt:\n  simp" in out and "⊢ x = y" in out


def test_ask_reports_the_same_as_json(monkeypatch, capsys) -> None:
    monkeypatch.setattr(main, "prove", lambda *_a, **_k: _result("t", best_attempt="  simp", open_goals="⊢ x = y"))
    args = main._build_parser().parse_args(["ask", "theorem t : True := by"])
    assert args.fn(args) == 1
    answer = json.loads(capsys.readouterr().out)
    assert answer["proof"] is None and answer["best_attempt"] == "  simp" and answer["open_goals"] == "⊢ x = y"
