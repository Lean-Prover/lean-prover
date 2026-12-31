"""Commands that lost, mixed up or invented results: one test for each repair."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agent import datagen, fill, llm, prover_loop, synth_lean
from agent import main as cli
from agent.problems import active_problems, load_problems
from agent.session_manager import SessionManager, SessionRecord

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "benchmark"))
import make_report


def problems(tmp_path: Path, *ids: str) -> Path:
    path = tmp_path / "problems.json"
    path.write_text(json.dumps([{"id": i, "difficulty": "easy", "statement": f"theorem {i} : True := by\n  sorry"} for i in ids]))
    return path


def bench(path: Path, **over) -> argparse.Namespace:
    return argparse.Namespace(**{
        "problems": str(path), "set": None, "max_steps": 4, "start": 1, "report": None, "parallel": 1, "no_goal_feedback": True,
        "no_hammers": False, "n_attempts": 1, "full_file": False, "adaptive": False, "validate": False, "no_record": True,
        "results": None, **over})


# ---- reports -------------------------------------------------------------

def test_make_report_finds_sessions_and_keeps_old_reports(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("PROVER_SESSIONS_DIR", str(tmp_path / "sessions"))
    (tmp_path / "sessions").mkdir()
    path, out = problems(tmp_path, "add_comm'"), tmp_path / "report.json"
    out.write_text("the report of last week")
    assert make_report.main([str(path), str(out)]) == 1                     # nothing recorded: nothing replaced
    assert out.read_text() == "the report of last week"
    events = [{"event": "start", "problem_id": "add_comm'", "model": "m"}, {"event": "result", "proved": True, "steps": 2}]
    (tmp_path / "sessions" / "20260101-000000-add_comm.jsonl").write_text("\n".join(map(json.dumps, events)))
    assert make_report.main([str(path), str(out)]) == 0
    assert (json.loads(out.read_text())["score"], json.loads(out.read_text())["model"]) == (1, "m")


@pytest.mark.parametrize("parallel", [1, 2])
def test_ctrl_c_keeps_what_was_finished(tmp_path, monkeypatch, capsys, parallel, scripted_benchmark) -> None:
    done = threading.Event()

    def one(p, *_):
        if p["id"] == "b":
            done.wait(5)
            raise KeyboardInterrupt
        done.set()
        return scripted_benchmark(p), 0, 0.0

    monkeypatch.setattr(cli, "_prove_one", one)
    report = tmp_path / "report.json"
    report.write_text("complete")
    assert cli.cmd_bench(bench(problems(tmp_path, "a", "b"), report=str(report), parallel=parallel)) == 130
    kept = json.loads((tmp_path / "report.partial.json").read_text())
    assert [r["id"] for r in kept["results"]] == ["a"] and kept["complete"] is False
    assert report.read_text() == "complete"


def test_one_crash_does_not_end_the_run(tmp_path, monkeypatch, capsys, scripted_benchmark) -> None:
    def one(p, *_):
        if p["id"] == "a":
            raise RuntimeError("disk full")
        return scripted_benchmark(p), 0, 0.0

    monkeypatch.setattr(cli, "_prove_one", one)
    report = tmp_path / "report.json"
    assert cli.cmd_bench(bench(problems(tmp_path, "a", "b"), report=str(report))) == 0
    assert [(r["id"], r["proved"]) for r in json.loads(report.read_text())["results"]] == [("a", False), ("b", True)]
    assert "Problems that could not be tried: 1" in capsys.readouterr().out


def test_start_continues_the_same_report(tmp_path, monkeypatch, capsys, scripted_benchmark) -> None:
    from agent import validate

    def solved(p, *_):
        row = scripted_benchmark(p, tokens=5, prompt_tokens=3, completion_tokens=2, model_calls=1, pricing_status="estimated")
        return row, 5, 0.0

    monkeypatch.setenv("PROVER_LEAN_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_prove_one", solved)
    path, report = problems(tmp_path, "a", "b", "c"), str(tmp_path / "report.json")
    assert cli.cmd_bench(bench(path, report=report)) == 0
    before = Path(report).read_bytes()
    monkeypatch.setattr(cli, "_prove_one", lambda p, *_: (scripted_benchmark(p, proved=False), 0, 0.0))
    for drift in ({"parallel": 2}, {"n_attempts": 2}, {"full_file": True}, {"no_hammers": True}):
        assert cli.cmd_bench(bench(path, report=report, start=3, **drift)) == 2
        assert Path(report).read_bytes() == before
    for drift in ({"id": "b"}, {"statement": "theorem a : False"}, {"proof": "other"},
                  {"check": None}, {"false": "unverified"}, {"statement_hash": "other"},
                  {"tokens": -1}, {"model_calls": 0}, {"pricing_status": "not_used"},
                  {"prompt_tokens": None}, {"cost_usd": -1}):
        previous = json.loads(before)
        previous["results"][0].update(drift)
        Path(report).write_text(json.dumps(previous))
        assert cli.cmd_bench(bench(path, report=report, start=3)) == 2
        assert json.loads(Path(report).read_text()) == previous
    Path(report).write_bytes(before)
    with monkeypatch.context() as m:
        m.setattr(validate, "validate_text", lambda *a, **k: validate.ValidationResult(False, "no checker", "", []))
        assert cli.cmd_bench(bench(path, report=report, start=3)) == 2
        assert Path(report).read_bytes() == before
    assert cli.cmd_bench(bench(path, report=report, start=3)) == 0
    assert [r["proved"] for r in json.loads(Path(report).read_text())["results"]] == [True, True, False]
    assert cli.cmd_bench(bench(path, report=report, start=3, max_steps=9)) == 2      # another budget: not the same run
    assert cli.cmd_bench(bench(path, start=4)) == 2


# ---- leaderboard ---------------------------------------------------------

@pytest.fixture
def board(tmp_path, monkeypatch, scripted_benchmark):
    """record(result fields) -> (exit code, board file)."""
    path = tmp_path / "board.json"
    monkeypatch.setattr(cli, "BOARD_FILE", str(path))

    def record(name="m", levels=None, **over):
        monkeypatch.setattr(cli, "_prove_one", lambda p, *_: (scripted_benchmark(p, **over), 0, 0.0))
        source = problems(tmp_path, "a")
        if levels:
            source.write_text(json.dumps([{"id": f"a{i}", "difficulty": level, "statement": f"theorem a{i} : True"}
                                          for i, level in enumerate(levels)]))
        args = argparse.Namespace(problems=str(source), max_steps=4, name=name, set=None, results=None)
        return cli._leaderboard_run(args), path

    return record


def test_an_outage_is_not_a_score(board, capsys) -> None:
    code, path = board(proved=False, trace=[{"event": "llm_error", "error": "connection refused"}])
    assert code == 1 and not path.exists()
    assert "not recorded: 1/1" in capsys.readouterr().err
    assert board(proved=False, trace=[{"event": "llm_error"}, {"event": "llm_response"}])[0] == 0      # it did answer


def test_a_damaged_board_is_not_replaced(board, capsys) -> None:
    _, path = board()
    path.write_text('[{"name": "old", "score": 9')
    assert board()[0] == 1
    assert path.read_text() == '[{"name": "old", "score": 9'


def test_the_board_ranks_runs_under_the_same_conditions(board, tmp_path, capsys) -> None:
    def show() -> tuple[int, str, str]:
        code = cli.cmd_leaderboard(argparse.Namespace(problems=str(tmp_path / "problems.json"), max_steps=4, run=False))
        return code, *capsys.readouterr()

    assert show() == (0, "Leaderboard is empty. Run `prover leaderboard --run` after a benchmark.\n", "")
    levels = ["hard", "easy", "trivial", "medium", "extra"]
    board(name="none", levels=levels, proved=False, trace=[{"event": "llm_response"}])
    _, path = board(name="all", levels=levels)
    entries = json.loads(path.read_text())
    path.write_text(json.dumps([*entries, {**entries[0], "name": "longer", "max_steps": 50}]))
    capsys.readouterr()
    code, out, _ = show()
    assert code == 0 and out.splitlines()[1:] == [
        " 1 all                            5/5  trivial:1/1 easy:1/1 medium:1/1 hard:1/1 extra:1/1",
        " 2 none                           0/5  trivial:0/1 easy:0/1 medium:0/1 hard:0/1 extra:0/1",
        "",
        "Not ranked, because they ran under other conditions: 1",
        "  - longer: max_steps=50 (need 4)",
    ]
    path.write_text('[{"name": "old", "sco')
    assert show()[0] == 1


def test_runs_that_end_together_are_all_recorded(tmp_path) -> None:
    code = f"""
import argparse, sys
sys.path.insert(0, {str(ROOT)!r})
from agent import main as cli
cli.BOARD_FILE = {str(tmp_path / "board.json")!r}
from agent.problems import statement_hash
from agent.proofkit import digest
def unproved(tasks, *args, **kwargs):
    task, = tasks
    statement = task["statement"]
    return [dict(task, proved=False, verified=False, outcome="unresolved",
                 statement_hash=statement_hash(statement), statement_sha256=digest(statement.strip()),
                 steps=0, tokens=0, model_calls=0, prompt_tokens=0, completion_tokens=0,
                 pricing_status="not_used", cost_usd=0.0)], 0, 0.0
cli._run_problems = unproved
sys.exit(cli._leaderboard_run(argparse.Namespace(problems={str(problems(tmp_path, "a"))!r}, max_steps=0, name=sys.argv[1], set=None)))
"""
    runs = [subprocess.Popen([sys.executable, "-c", code, f"m{i}"], stdout=subprocess.DEVNULL) for i in range(4)]
    assert [r.wait(60) for r in runs] == [0] * 4
    assert {e["name"] for e in json.loads((tmp_path / "board.json").read_text())} == {"m0", "m1", "m2", "m3"}


def test_share_solved_decides_the_rank(tmp_path, monkeypatch, capsys) -> None:
    big, small = {"name": "big", "score": 60, "total": 108}, {"name": "small", "score": 9, "total": 10}
    assert [e["name"] for e in cli._upsert_board([big], small, {})] == ["small", "big"]


# ---- training data -------------------------------------------------------

def test_synth_lean_adds_to_a_corpus(tmp_path) -> None:
    out = tmp_path / "corpus.jsonl"
    out.write_text('{"id": "mine", "statement": "theorem mine : True", "tactic": "trivial"}\n')
    report = {"tactic": "prover_finish", "solved_ids": [{"id": "a", "statement": "theorem a : True := by sorry", "tactic": "simp"}]}
    assert (synth_lean.write_corpus(report, out), synth_lean.write_corpus(report, out)) == (1, 0)
    assert [json.loads(line)["id"] for line in out.read_text().splitlines()] == ["mine", "a"]
    assert json.loads(out.read_text().splitlines()[1])["tactic"] == "simp"          # the proof that was found


def test_test_sets_stay_out_of_training_data(tmp_path) -> None:
    held = json.loads((ROOT / "benchmark" / "minif2f_test.json").read_text())[0]["statement"]
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text("\n".join(json.dumps({"id": i, "statement": s, "tactic": "simp"})
                                for i, s in (("leak", held), ("fine", "theorem fine : True := by sorry"))))
    assert [e["id"] for e in datagen.gather(corpus, [], datagen.held_out_keys())] == ["fine"]


def test_training_rows_are_complete(tmp_path) -> None:
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text('not json\n[1]\n{"id": "a", "statement": "theorem a : True := by\\n  trivial"}\n{"id": "b", "statement": "theorem b : True := by sorry"}\n')
    assert [(e["id"], e["tactic"]) for e in datagen.gather(corpus, [])] == [("a", "trivial")]


def test_problems_nobody_can_prove_are_left_out(tmp_path) -> None:
    path = tmp_path / "problems.json"
    path.write_text(json.dumps([
        {"id": "open_answer", "difficulty": "putnam", "statement": "abbrev answer : ℕ := sorry\n\ntheorem t : answer = 2 := by\n  sorry"},
        {"id": "no_compile", "difficulty": "putnam", "statement": "theorem u : Foo := by\n  sorry", "compiles": False},
        {"id": "good", "difficulty": "putnam", "statement": "abbrev answer : ℕ := 2\n\ntheorem v : answer = 2 := by\n  sorry"}]))
    assert [p.id for p in active_problems(load_problems(path))] == ["good"]


# ---- the proof loop ------------------------------------------------------

def test_get_lean_file_always_uses_tmp(tmp_path) -> None:
    """A run must never rewrite the bundled src/Prover.lean (a baseline run
    once did). No problem_id still lands in lean/tmp/, not src/."""
    from agent import prover_loop

    assert prover_loop._get_lean_file("p1", tmp_path) == tmp_path / "tmp" / "Prover_p1.lean"
    assert prover_loop._get_lean_file(None, tmp_path) == tmp_path / "tmp" / "Prover_interactive.lean"
    assert prover_loop._get_lean_file("../evil", tmp_path).parent == tmp_path / "tmp"


def test_two_runs_do_not_share_a_file(tmp_path) -> None:
    path = tmp_path / "src" / "Prover.lean"
    first, lock = prover_loop._claim_lean_file(path)
    second, _ = prover_loop._claim_lean_file(path)
    assert first == path and second != path and second.suffix == ".lean"
    lock.close()
    assert prover_loop._claim_lean_file(path)[0] == path


def test_the_last_reply_is_checked(tmp_path, monkeypatch, scripted_audit) -> None:
    monkeypatch.setenv("PROVER_LEAN_DIR", str(tmp_path))
    monkeypatch.setenv("PROVER_AUTOMATION", "0")
    checked: list[str] = []

    from agent import ports

    class Lean(ports.DefaultLeanRunner):
        def check_file(self, path, *_, **__):
            checked.append(path.read_text())
            return "good_tactic" in checked[-1], "error: no"

    monkeypatch.setattr(llm, "chat", lambda *a, **k: llm.LLMResponse(content="```lean\ngood_tactic\n```"))
    r = prover_loop.prove("theorem t : True := by", max_steps=1, verbose=False, record_session=False, goal_feedback=False,
                          skip_hammers=True, lean_runner=Lean())
    assert r.proved and "good_tactic" in checked[-1]


# ---- the session index ---------------------------------------------------

def test_titles_survive_the_end_of_a_run(tmp_path) -> None:
    manager = SessionManager(tmp_path)
    manager.upsert(SessionRecord(id="s", path="s.jsonl", problem_id="p", model="m", status="running"))
    manager.rename("s", "my proof")
    manager.upsert(SessionRecord(id="s", path="s.jsonl", problem_id="p", model="m", status="proved", proved=True))
    assert (manager.get("s").title, manager.get("s").status) == ("my proof", "proved")


def test_index_keeps_every_session(tmp_path) -> None:
    def add(i: int) -> None:
        SessionManager(tmp_path).upsert(SessionRecord(id=f"s{i}", path=f"s{i}.jsonl", problem_id=None, model="m"))

    threads = [threading.Thread(target=add, args=(i,)) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(SessionManager(tmp_path).list_sessions()) == 20


# ---- bad input -----------------------------------------------------------

@pytest.mark.parametrize("argv", [
    ["bench", "--problems", "{dir}/missing.json"], ["bench", "--problems", "{dir}/bad.json"],
    ["synth-lean", "--report", "{dir}/missing.json"], ["export", "nothing-like-it"],
])
def test_bad_input_is_one_line_not_a_traceback(tmp_path, monkeypatch, capsys, argv) -> None:
    monkeypatch.setenv("PROVER_SESSIONS_DIR", str(tmp_path / "sessions"))
    (tmp_path / "bad.json").write_text('{"id": ')
    with pytest.raises(SystemExit) as stop:
        cli.cli([a.replace("{dir}", str(tmp_path)) for a in argv])
    said = capsys.readouterr().err
    assert stop.value.code == 2 and said.strip() and "Traceback" not in said


# ---- working without a key -----------------------------------------------

def test_a_missing_key_is_said_once_and_automation_goes_on(tmp_path, monkeypatch, capsys) -> None:
    from agent import fill

    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "PROVER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "A.lean"
    path.write_text("theorem t : 1 = 1 := by sorry\n")
    asked = []
    monkeypatch.setattr(fill, "fill_file", lambda *_a, ask, **_k: (asked.append(ask), fill.Outcome("", "", []))[1])
    assert cli._build_parser().parse_args(["fill", str(path)]).fn is not None
    for flags, expected in ((["fill", str(path)], True), (["fill", str(path), "--no-model"], False)):
        with pytest.raises(SystemExit) as done:
            cli.cli(flags)
        err = capsys.readouterr().err
        assert done.value.code == 0 and asked.pop() is None                 # no model is asked
        assert ("OPENAI_API_KEY" in err and "only Lean's own automation is used" in err) is expected
    from agent.cli.common import _warn_model_mismatch

    _warn_model_mismatch()
    assert "[model warn]" in capsys.readouterr().err


def test_a_diff_names_the_file_as_seen_from_here(tmp_path, monkeypatch) -> None:
    from agent.cli.files import _diff

    path = tmp_path / "src" / "A.lean"
    monkeypatch.chdir(tmp_path)
    assert _diff(path, "a\n", "b\n").splitlines()[:2] == ["--- a/src/A.lean", "+++ b/src/A.lean"]
    monkeypatch.chdir("/")
    assert f"--- a{path}" in _diff(path, "a\n", "b\n")


# ---- exports -------------------------------------------------------------

def test_an_export_shows_the_outcome_and_the_price_of_the_model_that_ran(tmp_path, monkeypatch) -> None:
    from agent.session_export import export_session

    monkeypatch.setenv("PROVER_MODEL", "gpt-4o-mini")
    tokens = {"prompt_tokens": 1_000_000, "completion_tokens": 0}
    records = [{"event": "start", "statement": "theorem t : a = b", "model": "claude-opus-5-6"},
               {"event": "llm_response", "step": 1, "body": "  simp", **tokens},
               {"event": "result", "proved": False, "steps": 1, "seconds": 1.0, "best_attempt": "  have h := x\n  sorry",
                "open_goals": "⊢ a = b"}]
    text = export_session(records, tmp_path / "s.md", format="markdown").read_text(encoding="utf-8")
    assert "### Best attempt" in text and "have h := x" in text and "### Still open" in text and "⊢ a = b" in text
    assert f"${llm.estimate_cost(1_000_000, 0, 'claude-opus-5-6'):.4f}" in text


# ---- what a run leaves behind ----

def test_a_session_ends_with_what_was_found(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("PROVER_SESSIONS_DIR", str(tmp_path))
    ends = {
        "proved": ({"proved": True, "proof": "theorem t : True := trivial\n"}, "\nProof:\ntheorem t : True := trivial\n"),
        "false": ({"proved": False, "refutation": {"values": [["n", "5"]], "proof": "x", "lean": "example : ¬ t := x"}},
                  "\nRefutation:\nexample : ¬ t := x\n"),
        "broken": ({"proved": False, "error": "the statement does not compile"}, "\nProblem:\nthe statement does not compile\n"),
        "open": ({"proved": False, "best_attempt": "  simp", "open_goals": "⊢ a"},
                 "\nBest attempt:\n  simp\n\nStill open:\n⊢ a\n"),
    }
    for name, (end, _) in ends.items():
        events = [{"event": "start", "problem_id": name, "model": "m"}, {"event": "result", "steps": 2, "seconds": 1.0, **end}]
        (tmp_path / f"20260101-000000-{name}.jsonl").write_text("\n".join(map(json.dumps, events)))
    for name, (_, shown) in ends.items():
        with pytest.raises(SystemExit) as stop:
            cli.cli(["sessions", name])
        assert stop.value.code in (0, None) and capsys.readouterr().out.endswith(shown), name
    with pytest.raises(SystemExit):
        cli.cli(["sessions"])
    listed = capsys.readouterr().out.splitlines()
    assert next(line for line in listed if "-false" in line).endswith(" false statement")
    assert next(line for line in listed if "-broken" in line).endswith(" could not run")


def test_incomplete_runs_show_counts_without_a_score(tmp_path, monkeypatch, capsys, scripted_benchmark) -> None:
    path = problems(tmp_path, "auto", "model", "open", "broken")
    kinds = {"auto": {}, "model": {"model_calls": 1, "pricing_status": "estimated"}, "open": {"proved": False},
             "broken": {"proved": False, "outcome": "error", "error": "no lake\nlong output"}}
    monkeypatch.setattr(cli, "_prove_one", lambda p, *_: (scripted_benchmark(p, **kinds[p["id"]]), 0, 0.0))
    report = tmp_path / "report.json"
    assert cli.cmd_bench(bench(path, report=str(report))) == 0  # preserve the mixed-run exit
    out = capsys.readouterr().out
    assert "No score. 1 unjudged, 2 verified, 0 refuted." in out and "Score:" not in out
    assert "Proved without a model: 1" in out
    assert "Problems that could not be tried: 1\n  broken: no lake\n" in out and "long output" not in out
    data = json.loads(report.read_text())
    assert data["status"] == "incomplete" and not data["complete"]
    assert (data["unjudged"], data["unresolved"], data["remaining"], data["score"]) == (1, 1, 0, 2)


def test_interrupted_report_cannot_replace_problem_file(tmp_path, monkeypatch):
    source = problems(tmp_path, "a").rename(tmp_path / "report.partial.json")
    original = source.read_bytes()
    monkeypatch.setattr(cli, "_prove_one", lambda *a: pytest.fail("solver ran before the output check"))
    assert cli.cmd_bench(bench(source, report=str(tmp_path / "report.json"))) == 2
    assert source.read_bytes() == original


@pytest.mark.parametrize("update", [
    {"verified": False}, {"statement": "theorem t : False"}, {"proved": 1}, {"statement_sha256": "wrong"},
    {"check": {}}, {"proof": "changed"}, {"outcome": "unresolved"}, {"id": "other"}, {"difficulty": "medium"},
    {"verification": "skipped"}, {"tokens": 20}, {"model_calls": 1, "pricing_status": "estimated"},
    {"attempt_usage": [{"model": "m", "model_calls": 1}]},
])
def test_bad_proposals_cannot_enter_a_raw_score(tmp_path, monkeypatch, capsys, scripted_benchmark, update):
    path = problems(tmp_path, "t")
    report, compact = tmp_path / "report.json", tmp_path / "compact.json"
    report.write_text("keep the last run")
    monkeypatch.setattr(cli, "_prove_one", lambda p, *_: (scripted_benchmark(p, **update), 0, 0.0))
    assert cli.cmd_bench(bench(path, max_steps=0, report=str(report), results=str(compact))) == 2
    assert "score:" not in capsys.readouterr().out.lower()
    assert report.read_text() == "keep the last run" and not compact.exists()


def test_subset_without_a_prefix_is_not_a_full_score(tmp_path, monkeypatch, capsys, scripted_benchmark):
    path = problems(tmp_path, "a", "b")
    report = tmp_path / "report.json"
    monkeypatch.setattr(cli, "_prove_one", lambda p, *_: (scripted_benchmark(p), 0, 0.0))
    assert cli.cmd_bench(bench(path, start=2, report=str(report), validate=False)) == 0
    out = capsys.readouterr().out
    assert "No score. 1 unjudged" in out and "Score:" not in out
    doc = json.loads(report.read_text())
    assert not doc["complete"] and doc["remaining"] == doc["unjudged"] == 1


def test_validated_scores_count_only_proofs_that_pass(tmp_path, monkeypatch, capsys, scripted_benchmark) -> None:
    from agent import validate

    path = problems(tmp_path, "good", "bad", "gone")
    def attempt(p, *_a, **_k):
        file = tmp_path / f"{p['id']}.lean"
        row = scripted_benchmark(p, lean_file=str(file))
        if p["id"] != "gone":
            file.write_text(row["proof"])
        return row, 0, 0.0

    original = validate.validate_file

    def verify(file, *args, **kwargs):
        if file.stem == "bad":
            return validate.ValidationResult(False, "uses sorryAx", "", [])
        return original(file, *args, **kwargs)

    monkeypatch.setattr(cli, "_prove_one", attempt)
    monkeypatch.setattr(validate, "validate_file", verify)
    report = tmp_path / "report.json"
    assert cli.cmd_bench(bench(path, validate=True, report=str(report))) == 0
    out, err = capsys.readouterr()
    assert "No score. 2 unjudged, 1 verified, 0 refuted." in out and "score:" not in out.lower()
    assert "validate fail bad: uses sorryAx" in out and "validate fail gone: proof file missing" in err
    assert "Proved without a model: 1" in out
    assert json.loads(report.read_text())["score"] == 1


def test_a_run_that_could_try_nothing_is_an_error(tmp_path, monkeypatch, capsys, scripted_benchmark) -> None:
    path = problems(tmp_path, "a", "b")
    def unavailable(p, *_):
        return scripted_benchmark(p, proved=False, outcome="unavailable", error="no lake"), 0, None
    monkeypatch.setattr(cli, "_prove_one", unavailable)
    assert cli.cmd_bench(bench(path)) == 2
    assert cli.cmd_bench(bench(path, start=3)) == 2
    assert "past the last problem" in capsys.readouterr().err
    assert cli.cmd_bench(bench(path, start=0)) == 2


def test_fill_prints_one_line_for_each_gap(tmp_path, monkeypatch, capsys) -> None:
    file = tmp_path / "A.lean"
    file.write_text("by sorry\n" * 4)
    common = {"start": 3, "stop": 8, "tactic": True, "goals": ["n : Nat\n⊢ Nat"]}
    gaps = [
        fill.Gap(0, line=1, decl="done", provable=True, solution="intro h\nexact h", **common),
        fill.Gap(1, line=2, decl="a_long_name", provable=True, refutation={"values": [["n", "5"]], "proof": "x"}, **common),
        fill.Gap(2, line=3, decl="value", provable=False, **common),
        fill.Gap(3, line=104, decl="", provable=True, failures=[("simp", "no"), ("omega", "no")], sketch="have h := sorry", **common),
    ]
    monkeypatch.setattr(fill, "fill_file", lambda *_a, **_k: fill.Outcome(file.read_text(), file.read_text(), gaps))
    with pytest.raises(SystemExit) as stop:
        cli.cli(["fill", str(file), "--no-model"])
    assert stop.value.code == 1
    assert capsys.readouterr().out == """\
  line 1    done         filled  intro h ...
  line 2    a_long_name  counterexample  n = 5
  line 3    value        data    a value is missing here (⊢ Nat): only you can choose it
  line 104  -            open    still open after 2 attempts

Open goal at line 104:
n : Nat
⊢ Nat

Best attempt (its `sorry` steps are open):
have h := sorry

1 of 4 filled. Nothing changed.
"""
