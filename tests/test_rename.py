"""Project rename edits only references to the selected theorem."""
import argparse
import json
import subprocess
from types import SimpleNamespace

import pytest

from agent import mcp, refactor, rename
from tests.lean_project import make_project, needs_lean

REQUEST = {"action": "rename_project", "path": "Demo/Basic.lean",
           "declaration": "Calc.leftSide", "new_name": "zeroPlus"}


def test_utf16_ranges_and_exact_identity(tmp_path):
    index = tmp_path / "Use.ilean"
    key = json.dumps({"c": {"m": "Demo.Basic", "n": "Calc.old"}})
    uses = [[0, 3, 0, 11, "f"], [0, 3, 0, 11, "f"], [0, 12, 0, 15, "f"]]
    data = {"version": 5, "module": "Use", "references": {key: {"definition": None, "usages": uses}}}
    index.write_text(json.dumps(data))
    assert not rename._ranges(index, "Use", "Other", "Calc.old")
    ranges = rename._ranges(index, "Use", "Demo.Basic", "Calc.old")
    assert refactor.rename_edits("𝕟 Calc.old old\r\n", ranges, "old", "fresh") == "𝕟 Calc.fresh fresh\r\n"
    with pytest.raises(ValueError, match="reference text"):
        refactor.rename_edits("𝕟 Calc.old bad\r\n", ranges, "old", "fresh")
    with pytest.raises(ValueError, match="reference text"):
        refactor.rename_edits("𝕟 Calcxold old\r\n", ranges, "old", "fresh")
    with pytest.raises(ValueError, match="unsupported"):
        rename._ranges(index, "Different", "Demo.Basic", "Calc.old")
    index.write_text(json.dumps({**data, "version": 6}))
    with pytest.raises(ValueError, match="unsupported"):
        rename._ranges(index, "Use", "Demo.Basic", "Calc.old")


@pytest.mark.parametrize("new", ["", "_", "leftSide", "Other.x", "bad\nname"])
def test_requires_new_identifier(tmp_path, new):
    with pytest.raises(ValueError, match="simple identifier"):
        rename.prepare({**REQUEST, "new_name": new}, tmp_path)


def test_agent_cannot_supply_edits_or_approve(tmp_path):
    for extra in ({"apply": "1"}, {"source": "theorem t : True := sorry"}):
        result, failed = mcp._call_tool("refactor", {**REQUEST, **extra}, workspace=tmp_path)
        assert failed and "error" in result


def test_wrong_revision_never_applies(monkeypatch, capsys):
    pending = SimpleNamespace(result={"revision": "other"}, apply=lambda: pytest.fail("unexpected write"))
    monkeypatch.setattr(rename, "prepare", lambda *_: pending)
    assert rename.command(argparse.Namespace(**REQUEST, json=True, apply="old")) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["written"] and "revision" in result["error"]


@pytest.fixture
def demo(tmp_path, monkeypatch):
    root = make_project(tmp_path / "demo")
    monkeypatch.chdir(root)
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    (root / REQUEST["path"]).write_text(
        "namespace Calc\ntheorem leftSide (n : Nat) : 0 + n = n := by simp\n"
        "theorem copy (n : Nat) : 0 + n = n := leftSide n\nend Calc\n")
    (root / "Demo/Second.lean").write_text(
        "import Demo.Basic\nopen Calc\n-- Calc.leftSide\n"
        "theorem both (𝕟 : Nat) : 0 + 𝕟 = 𝕟 ∧ 0 + 𝕟 = 𝕟 := ⟨Calc.leftSide 𝕟, leftSide 𝕟⟩\n"
        "theorem localUse (leftSide : True) : True := leftSide\n"
        "theorem caller (fresh : ∀ n : Nat, 0 + n = n) : 0 + 1 = 1 := leftSide 1\n")
    (root / "Demo/Bridge.lean").write_text("import Demo.Second\n")
    (root / "Demo.lean").write_text("import Demo.Bridge\ntheorem last : 0 + 2 = 2 := Calc.leftSide 2\n")
    subprocess.run(["lake", "build"], check=True, capture_output=True, timeout=300)
    return root


@needs_lean
def test_agent_preview_then_human_apply(demo, capsys):
    original = (demo / REQUEST["path"]).read_bytes()
    result, failed = mcp._call_tool("refactor", REQUEST, workspace=demo)
    assert not failed and result["ok"] and not result["written"], result
    assert (demo / REQUEST["path"]).read_bytes() == original
    assert "source" not in result
    assert len(result["files"]) == 4
    assert all(f["check"]["replayed"] for f in result["files"])
    assert [f["module"] for f in result["files"] if not f["diff"]] == ["Demo.Bridge"]
    assert rename.command(argparse.Namespace(**REQUEST, apply=result["revision"], json=True)) == 0
    assert json.loads(capsys.readouterr().out)["written"]
    text = (demo / "Demo/Second.lean").read_text()
    assert "⟨Calc.zeroPlus 𝕟, zeroPlus 𝕟⟩" in text
    assert "-- Calc.leftSide" in text and "(leftSide : True) : True := leftSide" in text
    assert "Calc.zeroPlus 2" in (demo / "Demo.lean").read_text()
    assert "zeroPlus n" in (demo / REQUEST["path"]).read_text()
    with pytest.raises(ValueError, match="last build"):
        rename.prepare(REQUEST, demo)
    subprocess.run(["lake", "build"], check=True, capture_output=True, timeout=300)


@needs_lean
def test_detects_capture_even_when_lean_accepts_proof(demo):
    with pytest.raises(ValueError, match="changed reference resolution in Demo.Second"):
        rename.prepare({**REQUEST, "new_name": "fresh"}, demo)
    assert "leftSide 1" in (demo / "Demo/Second.lean").read_text()


@needs_lean
def test_rejects_collision_and_denied_importer(demo, monkeypatch):
    with pytest.raises(ValueError, match="already exists"):
        rename.prepare({**REQUEST, "new_name": "copy"}, demo)
    monkeypatch.setattr(mcp, "_acl_denies", lambda tool, args, _: tool == "check_file" and "Second" in args["path"])
    with pytest.raises(ValueError, match="permission denied"):
        rename.prepare(REQUEST, demo)
