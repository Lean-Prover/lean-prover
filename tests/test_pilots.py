"""Checks of the local classifier and the restricted integer contract translator."""

from __future__ import annotations

import argparse
import json

import pytest

from agent import pilots


def _run(*args: str):
    parser = argparse.ArgumentParser()
    pilots.add_commands(parser.add_subparsers())
    parsed = parser.parse_args(args)
    return parsed.fn(parsed)


def _corpus(tmp_path):
    corpus = tmp_path / "data.jsonl"
    records = [
        ("theorem t1 (x : Nat) : x + 0 = x", "rfl"),
        ("theorem t2 (a b : Nat) : a + b = b + a", "omega"),
        ("theorem t3 (x : Int) : 0 + x = x", "simp"),
        ("theorem t4 (x : Int) : x - x = 0", "simp"),
        ("theorem t5 (x : Nat) : x * 1 = x", "simp"),
        ("theorem duplicate (y : ℕ) : y+0=y", "simp"),
        ("theorem reject (a : Int) : a = a", "sorry"),
        ("theorem reject (x : Nat) : x = x\n#eval 1", "rfl"),
    ]
    corpus.write_text("".join(json.dumps({"statement": s, "tactic": t}) + "\n" for s, t in records))
    return corpus


def test_ranker_rechecks_deduplicates_and_holds_out(monkeypatch, tmp_path, capsys):
    def checked(code):
        assert code.count("example ") == 5
        assert "sorry" not in code and "#eval" not in code
        return True, ""

    monkeypatch.setattr(pilots, "_check", checked)
    out = tmp_path / "model.json"
    assert _run("tactic-ranker", "train", str(_corpus(tmp_path)), "--out", str(out)) == 0
    metrics = json.loads(capsys.readouterr().out)
    assert (metrics["train"], metrics["held_out"], metrics["skipped"]) == (4, 1, 3)
    assert sum(json.loads(out.read_text())["counts"].values()) == 4
    assert _run("tactic-ranker", "suggest", str(out), "theorem t (z : Nat) : z + 1 = 1 + z") == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["status"] == "suggestions" and set(answer["tactics"]) <= {"rfl", "simp", "omega"}


def test_ranker_requires_lean_and_preserves_existing_files(monkeypatch, tmp_path):
    monkeypatch.setattr(pilots, "_check", lambda code: (False, "verification unavailable"))
    out = tmp_path / "model.json"
    assert _run("tactic-ranker", "train", str(_corpus(tmp_path)), "--out", str(out)) == 1
    assert not out.exists()
    out.write_text("untouched")
    assert _run("tactic-ranker", "train", str(_corpus(tmp_path)), "--out", str(out)) == 2
    assert out.read_text() == "untouched"


@pytest.mark.parametrize("source,spec", [
    ("def f(x:int)->int: return x//2", "x"),
    ("def f(x:int)->int: return x", "__import__('os')"),
    ("def f(x:int)->int: return True", "1"),
    ("def f(x:int)->int: return x", "other"),
    ("def f(x:int)->int: return x\nf(0)", "x"),
    ("@print\ndef f(x:int)->int: return x", "x"),
    ("def f(x:int)->int: return f(x)", "x"),
    ("def f(x:int)->int: return x if x else 1", "x"),
    ("def f(x): return x", "x"),
])
def test_contract_rejects_unsupported_syntax(source, spec, monkeypatch):
    monkeypatch.setattr(pilots, "_check", lambda _: pytest.fail("unsupported syntax reached Lean"))
    with pytest.raises(ValueError):
        pilots._verify(source, spec)


def test_contract_requires_a_proof_for_success_and_counterexample(monkeypatch):
    source = "def calc(x:int, y:int)->int: return -(x-y)"
    monkeypatch.setattr(pilots, "_check", lambda _: (False, "Lean failed"))
    for expr in ("y-x", "x-y"):
        assert pilots._verify(source, expr)["status"] == "unverified"
    monkeypatch.setattr(pilots, "_check", lambda _: (True, ""))
    valid = pilots._verify(source, "y-x")
    assert valid["status"] == "verified translation" and "ring" in valid["lean"]
    invalid = pilots._verify(source, "x-y")
    assert invalid["status"] == "counterexample" and "≠" in invalid["lean"]
    assert invalid["actual"] != invalid["expected"] and not invalid["ok"]


def test_local_assignment_translation_and_counterexample(monkeypatch):
    monkeypatch.setattr(pilots, "_check", lambda _: (True, ""))
    source = "def diff(x:int, y:int)->int:\n    a = x+y\n    b = x-y\n    return a*b"
    result = pilots._verify(source, "x*x-y*y")
    assert result["ok"] and "let v3 : Int := (v0 - v1)" in result["lean"]
    bad = pilots._verify(source, "x*x+y*y")
    assert bad["status"] == "counterexample" and bad["inputs"]["y"] != 0
    for statement in ("x = x+1", "a = z", "a, b = x,y", "a = abs(x)", "a = x\n    a = y"):
        with pytest.raises(ValueError):
            pilots._verify(f"def f(x:int, y:int)->int:\n    {statement}\n    return a", "x")
    with pytest.raises(ValueError):
        pilots._verify(source, "a*b")


def test_ranker_serves_multiple_requests_and_guards_holdout(tmp_path, monkeypatch, capsys):
    import io
    from types import SimpleNamespace

    from agent import search_eval

    monkeypatch.setattr(pilots, "_check", lambda _: (True, ""))
    out = tmp_path / "ranker.json"
    pilots._train(_corpus(tmp_path), out)
    ranker = json.loads(out.read_text())
    assert len(ranker["train_sha256"]) == 4
    request = '{"statement":"theorem test (x : Nat) : x + 22 = 22 + x"}'
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{request}\n[]\n{request}\n"))
    assert _run("tactic-ranker", "serve", str(out)) == 0
    a, b, c = map(json.loads, capsys.readouterr().out.splitlines())
    assert a == c and not a["verified"] and not b["ok"]
    gap = SimpleNamespace(goals=["x : ℕ\n⊢ x + 22 = 22 + x"], line=2)
    plans = search_eval._ranked([gap], ranker, 2)
    assert plans["ranked"][0] == a["tactics"][:2] and len(plans["frequency"][0]) == 2
    ranker["train_sha256"].append(search_eval.digest(pilots._goal(json.loads(request)["statement"])))
    with pytest.raises(ValueError, match="overlap"):
        search_eval._ranked([gap], ranker, 2)


def test_integer_constants_in_local_bindings_do_not_default_to_nat(monkeypatch):
    monkeypatch.setattr(pilots, "_check", lambda _: (True, ""))
    result = pilots._verify("def f(x:int)->int:\n    a = 1-2\n    return a+x", "x-1")
    assert "let v1 : Int := (1 - 2)" in result["lean"] and result["ok"]
    repeated = "\n".join(f"    a{i+1} = a{i} * a{i} * a{i}" for i in range(6)).replace("a0", "x")
    with pytest.raises(ValueError, match="expanded expression"):
        pilots._verify(f"def f(x:int)->int:\n{repeated}\n    return a6", "x")
