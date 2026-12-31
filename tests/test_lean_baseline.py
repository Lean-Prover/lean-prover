"""Unit tests for the Lean-native baseline runner (agent/lean_baseline.py)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import lean_baseline as lb
from agent.main import _build_parser
from agent.prover_loop import HEADER, Result


def test_build_lean_file_strips_sorry():
    text = lb.build_lean_file(
        "theorem foo (a b : \u2115) : a + b = b + a := by\n  sorry"
    )
    assert "import ProverSupport" in text
    assert "prover_finish" in text
    assert "sorry" not in text
    assert text.rstrip().endswith("prover_finish")


def test_build_lean_file_appends_by_when_missing():
    text = lb.build_lean_file("theorem foo (n : ℕ) : n + 0 = n")
    assert ":= by\n  prover_finish" in text


def test_signature_keeps_scaffolding_and_cuts_at_last_by():
    stmt = (
        "namespace Foo\n\ndef helper : ℕ := by\n  exact 3\n\n"
        "theorem prover_MainTheorem : True := by\n  sorry"
    )
    text = lb.build_lean_file(stmt)
    assert "def helper : ℕ := by\n  exact 3" in text
    assert "theorem prover_MainTheorem : True := by\n  prover_finish" in text
    assert text.count("prover_finish") == 1


def test_load_problems_flat_list(tmp_path: Path):
    f = tmp_path / "p.json"
    f.write_text(
        '[{"id":"a","difficulty":"trivial","statement":"theorem a : True := by sorry"}]',
        encoding="utf-8",
    )
    ps = lb.load_problems(f)
    assert len(ps) == 1
    assert ps[0].id == "a"
    assert ps[0].difficulty == "trivial"


def test_load_problems_wrapped_dict(tmp_path: Path):
    f = tmp_path / "p.json"
    f.write_text(
        '{"problems": [{"id":"b","tier":"easy","statement":"theorem b : True := by sorry"}]}',
        encoding="utf-8",
    )
    ps = lb.load_problems(f)
    assert ps[0].id == "b"
    assert ps[0].difficulty == "easy"


def test_run_baseline_aggregates_and_tiers(tmp_path: Path, monkeypatch, scripted_audit):
    probs = [
        lb.Problem("ok1", "trivial", "theorem ok1 : True := by sorry"),
        lb.Problem("bad1", "hard", "theorem bad1 : False := by sorry"),
        lb.Problem("ok2", "easy", "theorem ok2 : True := by sorry"),
    ]
    calls: list[str] = []

    def fake_check(f, lean_dir, timeout=120):
        calls.append(f.name)
        ok = f.name.startswith("Baseline_ok")
        return ok, ("" if ok else "unsolved goals")

    monkeypatch.setattr(lb, "check_file", fake_check)
    report = lb.run_baseline(probs, tmp_path, tmp_path, timeout=5)
    assert report["total"] == 3
    assert report["solved"] == 2
    assert len(calls) == 3
    assert report["tiers"]["trivial"] == {"solved": 1, "total": 1}
    assert report["tiers"]["hard"] == {"solved": 0, "total": 1}
    assert [s["id"] for s in report["solved_ids"]] == ["ok1", "ok2"]
    assert [s["id"] for s in report["unsolved_ids"]] == ["bad1"]


def test_build_lean_file_custom_tactic():
    text = lb.build_lean_file("theorem foo (n : \u2115) : n + 0 = n", "prover_search")
    assert text.rstrip().endswith("prover_search 3")


def test_build_lean_file_search_mode_sets_max_heartbeats():
    text = lb.build_lean_file("theorem foo (n : \u2115) : n + 0 = n", "prover_search")
    assert "set_option maxHeartbeats 0" in text
    plain = lb.build_lean_file("theorem foo (n : \u2115) : n + 0 = n")
    assert "maxHeartbeats" not in plain


def test_build_lean_file_search_budget_and_depth():
    text = lb.build_lean_file("theorem foo (n : \u2115) : n + 0 = n",
                              "prover_search", search_budget=4000, search_depth=4)
    assert "set_option prover_search.budget 4000" in text
    assert text.rstrip().endswith("prover_search 4")
    default = lb.build_lean_file("theorem foo (n : \u2115) : n + 0 = n", "prover_search")
    assert "prover_search 3" in default
    assert "prover_search.budget" not in default


def test_source_of_categories():
    assert lb._source_of("minif2f_amc12_2001_p2") == "amc12"
    assert lb._source_of("minif2f_mathd_algebra_214") == "mathd"
    assert lb._source_of("minif2f_imo_2000_p1") == "imo"
    assert lb._source_of("plain_problem_x") == "plain"


def test_breakdown_counts_by_source():
    report = {
        "solved_ids": [{"id": "minif2f_mathd_algebra_1"}, {"id": "minif2f_imo_2000_p1"}],
        "unsolved_ids": [{"id": "minif2f_mathd_numbertheory_2"}],
    }
    by_source: dict[str, dict[str, list[str]]] = {}
    for s in report["solved_ids"] + report["unsolved_ids"]:
        key = lb._source_of(s["id"])
        bucket = by_source.setdefault(key, {"solved": [], "unsolved": []})
        which = "solved" if any(s["id"] == x["id"] for x in report["solved_ids"]) else "unsolved"
        bucket[which].append(s["id"])
    assert by_source["mathd"]["solved"] == ["minif2f_mathd_algebra_1"]
    assert by_source["mathd"]["unsolved"] == ["minif2f_mathd_numbertheory_2"]
    assert by_source["imo"]["solved"] == ["minif2f_imo_2000_p1"]


def test_report_only_mode(tmp_path: Path, capsys, monkeypatch):
    report = {
        "tactic": "prover_search",
        "total": 2,
        "solved": 1,
        "seconds": 10.0,
        "tiers": {"minif2f_valid": {"solved": 1, "total": 2}},
        "solved_ids": [{"id": "minif2f_imo_2000_p1", "difficulty": "minif2f_valid"}],
        "unsolved_ids": [{"id": "minif2f_mathd_algebra_214", "difficulty": "minif2f_valid"}],
    }
    f = tmp_path / "r.json"
    f.write_text(__import__("json").dumps(report), encoding="utf-8")
    assert lb.main(["--report-only", str(f)]) == 0
    out = capsys.readouterr().out
    assert "prover_search" in out and "1/2" in out
    assert "imo" in out and "mathd" in out


def test_main_resume_merges_prior_report(tmp_path: Path, monkeypatch, capsys, scripted_audit) -> None:
    """`--start N` with an existing --out must merge, not overwrite (resume)."""
    probs = tmp_path / "problems.json"
    probs.write_text(json.dumps([
        {"id": "p1", "difficulty": "trivial",
         "statement": "theorem p1 : True := by sorry"},
        {"id": "p2", "difficulty": "easy",
         "statement": "theorem p2 : True := by sorry"},
    ]), encoding="utf-8")

    def fake_check(f, lean_dir, timeout=120):
        ok = f.name == "Baseline_p1.lean"  # only p1 solves
        return ok, ("" if ok else "unsolved goals")

    monkeypatch.setattr(lb, "check_file", fake_check)
    # Route the `from .loop import LEAN_DIR` inside main() to the temp dir so
    # temp .lean files stay out of the repo.
    monkeypatch.setattr("agent.loop.LEAN_DIR", tmp_path)
    out = tmp_path / "report.json"

    # First a resume-style run that only covers p2 (p2 fails).
    native = ["--tactic", "prover_finish"]
    assert lb.main(["--problems", str(probs), "--out", str(out), *native,
                    "--start", "2"]) == 0
    # Then run the whole set; p1 solves. p1 must survive the merge.
    assert lb.main(["--problems", str(probs), "--out", str(out), *native,
                    "--start", "1"]) == 0

    report = json.loads(out.read_text())
    assert report["total"] == 2
    assert report["solved"] == 1
    assert {s["id"] for s in report["solved_ids"]} == {"p1"}
    assert {s["id"] for s in report["unsolved_ids"]} == {"p2"}
    # tiers recomputed across ALL problems, not the latest slice
    assert report["tiers"]["trivial"] == {"solved": 1, "total": 1}
    assert report["tiers"]["easy"] == {"solved": 0, "total": 1}


@pytest.fixture
def two_problems(tmp_path: Path) -> Path:
    path = tmp_path / "problems.json"
    path.write_text(json.dumps([
        {"id": "p1", "difficulty": "easy", "statement": "theorem p1 : True := by sorry"},
        {"id": "p2", "difficulty": "easy", "statement": "theorem p2 : 1 = 2 := by sorry"}]), encoding="utf-8")
    return path


def test_automation_is_what_prove_does_without_a_model(tmp_path, monkeypatch, two_problems, scripted_audit) -> None:
    asked = []

    def prove(statement, **options):
        asked.append(options["max_steps"])
        proof = f"{HEADER}theorem p1 : True := by\n  trivial\n" if "p1" in statement else ""
        return Result(statement=statement, proved=bool(proof), steps=0, seconds=0, proof=proof,
                      check=scripted_audit(statement, proof) if proof else None,
                      refutation=None if proof else {"values": [], "proof": "by decide"})

    monkeypatch.setattr(lb, "prove", prove)
    out = tmp_path / "report.json"
    assert lb.main(["--problems", str(two_problems), "--out", str(out)]) == 0
    report = json.loads(out.read_text())
    assert asked == [0, 0]
    assert (report["tactic"], report["solved"]) == ("automation", 1)
    assert report["solved_ids"][0]["tactic"] == "  trivial"          # the proof itself, for the training corpus
    assert report["unsolved_ids"][0]["outcome"] == "unresolved"
    assert "false:" not in report["unsolved_ids"][0]["output"] and report["refuted"] == 0


def test_results_that_fail_the_audit_do_not_count(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(lb, "check_file", lambda *a, **k: (True, ""))
    monkeypatch.setattr(lb, "audit_file", lambda *a, **k: SimpleNamespace(ok=False, reason="uses Lean.ofReduceBool"))
    report = lb.run_baseline([lb.Problem("b", "easy", "theorem b : True := by sorry")], tmp_path, tmp_path)
    assert report["solved"] == 0
    assert "ofReduceBool" in report["unsolved_ids"][0]["output"]


@pytest.mark.parametrize(("prior", "word"), [
    ({"tactic": "automation", "solved_ids": [{"id": "elsewhere", "proved": True}], "unsolved_ids": []}, "other problems"),
    ({"tactic": "prover_finish", "solved_ids": [], "unsolved_ids": []}, "results of prover_finish"),
])
def test_other_results_are_not_mixed_in(tmp_path, capsys, two_problems, prior, word) -> None:
    out = tmp_path / "report.json"
    out.write_text(json.dumps(prior))
    assert lb.main(["--problems", str(two_problems), "--out", str(out)]) == 1
    assert word in capsys.readouterr().err
    assert json.loads(out.read_text()) == prior


def test_an_interrupted_run_is_kept_and_continued(tmp_path, monkeypatch, two_problems, scripted_audit) -> None:
    two_problems.write_text(two_problems.read_text().replace("1 = 2", "True"))
    asked = []

    def prove(statement, **_):
        asked.append(statement.split()[1])
        if asked == ["p1", "p2"]:
            raise KeyboardInterrupt
        proof = HEADER + lb._signature(statement) + "\n  trivial\n"
        return Result(statement=statement, proved=True, steps=0, seconds=0, proof=proof,
                      check=scripted_audit(statement, proof))

    monkeypatch.setattr(lb, "prove", prove)
    out, short = tmp_path / "report.json", tmp_path / "short.json"
    with pytest.raises(KeyboardInterrupt):
        lb.main(["--problems", str(two_problems), "--out", str(out)])
    assert [e["id"] for e in json.loads(out.read_text())["solved_ids"]] == ["p1"]
    args = _build_parser().parse_args(["lean-baseline", "--problems", str(two_problems), "--out", str(out), "--resume", "--results", str(short)])
    prior = out.read_bytes()
    assert not json.loads(prior)["complete"]
    for change in ({"id": "p2"}, {"statement": "theorem p1 : False"}, {"proof": "different"},
                   {"check": None}, {"tokens": 50}, {"verified": False}):
        edited = json.loads(prior)
        edited["solved_ids"][0].update(change)
        out.write_text(json.dumps(edited))
        assert args.fn(args) == 1
        assert json.loads(out.read_text()) == edited and not short.exists()
    out.write_bytes(prior)
    with monkeypatch.context() as m:
        m.setattr(lb.validate, "validate_text", lambda *a, **k: SimpleNamespace(ok=False))
        assert args.fn(args) == 1 and out.read_bytes() == prior
    assert args.fn(args) == 0
    assert asked == ["p1", "p2", "p2"] and json.loads(out.read_text())["solved"] == 2
    # What the website reads: `prover bench --results` writes the same.
    shown = json.loads(short.read_text())
    assert (shown["model"], shown["solver"], shown["max_steps"]) == ("Lean automation, no model", "automation", 0)
    assert shown["complete"] and shown["settings"]["max_steps"] == 0
    assert [r["verification"] for r in shown["results"]] == ["validated", "lean"]
    assert all(r["outcome"] == "verified" and r["check"]["replayed"] for r in shown["results"])
    assert shown["results"][0]["proof"].endswith("theorem p1 : True := by\n  trivial\n")


def test_parallel_ids_with_the_same_filename_are_isolated(tmp_path, monkeypatch, scripted_audit):
    from threading import Barrier

    original = {"one/a": "theorem a : True", "one?a": "theorem b : True"}
    barrier = Barrier(2)
    paths = set()

    def run(file, *_args, **_kwargs):
        paths.add(file)
        barrier.wait(timeout=5)
        return True, ""

    monkeypatch.setattr(lb, "check_file", run)
    report = lb.run_baseline([lb.Problem(k, "easy", v) for k, v in original.items()], tmp_path, tmp_path, parallel=2)
    assert len(paths) == 2 and len({file.name for file in paths}) == 1
    assert report["solved"] == 2 and all(not file.exists() for file in paths)
    assert all(original[r["id"]] in r["proof"] for r in report["solved_ids"])


def test_missing_lake_is_not_a_score_and_resume_checks_inputs(tmp_path, monkeypatch, two_problems, capsys):
    out = tmp_path / "report.json"
    args = ["--problems", str(two_problems), "--out", str(out), "--tactic", "prover_finish"]
    monkeypatch.setattr(lb, "check_file", lambda *a, **k: (False, "(failed to launch: missing lake)"))
    assert lb.main(args) == 2
    unchanged = out.read_bytes()
    blocked = json.loads(unchanged)
    assert not blocked["complete"] and blocked["status"] == "incomplete"
    assert (blocked["attempted"], blocked["unjudged"], blocked["unresolved"], blocked["model_calls"]) == (2, 2, 0, 0)
    output = capsys.readouterr()
    assert "No aggregate score" in output.out and "unavailable" in output.err
    assert lb.main([*args, "--resume", "--parallel", "2"]) == 1
    assert lb.main([*args, "--results", str(out)]) == 1
    assert lb.main([*args, "--results", str(two_problems)]) == 1
    assert lb.main([*args, "--start", "0"]) == 1
    two_problems.write_bytes(two_problems.read_bytes() + b" ")
    assert lb.main([*args, "--resume"]) == 1 and out.read_bytes() == unchanged
