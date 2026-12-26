"""Check formatter output and the human approval handoff."""

import argparse
import json

import pytest

from agent import mcp, refactor, review
from agent.cli.integrations import format_file
from tests.lean_project import make_project, needs_lean

SOURCE = """-- preserve heading 𝕟
namespace Calc
  /-- Increment. -/
  def    inc (n:Nat):Nat:=n+1
  def   greeting : String:="a  b -- text"
  -- keep the comment between declarations
  theorem   exampleOne (𝕟:Nat): inc 𝕟 = 𝕟+1 := by
     -- keep this proof comment
     rfl
  theorem    twice (n :Nat): 0+n=n ∧ n+0=n:=by
    constructor
    · exact Nat.zero_add n
    · rfl
end Calc
"""


@pytest.mark.parametrize("width", [True, 1, 39, 161, 101.5])
def test_invalid_width_is_rejected_before_loading_lean(width):
    args = {"action": "format", "path": "Test.lean", "width": width}
    response, failed = mcp._call_tool("refactor", args)
    assert failed and "width" in response["error"]


def test_format_rejects_unrelated_options_and_mixed_newlines():
    with pytest.raises(ValueError, match="unexpected arguments"):
        refactor._format(None, None, None, SOURCE, {"proof": "simp"}, {})
    with pytest.raises(ValueError, match="consistent"):
        refactor._format(None, None, None, SOURCE.replace("\n", "\r\n", 1), {}, {})


@pytest.mark.parametrize(("changed", "check", "expected"), [(False, True, 0), (True, True, 1), (True, False, 0)])
def test_cli_check_mode(monkeypatch, capsys, changed, check, expected):
    args = argparse.Namespace(path="Example.lean", width=72, declaration="Calc.inc", check=check, json=True)

    def run(tool, request):
        assert tool == "refactor"
        assert request == {"action": "format", "path": args.path, "declaration": args.declaration, "width": 72}
        return {"ok": True, "written": False, "diff": "diff" if changed else ""}, False

    monkeypatch.setattr(mcp, "_call_tool", run)
    assert format_file(args) == expected
    assert json.loads(capsys.readouterr().out)["written"] is False


def test_cli_failure_is_not_a_candidate(tmp_path, capsys):
    args = argparse.Namespace(path=str(tmp_path / "missing.lean"), width=100, declaration=None, json=True, check=True)
    assert format_file(args) == 2
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and "source" not in result and not result["written"]


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    return make_project(tmp_path_factory.mktemp("format"))


@needs_lean
def test_verified_preview_and_review(project, monkeypatch, capsys):
    monkeypatch.chdir(project)
    path = project / "Demo/Unicode.lean"
    path.write_bytes(SOURCE.encode())
    cli = argparse.Namespace(path="Demo/Unicode.lean", width=54, declaration=None, json=True, check=True)
    code = format_file(cli)
    data = capsys.readouterr().out
    result = json.loads(data)
    assert code == 1 and result["ok"] and result["check"]["replayed"], result
    assert not result["written"] and path.read_bytes() == SOURCE.encode()
    assert result["width"] == 54 and result["declarations"] == 4 and result["changed_lines"]
    formatted = result["source"]
    assert formatted.startswith("-- preserve heading 𝕟\nnamespace Calc\n  /-- Increment. -/")
    assert "def inc (n : Nat) : Nat :=" in formatted and "n + 1" in formatted
    assert '"a  b -- text"' in formatted and "theorem exampleOne (𝕟 : Nat)" in formatted
    assert formatted.count("-- keep this proof comment") == 1
    assert formatted.count("-- keep the comment between declarations") == 1
    proposal = project / "patch.json"
    proposal.write_text(data)
    assert review.command(argparse.Namespace(patch=str(proposal), apply=True, json=True)) == 0
    assert json.loads(capsys.readouterr().out)["written"]
    assert path.read_text() == formatted
    assert format_file(cli) == 0
    clean = json.loads(capsys.readouterr().out)
    assert clean["diff"] == "" and clean["changed_lines"] == []


@needs_lean
def test_selection_crlf_and_ambiguity(project):
    path = project / "Demo/Selection.lean"
    original = ("namespace A\ntheorem   same : True:=trivial\nend A\n"
                "namespace B\ntheorem   same : True:=trivial\nend B\n").replace("\n", "\r\n")
    path.write_bytes(original.encode())
    request = {"action": "format", "path": str(path), "declaration": "same"}
    ambiguous = refactor.handle(path, request)
    assert not ambiguous["ok"] and "one declaration" in ambiguous["error"]
    formatted = refactor.handle(path, {**request, "declaration": "A.same"})
    assert formatted["ok"], formatted
    assert formatted["source"] == original.replace("theorem   same : True:=trivial", "theorem same : True :=\r\n  trivial", 1)
    assert formatted["changed_lines"] == [2] and formatted["declarations"] == 1
    assert path.read_bytes() == original.encode()


@needs_lean
def test_formatting_cannot_certify_gaps(project):
    path = project / "Demo/Gap.lean"
    path.write_text("theorem   gap : False := by sorry\n")
    result = refactor.handle(path, {"action": "format"})
    assert not result["ok"] and not result["written"]
    assert any(f["kind"] == "gap" for f in result["check"]["findings"])
