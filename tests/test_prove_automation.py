"""`prove` together with Lean's own automation (real Lean, scripted model)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent import disprove, llm, prover_loop, search
from tests.lean_project import make_project, needs_lean

pytestmark = needs_lean


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    return make_project(tmp_path_factory.mktemp("prove") / "demo")


@pytest.fixture
def run(project, tmp_path, monkeypatch):
    """run(statement, *replies) -> (result, what the model was asked)."""
    monkeypatch.setenv("PROVER_LEAN_DIR", str(project))
    monkeypatch.setenv("PROVER_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("PROVER_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(prover_loop, "HEADER", "open Nat\n\n")

    def go(statement: str, *replies: str, **options):
        asked: list[str] = []
        answers = iter(replies)

        def chat(system, messages, **_):
            asked.append(f"{system}\n=====\n{messages[-1]['content']}")
            return llm.LLMResponse(content=f"```lean\n{next(answers)}\n```", prompt_tokens=5, completion_tokens=5,
                                   total_tokens=10)

        monkeypatch.setattr(llm, "chat", chat)
        options = {"max_steps": max(1, len(replies)), "record_session": False, **options}
        r = prover_loop.prove(statement, verbose=False, **options)
        return r, asked

    return go


def test_no_model_for_what_automation_can_do(run) -> None:
    r, asked = run("theorem t (a b : Nat) (h : a < b) : a + 1 ≤ b := by", max_steps=5)
    assert r.proved and not asked and r.total_tokens == 0
    assert "prover_" not in r.proof and "ProverSupport" not in r.proof      # stands on its own


def test_false_statement_ends_the_run(run) -> None:
    r, asked = run("theorem t (n : Nat) : n < 5 := by", max_steps=5)
    assert not r.proved and not asked
    assert disprove.is_refuted(r.statement, r.refutation)
    assert r.refutation["check"]["replayed"] is True
    assert r.refutation["values"] == [["n", "5"]]


def test_broken_statement_ends_the_run(run) -> None:
    r, asked = run("theorem t (n : Nat) : n < \"five\" := by", max_steps=5)
    assert not r.proved and not asked
    assert "does not compile" in r.error and "String" in r.error


def test_an_unknown_word_is_an_error_not_a_variable(run) -> None:
    r, asked = run("theorem t (n : Nat) (h : n ∈ Primess) : n = n := by", max_steps=5)
    assert not r.proved and not asked
    assert "Unknown identifier `Primess`" in r.error and ":3:" in r.error       # the line in the file, not one further
    r, _ = run("theorem t (xs : List α) : xs ++ [] = xs := by")
    assert r.proved and "set_option" not in r.proof                             # `α` may be left to Lean


# Induction gets nowhere here, unless somebody has the idea to prove more than is asked.
HARD = """theorem t (go : Nat → Nat → Nat) (stop : ∀ s, go 0 s = s) (step : ∀ n s, go (n + 1) s = go n (s + 2))
    (n : Nat) : go n 0 = 2 * n := by"""
MORE = "have all : ∀ m s, go m s = s + 2 * m := by"


def test_sketch_steps_are_closed_or_reported(run) -> None:
    r, asked = run(
        HARD,
        f"have base : go 0 0 = go 0 0 := by sorry\nhave wrong : go 1 0 = 7 := by sorry\n{MORE} sorry\nsimp [all]",
        f"{MORE}\n  intro m\n  induction m with\n  | zero => sorry\n  | succ k ih => sorry\nsorry",
        max_steps=3, notes="use induction on n",
    )
    assert r.proved, r.open_goals
    assert "sorry" not in r.proof
    assert "use induction on n" in asked[0]
    # The second request shows which steps are closed, and which are not.
    assert "closed by" in asked[1] and "still open" in asked[1]
    assert "have base : go 0 0 = go 0 0 := by rfl" in asked[1]


def test_model_code_is_not_run(run, tmp_path) -> None:
    target = tmp_path / "written.txt"
    r, asked = run(HARD, f'run_tac IO.FS.writeFile "{target}" "x"\nsimp', "simp", max_steps=2)
    assert not r.proved and not target.exists()
    assert "run_tac" in asked[1] and "runs a program" in asked[1]


def test_failure_keeps_the_best_attempt(run) -> None:
    r, _ = run(HARD, "exact foo\nexact bar", "induction n with\n| zero => exact stop 0\n| succ k ih => skip", "exact nope", max_steps=3)
    assert not r.proved
    assert "succ k ih" in r.best_attempt
    assert "go (k + 1) 0 = 2 * (k + 1)" in r.open_goals


PARTIAL = f"{MORE}\n  intro m\n  induction m with\n  | zero => simp [stop]\n  | succ k ih => skip\nsimp [all]"
COMPLETE = PARTIAL.replace("skip", "intro s; rw [step, ih]; omega")


def test_a_session_can_be_continued(run) -> None:
    before, _ = run(HARD, "exact foo", PARTIAL, record_session=True, problem_id="hard")
    assert not before.proved
    said: list[dict] = []
    session = Path(before.session_path).stem
    r, asked = run(HARD, COMPLETE, max_steps=2, resume_from=session, on_event=said.append)
    assert r.proved and len(asked) == 1
    assert "go (k + 1) s = s + 2 * (k + 1)" in asked[0]          # it starts from the last attempt, checked again
    assert next(e for e in said if e["event"] == "resume")["seed_turns"] == 2
    r, asked = run(HARD, COMPLETE, max_steps=2, resume_from=session, branch_at=1)
    assert r.proved and "foo" in asked[0]                        # or from an earlier one


def test_beam_search_goes_on_from_the_best_attempts(project, monkeypatch) -> None:
    monkeypatch.setenv("PROVER_LEAN_DIR", str(project))
    for module in (prover_loop, search):
        monkeypatch.setattr(module, "HEADER", "open Nat\n\n")
    asked: list[tuple[int, float]] = []

    def chat(_system, messages, *, temperature, **_):
        """Finishes the partial proof when shown it; before that, one good reply and one bad."""
        asked.append((len(messages), temperature))
        reply = COMPLETE if "=> skip" in str(messages) else PARTIAL if temperature > 0.3 else "exact foo"
        return llm.LLMResponse(content=f"```lean\n{reply}\n```")

    monkeypatch.setattr(llm, "chat", chat)
    found = search.search_problem(HARD, beam_width=2, max_steps=5)
    assert found.proved and "rw [step, ih]" in found.proof
    assert sorted(asked)[:2] == [(1, 0.2), (1, 0.5)]             # two replies to the start, at different temperatures
    assert len(asked) == 4                                       # the second round is the last one

    asked.clear()
    assert search.search_problem("theorem t (a b : Nat) (h : a < b) : a + 1 ≤ b := by").proved
    assert search.search_problem("theorem t (n : Nat) : n < 5 := by").refutation["values"] == [["n", "5"]]
    assert "Unknown identifier `Primess`" in search.search_problem("theorem t (n : Nat) (h : n ∈ Primess) : n = n := by").error
    assert not asked                                             # none of these needs a model


def test_beam_search_reports_every_problem(tmp_path, monkeypatch, capsys) -> None:
    states = {"a": search.State(proved=True, proof="rfl"), "b": search.State(error="the statement does not compile"),
              "c": search.State(refutation={"values": []})}
    monkeypatch.setattr(search, "search_problem", lambda statement, **_: states[statement.split()[1]])
    problems, out = tmp_path / "problems.json", tmp_path / "report.json"

    def run(*ids: str) -> int:
        problems.write_text(json.dumps([{"id": i, "difficulty": "easy", "statement": f"theorem {i} : True := by"} for i in ids]))
        return search.main(["--problems", str(problems), "--out", str(out)])

    assert run("a", "b", "c") == 0
    # A bare historical sample cannot count as a verified refutation.
    assert [(r["proved"], r["false"], r["error"][:13]) for r in json.loads(out.read_text())] == [
        (True, False, ""), (False, False, "the statement"), (False, False, "")]
    printed = capsys.readouterr()
    assert "1/3 proved" in printed.out and "b: the statement does not compile" in printed.err
    assert run("b") == 2
