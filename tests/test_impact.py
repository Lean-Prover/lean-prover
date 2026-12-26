"""Review a proposal in the last successful local Lake build."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from agent import impact, leantool, queue_review, review, sdk
from agent.operations import digest
from tests.lean_project import make_project, needs_lean


@pytest.fixture
def built(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / ".cfg"))
    (tmp_path / "lakefile.toml").touch()
    project = leantool.Project(tmp_path, {}, "/test/lean")
    for name, imports in [("One", []), ("Two", ["One"]), ("Three", ["Two"]), ("Other", [])]:
        (tmp_path / f"{name}.lean").write_text(f"theorem {name} : True := by trivial")
        folder = tmp_path / ".lake/build/lib/lean"
        folder.mkdir(parents=True, exist_ok=True)
        path = impact._setup_path(project, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"name": name, "importArts": {k: [[str(folder / f"{k}.olean")]] for k in imports}}))
        (folder / f"{name}.olean").touch()
    return project


def test_only_compiled_reverse_imports(built):
    graph = impact.load(built, set())
    one = graph.files["One"]
    assert {p.stem for p in graph.affected({one})} == {"One", "Two", "Three"}
    assert set(graph.affected({graph.files["Three"]})) == {graph.files["Three"]}
    with pytest.raises(ValueError, match="last successful"):
        graph.affected({one, built.root / "Unbuilt.lean"})
    with pytest.raises(ValueError, match="cancelled"):
        impact.load(built, set(), lambda: True)
    parent = graph.files["Two"]
    os.utime(parent, (2_000_000_000, 2_000_000_000))
    with pytest.raises(ValueError, match="changed"):
        impact.load(built, {one})
    assert impact.load(built, {parent}).revision != graph.revision


def test_invalid_or_incomplete_metadata(built):
    setup = impact._setup_path(built, "Two")
    setup.write_text('{"name":"Wrong","importArts":{}}')
    with pytest.raises(ValueError, match="invalid Lake"):
        impact.load(built, set())
    setup.unlink()
    with pytest.raises(ValueError, match="incomplete Lake"):
        impact.load(built, set())


def test_recheck_approval_and_access_before_write(built, monkeypatch):
    path = built.root / "One.lean"
    original = path.read_text()
    candidate = {"path": "One.lean", "base_sha256": digest(original), "source": original + "\n"}
    data = queue_review.candidate_tasks(candidate)
    entries = queue_review._entries(data)
    batch = queue_review.Review(entries, built, {"receipt": queue_review._state(built, entries)},
                                build_revision=impact.fingerprint(built))
    impact._setup_path(built, "Three").write_text("{}")
    with pytest.raises(ValueError, match="build changed"):
        batch.apply()
    assert path.read_text() == original
    monkeypatch.setattr(queue_review.mcp, "_read_denied", lambda *_: True)
    with pytest.raises(ValueError, match="denied"):
        queue_review._entries(data)


def test_repair_uses_only_user_inputs_and_never_saved_verdict(tmp_path):
    path = tmp_path / "repair.json"
    raw = {"path": "Demo.lean", "source": "irrelevant", "base_sha256": "abc", "repair_declaration": "demo"}
    path.write_text(json.dumps({"result": {**raw, "check": {"ok": True}, "written": True}}))
    assert review.load(str(path)) == raw
    path.write_text(json.dumps({"result": {**raw, "dependents": True, "files": [], "ok": True}}))
    assert review.load(str(path)) == {**raw, "dependents": True}
    path.write_text(json.dumps({**raw, "repair_declaration": []}))
    with pytest.raises(ValueError, match="theorem name"):
        review.load(str(path))


@needs_lean
def test_dependency_conflict_and_broken_source_repair(tmp_path, monkeypatch):
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "cfg"))
    project = make_project(tmp_path / "demo")
    path = project / "Demo/Basic.lean"
    local = "theorem localResult (a : Nat) : 0 + a = a := by\n  simp\n"
    path.write_text(local)
    (project / "Demo.lean").write_text("import Demo.Basic\ntheorem downstream : 0 + 2 = 2 := localResult 2\n")
    subprocess.run(["lake", "build"], cwd=project, check=True, capture_output=True, timeout=300)
    snapshot = sdk.Snapshot.open("Demo/Basic.lean", workspace=project)
    reply = snapshot.branch(local + "theorem downstream : True := by trivial\n").review(dependents=True)
    assert reply["ok"] and not reply["result"]["ok"]
    assert "downstream" in reply["result"]["error"]
    assert Path(reply["result"]["failed_path"]) == project / "Demo.lean"
    assert path.read_text() == local
    broken = local.replace("simp", "exact missing")
    path.write_text(broken)
    snap = sdk.Snapshot.open("Demo/Basic.lean", workspace=project)
    forged = snap.branch("theorem localResult : True := by trivial\n").review(repair_declaration="localResult")
    assert forged["ok"] and not forged["result"]["ok"]
    assert any(f["kind"] == "statement" for f in forged["result"]["check"]["findings"])
    reply = snap.branch(local).review(dependents=True, repair_declaration="localResult")
    assert reply["ok"] and reply["result"]["ok"], reply
    files = reply["result"]["files"]
    assert [f["module"] for f in files] == ["Demo.Basic", "Demo"]
    assert all(f["check"]["replayed"] for f in files)
    assert files[-1]["dependent"] and not files[-1]["diff"]
    assert path.read_text() == broken
