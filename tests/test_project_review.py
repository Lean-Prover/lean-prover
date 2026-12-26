from __future__ import annotations

import json
from pathlib import Path

import pytest
from textual.app import App
from textual.widgets import OptionList

from agent import fill, leantool, queue_review
from agent.operations import digest
from agent.tui.project import ProjectScreen, detail, prioritize
from agent.tui.screens import MessageScreen


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tasks = []
    (tmp_path / "lakefile.toml").touch()
    for name in ("first", "second"):
        file = tmp_path / (name + ".lean")
        text = f"theorem {name} : True := by sorry"
        file.write_text(text)
        candidate = {"path": str(file), "base_sha256": digest(text), "source": text.replace("sorry", "trivial")}
        tasks.append({"id": name, "path": file.name, "path_sha256": digest(text), "candidate": candidate,
                      "status": "verified", "check": {"ok": True}})
    return {"schema_version": "1", "tasks": tasks}


def test_batch_rejects_tampered_or_stale_inputs(data):
    assert all(e.changed for e in queue_review._entries(data))
    with pytest.raises(ValueError, match="duplicate"):
        queue_review._entries({"tasks": data["tasks"] * 2})
    data["tasks"][0]["candidate"]["source"] = '#eval IO.println "no"'
    with pytest.raises(ValueError, match="not permitted"):
        queue_review.verify(data)
    data["tasks"][0]["candidate"].pop("source")
    Path("first.lean").write_text("theorem first : False := by sorry")
    with pytest.raises(ValueError, match="changed"):
        queue_review.verify(data)


def test_batch_rechecks_unchanged_files_and_rolls_back(data, monkeypatch):
    entries = queue_review._entries(data)
    project = leantool.Project(Path.cwd(), {}, "/test/lean")
    batch = queue_review.Review(entries, project, {"receipt": queue_review._state(project, entries)})
    (project.root / "lean-toolchain").write_text("changed")
    with pytest.raises(ValueError, match="changed"):
        batch.apply()
    (project.root / "lean-toolchain").unlink()
    real_write = fill.write_file

    def write(path, text):
        if path.stem == "second":
            raise OSError("out of space")
        real_write(path, text)

    monkeypatch.setattr(fill, "write_file", write)
    with pytest.raises(OSError, match="out of space"):
        batch.apply()
    assert all(e.path.read_text() == e.original for e in entries)
    monkeypatch.setattr(fill, "write_file", real_write)
    batch.apply()
    assert all(e.path.read_text() == e.source for e in entries)
    with pytest.raises(ValueError, match="changed"):
        batch.apply()


def test_terminal_ranks_blockers(data):
    first, second = data["tasks"]
    first.update(status="error", error="broken")
    second.update(status="blocked", depends_on=["first"])
    assert prioritize([second, first])[0] == (first, 1)
    assert "broken" in detail(first)


@pytest.mark.anyio
async def test_terminal_queue_refreshes_and_opens_detail(data):
    path = Path("saved.json")
    path.write_text(json.dumps(data))
    app = App()
    async with app.run_test() as pilot:
        screen = ProjectScreen(path)
        await app.push_screen(screen)
        await pilot.pause()
        assert screen.query_one(OptionList).option_count == 2
        data["tasks"][1].update(status="error", error="failure")
        path.write_text(json.dumps(data))
        screen.reload_queue()
        assert screen.rows[0][0]["id"] == "second"
        await pilot.press("home", "enter")
        assert isinstance(app.screen, MessageScreen) and "failure" in app.screen._body
        await pilot.press("q", "q")


def test_checkpoint_change_invalidates_review(data):
    path = Path("state.json")
    path.write_text(json.dumps(data))
    prior = queue_review.load(path)
    data["tasks"][0]["status"] = "running"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="checkpoint changed"):
        queue_review.ensure_current(path, prior)
    with pytest.raises(ValueError, match="resume"):
        queue_review.verify(data)


def test_import_change_invalidates_batch(data):
    entries = queue_review._entries(data)
    project = leantool.Project(Path.cwd(), {}, "/test/lean")
    dep = Path("Other.lean").resolve()
    dep.write_text("def x := 1")
    arts = {"Other": [[str(project.root / ".lake/build/lib/lean/Other.olean")]]}
    imports = queue_review._local_imports(project, {"First": {"importArts": arts}}, {"First"})
    assert imports == (dep,)
    batch = queue_review.Review(entries, project, {"receipt": queue_review._state(project, entries, imports)}, imports)
    dep.write_text("def x := 2")
    with pytest.raises(ValueError, match="changed"):
        batch.apply()


@pytest.mark.anyio
async def test_terminal_can_include_built_dependents(data, monkeypatch):
    path = Path("jobs.json")
    path.write_text(json.dumps(data))
    called = []

    def check(tasks, *, dependents, stop, progress):
        called.append((tasks, dependents, stop()))
        progress("Checking importer")
        raise ValueError("importer failed")

    monkeypatch.setattr(queue_review, "verify", check)
    app = App()
    async with app.run_test() as pilot:
        screen = ProjectScreen(path)
        await app.push_screen(screen)
        await pilot.press("d")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert called == [(data, True, False)]
        assert isinstance(app.screen, MessageScreen) and "importer failed" in app.screen._body
