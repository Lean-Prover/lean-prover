"""A human reviews a concrete source passage and one Lean theorem before proof search."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from agent import alignment, formalize, lean, llm, research
from agent.cli.parser import cli
from agent.operations import digest

PASSAGE = r"For every $n \\in \\mathbb{N}$ with $n < 3$, we have $n < 5$."
DECL = "theorem small (n : ℕ) (h : n < 3) : n < 5 := by\n  sorry"


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("PROVER_OFFLINE", "1")
    monkeypatch.setenv("PROVER_NO_MODEL", "1")
    monkeypatch.setattr(llm, "chat", lambda *_a, **_k: pytest.fail("unexpected model call"))
    monkeypatch.setattr(lean, "compile_only", lambda *_a, **_k: pytest.fail("unexpected Lean execution"))


def run(*args):
    with pytest.raises(SystemExit) as exc:
        cli(["formalize", *args])
    return exc.value.code


def test_breakdown_of_nested_binders_and_implications():
    report = alignment.review("""theorem Chain.combine
      {α : Type} [inst : PartialOrder α] (f : (Nat → Nat) → α)
      (x y z : α) (h : x ≤ y) : y ≤ z → ∀ (u v : α), (u ≤ v → u ≤ z) → x ≤ z := by sorry""")
    assert report["declaration"] == "Chain.combine"
    assert [b["kind"] for b in report["binders"]] == [
        "implicit", "instance", "explicit", "explicit", "explicit", "explicit"]
    assert report["binders"][2]["type"] == "(Nat → Nat) → α"
    assert report["binders"][-1] == {"origin": "forall", "kind": "explicit", "type": "α", "names": ["u", "v"]}
    assert report["premises"] == ["h : x ≤ y", "y ≤ z", "(u ≤ v → u ≤ z)"]
    assert report["conclusion"] == "x ≤ z" and report["proved"] is False
    assert report["compiled"] is None and report["review_required"]


def test_quantifiers_comments_and_scope():
    stmt = """lemma covered (s : Set Nat) : ∀ n ∈ s, ∀ m : Fin (n + 1), -- a premise →
      n < 2 -> ∃ k : Nat, k = n → m.val ≤ k := sorry"""
    result = alignment.review(stmt)
    assert result["binders"][-1]["type"] == "Fin (n + 1)"
    assert result["premises"] == ["n ∈ s", "n < 2"]
    assert result["conclusion"] == "∃ k : Nat, k = n → m.val ≤ k"
    assert alignment.review("theorem t (P : Prop) (h : P) : P")["premises"] == ["h : P"]


def test_plain_review_and_save_require_review_digest(capsys):
    Path("draft.lean").write_text(DECL)
    assert run(PASSAGE, "--review", "draft.lean") == 0
    summary = capsys.readouterr().out
    assert PASSAGE in summary and "h : n < 3" in summary and "Text review only" in summary
    assert run(PASSAGE, "--review", "draft.lean", "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["statement_sha256"] == digest(DECL)
    assert report["review_sha256"] != digest(DECL)
    save = ("--review", "draft.lean", "--save-project", "private.json")
    assert run(PASSAGE, *save) == 2
    assert run(PASSAGE, *save, "--confirm", digest(DECL)) == 2
    assert run("different passage", *save, "--confirm", report["review_sha256"]) == 2
    assert run(PASSAGE, "--save-project", "private.json", "--confirm", report["review_sha256"]) == 2
    assert not Path("private.json").exists()
    capsys.readouterr()
    assert run(PASSAGE, *save, "--confirm", report["review_sha256"], "--json") == 0
    assert json.loads(capsys.readouterr().out)["review_required"] is False
    assert run(PASSAGE, *save, "--confirm", report["review_sha256"]) == 2
    if os.name != "nt":
        assert Path("private.json").stat().st_mode & 0o077 == 0
    task, = research.tasks_for(Path("private.json"))
    assert task["statement"] == DECL and task["statement_sha256"] == digest(DECL)
    assert task["passage"] == PASSAGE and task["status"] == "ready" and task["split"] == "private"
    assert "hint" not in task
    changed = json.loads(Path("private.json").read_text())
    changed["tasks"][0]["statement"] = DECL.replace("n < 3", "n < 7")
    Path("private.json").write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="reviewed statement changed"):
        research.tasks_for(Path("private.json"))


def test_agent_result_is_recomputed_and_untrusted_claims_are_ignored(monkeypatch, capsys):
    obj = {"original": PASSAGE, "statement": DECL, "statement_sha256": digest(DECL),
           "compiled": True, "proved": True, "premises": [], "warning": "check assumptions"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"result": {"structuredContent": obj}})))
    assert run("--review", "-", "--json") == 0
    review = json.loads(capsys.readouterr().out)
    assert review["premises"] == ["h : n < 3"] and not review["proved"] and review["compiled"] is None
    assert review["warning"] == "check assumptions"
    for change in ({"statement": DECL.replace("3", "4")}, {"warning": ""}, {"original": "rewritten"}):
        Path("record.json").write_text(json.dumps({**review, **change}))
        assert run("--review", "record.json") == 2


def test_generated_review_roundtrips(monkeypatch, capsys):
    def fake(text, max_attempts, model_name):
        assert text == PASSAGE and model_name == "my-alias"
        return formalize.FormalizeResult(DECL, True, 1, 0.1, warning="check n", history=[{"content": "private"}])

    monkeypatch.setattr(formalize, "formalize", fake)
    assert run(PASSAGE, "--model", "my-alias", "--json") == 0
    draft = json.loads(capsys.readouterr().out)
    assert draft["compiled"] is True and draft["proved"] is False and "private" not in str(draft)
    Path("proposal.json").write_text(json.dumps(draft))
    assert run("--review", "proposal.json", "--save-project", "plan.json", "--confirm", draft["review_sha256"]) == 0
    assert "Saved private task" in capsys.readouterr().out


@pytest.mark.parametrize("unsafe", [
    "#eval dangerous", DECL + "\n#eval IO.println 1", DECL + "\ntheorem second : True",
    "theorem x : (by run_tac pure (); exact 1) = 1", "theorem t (x : Nat] : x = x",
    "theorem x : True := by trivial", "theorem x : True\naxiom injected : False",
    "theorem x : True\u202e", "theorem t : ∀ n : Nat", "not a declaration",
])
def test_rejects_unsupported_or_misleading_input(unsafe):
    with pytest.raises(ValueError):
        alignment.review(unsafe)


def test_no_clobber_through_symlink():
    Path("draft.lean").write_text(DECL)
    pin = alignment.review(DECL)["review_sha256"]
    Path("existing.json").write_text("untouched")
    Path("link.json").symlink_to("existing.json")
    assert run("--review", "draft.lean", "--save-project", "link.json", "--confirm", pin) == 2
    assert Path("existing.json").read_text() == "untouched"


def test_review_handles_a_single_fenced_draft_and_flags_failed_compilation(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(f"```lean\n{DECL}\n```"))
    assert alignment.read_review("-", PASSAGE)["statement"] == DECL
    Path("failed.json").write_text(json.dumps({"statement": DECL, "compiled": False}))
    assert "failed compilation" in alignment.read_review("failed.json", None)["warning"]
    assert run(PASSAGE, "--review", "") == 2
