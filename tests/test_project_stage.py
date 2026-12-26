"""A checked upstream candidate should be available before the human applies it."""
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent import leantool, project_stage, research
from agent.cli.parser import _build_parser
from tests.lean_project import make_project, needs_lean


def test_build_edges_pin_downstream_tasks_and_reject_cycles():
    stage = object.__new__(project_stage.ProjectStage)
    stage.names = {"A": "producer", "B": "consumer"}
    stage.imports = {"producer": [], "consumer": ["A"]}
    tasks = [{"id": key, "depends_on": []} for key in ["consumer", "producer"]]
    stage.order(tasks)
    research._revisions(tasks)
    producer, consumer = tasks
    assert producer["id"] == "producer" and consumer["depends_on"] == ["producer"]
    rev = consumer["revision"]
    producer["path_sha256"] = "changed"
    research._revisions(tasks)
    assert consumer["revision"] != rev
    producer["depends_on"] = ["consumer"]
    with pytest.raises(ValueError, match="conflict"):
        stage.order(tasks)


def test_staged_context_is_file_and_worker_local(tmp_path):
    path = tmp_path / "Sample.lean"
    project = leantool.Project(tmp_path, {}, "/lean", transient=True)
    with (pytest.raises(RuntimeError, match="stop"),
          leantool.worker_setup(path, project, {"name": "Sample"})):
        assert leantool.open_project(path) is project
        assert leantool.file_setup(project, path)["name"] == "Sample"
        assert leantool._borrow(project, tmp_path) is None
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(leantool._worker_setup.get).result() is None
        raise RuntimeError("stop")
    assert leantool._worker_setup.get() is None


@needs_lean
def test_worker_imports_verified_proof_without_modifying_build(tmp_path, monkeypatch, capsys):
    root = make_project(tmp_path / "stage")
    monkeypatch.chdir(root)
    first = Path("Demo/Basic.lean")
    first.write_text("theorem baseFact (n : Nat) : 0 + n = n := by sorry\n")
    second = Path("Demo/Use.lean")
    second.write_text("import Demo.Basic\ntheorem useFact (n : Nat) : 0 + n = n := baseFact n\n")
    Path("Demo.lean").write_text("import Demo.Use\n")
    subprocess.run(["lake", "build"], check=True, capture_output=True, timeout=300)
    artifact = Path(".lake/build/lib/lean/Demo/Basic.olean")
    original = [path.read_bytes() for path in (first, second, artifact)]
    # Deliberately omit the edge and put the consumer first.
    Path("tasks.json").write_text(json.dumps({"tasks": [
        {"id": "second", "path": str(second)}, {"id": "first", "path": str(first)}]}))
    args = _build_parser().parse_args(["project", "tasks.json", "--workers", "2", "--fill", "--check-merged",
                                       "--max-model-calls", "0", "--offline", "--no-model"])
    assert research.command(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["complete"] and report["model_calls"] == 0 and not report["merged"]["written"]
    source, consumer = report["tasks"]
    assert consumer["id"] == "second" and consumer["depends_on"] == ["first"]
    assert consumer["staged_imports"] == {"Demo.Basic": source["module_source_sha256"]}
    assert consumer["check"]["replayed"]
    assert len(report["merged"]["files"]) == 3 and all(f["check"]["replayed"] for f in report["merged"]["files"])
    assert [path.read_bytes() for path in (first, second, artifact)] == original
    assert not list(Path(".lake/prover").glob("run-*"))
