"""The helper process that keeps Lean open between requests (agent/leantool.py)."""

from __future__ import annotations

import errno
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import lean, leantool
from agent.fill import Session
from tests.lean_project import make_project, needs_lean


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    root = make_project(tmp_path_factory.mktemp("tool") / "demo")
    yield leantool.open_project(root / "X.lean")
    leantool.close_helpers()


@needs_lean
def test_one_process_answers_many_requests(project) -> None:
    def scan(text: str) -> dict:
        with project.workdir() as workdir:
            return Session(project, dict(leantool.PLAIN_SETUP), workdir, "x").scan(text, tactics=["omega"])

    def solved(text: str) -> list[bool]:
        return [bool(s["attempts"]) for s in scan(text)["sorries"]]

    assert solved("theorem a (n : Nat) : n < n + 1 := by sorry\n") == [True]
    first = leantool._idle[-1]
    # Nothing of one request is left over in the next: `a` can be stated again.
    assert solved("theorem a (n : Nat) : n < n + 2 := by sorry\ntheorem b (n : Nat) : n < 1 := by sorry\n") == [True, False]
    assert leantool._idle[-1] is first and first.requests == 2

    # Other imports need a process of their own.
    assert solved("import Demo.Basic\ntheorem c (n : Nat) : Demo.twice n = n + n := by unfold Demo.twice; sorry\n") == [True]
    assert first not in leantool._idle and first.process.poll() is not None

    # A crash costs time, not the answer.
    leantool._idle[-1].process.kill()
    leantool._idle[-1].process.wait()
    assert solved("theorem a (n : Nat) : n < n + 1 := by sorry\n") == [True]

    helper = leantool._borrow(project, leantool._tool_dir(project))
    leantool._give_back(helper, True)
    leantool.close_helpers()
    assert helper.process.poll() is not None and not leantool._idle


@needs_lean
@pytest.mark.parametrize("text", [
    "theorem a : := 1\n\ntheorem b : 1 = 1 := rfl\n",                              # and nothing about `:= 1`
    "theorem a : 1 = 1 := by\n  simp [\n\n#check 1\ntheorem b : 1 = 2 := by\n  rfl\n",
    "/-- A comment for nothing. -/\n\ntheorem a (n : Nat : n = n := rfl\nthorem b : True := trivial\n#eval 1 +\n",
    "section A\ntheorem a : 1 = 2 := by\n  exact foo\nend B\n/- not closed",
])
def test_messages_are_those_of_lean(project, text) -> None:
    with project.workdir() as workdir:
        file = workdir / "Broken.lean"
        file.write_text(text, encoding="utf-8")
        _, out, _ = project.run(["--json", str(file)], 120)
        found = Session(project, dict(leantool.PLAIN_SETUP), workdir, file.name).scan(text)["messages"]
    # Lean writes `information` where we write `info`.
    expected = [(m["severity"].removesuffix("rmation"), m["pos"]["line"], m["data"].strip())
                for m in map(json.loads, out.splitlines())]
    assert any(severity == "error" for severity, _, _ in expected)
    assert [(m["severity"], m["line"], m["text"].strip()) for m in found] == expected


@needs_lean
@pytest.mark.parametrize("helpers", [True, False])
def test_answer_that_takes_too_long(project, monkeypatch, helpers) -> None:
    monkeypatch.setattr(lean, "_patience", 1.0)
    if not helpers:
        monkeypatch.setattr(leantool, "_borrow", lambda *_: None)
    with project.workdir() as workdir, pytest.raises(leantool.LeanTimeout, match="within 1 s"):
        session = Session(project, dict(leantool.PLAIN_SETUP), workdir, "x", timeout=1)
        session.scan("theorem a : True := by\n  repeat (have := trivial)\n")


@needs_lean
def test_a_tactic_that_crashes_lean_is_left_out(project) -> None:
    crash = "run_tac (IO.Process.exit 3 : IO Unit)"
    text = ("import Lean\ntheorem a (n : Nat) : n = n + 1 := by sorry\n"
            "theorem b (n : Nat) : n < n + 1 := by sorry\n")
    with project.workdir() as workdir:
        session = Session(project, dict(leantool.PLAIN_SETUP), workdir, "x", timeout=100)
        first, second = session.scan(text, scripts=[[0, [crash]]], tactics=["simp", "omega"])["sorries"]
        # What else was running at that moment can be left out too.
        assert crash not in first["times"] and not first["attempts"]
        assert second["attempts"][0]["ok"]
        with pytest.raises(leantool.LeanCrash):          # nothing to leave out
            session.scan(f"import Lean\nexample : True := by {crash}\n")


def test_what_was_running_is_read_from_the_log(tmp_path) -> None:
    log = tmp_path / "log"
    log.write_text('["start",0,"simp"]\n["start",0,"omega"]\n["end",0,"simp"]\n["start",1,"rfl"]\n["sta')
    assert leantool.unfinished(str(log)) == [(0, "omega"), (1, "rfl")]
    assert leantool.unfinished(None) == leantool.unfinished(str(tmp_path / "none")) == []


class FakeHelper:
    """A helper without a process behind it."""

    def __init__(self, project, home) -> None:
        self.key, self.requests, self.closed = (project.root, home), 0, False
        self.process = SimpleNamespace(pid=0)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def helpers(monkeypatch):
    """Borrow and give back without Lean; yields (borrow, memory left in GB)."""
    monkeypatch.delenv("PROVER_LEAN_SERVER", raising=False)
    monkeypatch.setattr(leantool, "_Helper", FakeHelper)
    left = [100.0]
    monkeypatch.setattr(leantool, "_memory_left", lambda: left[0])
    leantool.close_helpers()
    yield (lambda name="a": leantool._borrow(leantool.Project(Path(name), {}, "lean"), Path("home"))), left
    leantool.close_helpers()


def test_as_many_helpers_as_the_limit_allows(helpers) -> None:
    borrow, _ = helpers
    opened = [borrow() for _ in range(leantool.MAX_HELPERS)]
    assert len(set(map(id, opened))) == leantool.MAX_HELPERS


def test_work_waits_for_a_helper_when_memory_is_short(helpers) -> None:
    borrow, left = helpers
    left[0] = 1.0
    first = borrow()                  # one is always allowed
    got = []
    waiting = threading.Thread(target=lambda: got.append(borrow()), daemon=True)
    waiting.start()
    waiting.join(0.2)
    assert waiting.is_alive() and not got
    leantool._give_back(first, True)
    waiting.join(5)
    assert got == [first], "the same helper answers the next request"

    leantool._give_back(first, True)
    other = borrow("b")               # another project: its helper takes the place
    assert other is not first and first.closed

    waiting = threading.Thread(target=lambda: got.append(borrow("b")), daemon=True)
    waiting.start()
    leantool._give_back(other, False)  # it crashed: the next request starts a new one
    waiting.join(5)
    assert other.closed and got[-1] not in (first, other)


def test_a_helper_that_took_much_memory_is_not_used_again(monkeypatch) -> None:
    class Helper:
        requests, process, closed = 1, SimpleNamespace(pid=1), False

        def close(self) -> None:
            self.closed = True

    large, small = Helper(), Helper()
    size = {"RssAnon": leantool.MAX_MEMORY + 1}
    monkeypatch.setattr(leantool, "_gigabytes", lambda _file, field: size[field])
    leantool._give_back(large, True)
    assert large.closed and large not in leantool._idle
    size["RssAnon"] = leantool.HELPER_MEMORY
    leantool._give_back(small, True)
    assert not small.closed and small in leantool._idle
    leantool._idle.remove(small)


def test_memory_left_counts_what_helpers_will_still_need(monkeypatch) -> None:
    monkeypatch.setattr(leantool, "_idle", [])
    monkeypatch.setattr(leantool, "_busy", set())
    monkeypatch.setattr(leantool, "_gigabytes", lambda file, field: {"MemAvailable": 10.0, "RssAnon": 2.0}[field])
    assert leantool._memory_left() == 10.0
    monkeypatch.setattr(leantool, "_idle", [SimpleNamespace(process=SimpleNamespace(pid=1))])
    assert leantool._memory_left() == pytest.approx(10.0 - (leantool.HELPER_MEMORY - 2.0))


@needs_lean
def test_a_missing_import_is_explained(project) -> None:
    with project.workdir() as workdir:
        session = Session(project, dict(leantool.PLAIN_SETUP), workdir, "x")
        for name in ("Nowhere.Basic", "Demo.Nowhere"):
            (message,) = session.scan(f"import {name}\ntheorem a : True := by sorry\n")["messages"]
            assert "is imported but not built: run `lake build` in" in message["text"] and "search path" not in message["text"]
        source = workdir / "Import.lean"
        source.write_text("import Demo.Nowhere\n")
        (error,) = leantool.compile_file(project, source, dict(leantool.PLAIN_SETUP), "Import", workdir, 120).errors()
        assert error["text"].startswith("`Demo.Nowhere` is imported but not built")


def test_idle_helpers_end_when_memory_is_short(monkeypatch) -> None:
    closed = []

    class Helper:
        def close(self) -> None:
            closed.append(self)

    idle, busy = Helper(), Helper()
    monkeypatch.setattr(leantool, "_idle", [idle])
    monkeypatch.setattr(leantool, "_busy", {busy})
    for left, expected in ((leantool.HELPER_MEMORY + 1, []), (1.0, [idle])):
        monkeypatch.setattr(leantool, "_memory_left", lambda left=left: left)
        leantool.make_room()
        assert closed == expected
    assert leantool._idle == [] and leantool._busy == {busy}


@pytest.mark.parametrize(("load", "longer"), [(0.5, 1.0), (16.0, 2.0), (400.0, 3.0)])
def test_limits_follow_the_load_of_the_machine(monkeypatch, load, longer) -> None:
    monkeypatch.setattr(leantool.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(leantool.os, "getloadavg", lambda: (load, 0.0, 0.0))
    assert leantool.busy() == longer
    with lean.patient(10):                  # a benchmark has more time
        assert leantool.busy() == min(10, max(1, load / 8))
    assert leantool.busy() == longer


def test_invalidate_after_failed_build_retires_only_project_helpers(helpers, monkeypatch, tmp_path):
    from agent import operations

    borrow, _ = helpers
    (tmp_path / "lakefile.toml").touch()
    idle, busy = borrow(tmp_path), borrow(tmp_path)
    leantool._give_back(idle, True)
    other = borrow(tmp_path / "other")
    monkeypatch.setattr(lean, "run_group", lambda *args: (-1, "", "(process group killed: timeout after 1s)"))
    result = operations.handle("build_project", {"path": str(tmp_path)}, None, None, tmp_path)
    assert result["status"] == "timeout" and not result["ok"]
    assert idle.closed and not busy.closed and not other.closed
    leantool._give_back(busy, True)
    assert busy.closed and busy not in leantool._idle
    leantool._give_back(other, True)
    assert borrow(tmp_path / "other") is other


@needs_lean
def test_cold_warm_and_rebuilt_imports_agree(tmp_path, monkeypatch):
    from agent import sdk
    from agent.permissions import PermissionStore

    root = make_project(tmp_path / "demo")
    module = root / "Demo/Basic.lean"
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("PROVER_PERMISSION_MODE", raising=False)
    args = {"path": "."}
    assert "denied" in sdk.call("build_project", args, workspace=root)["error"]
    store = PermissionStore()
    store.add_rule("build_project", str(root), True)
    store.save()

    def solved():
        project = leantool.open_project(module)
        with project.workdir() as workdir:
            text = "import Demo.Basic\ntheorem two : Demo.twice 1 = 2 := by sorry\n"
            report = Session(project, dict(leantool.PLAIN_SETUP), workdir, "x").scan(text, tactics=["rfl"])
            return any(a["ok"] for a in report["sorries"][0]["attempts"])

    try:
        assert solved() and solved()
        module.write_text("def Demo.twice (n : Nat) : Nat := n + n + 1\n")
        result = sdk.call("build_project", args, workspace=root)
        assert result["ok"] and result["result"]["ok"], result
        assert not solved() and not solved()
    finally:
        leantool.invalidate_project(root)

@pytest.mark.parametrize("error", [errno.EROFS, errno.EACCES, errno.ENOSPC])
def test_readonly_helper_cache(monkeypatch, tmp_path, error):
    project = leantool.Project(tmp_path, {}, "/lean")
    cache = tmp_path / "user-cache"

    def compile_tool(_, path):
        if path.parent == cache:
            raise OSError(error, "user cache unavailable")
        return path

    monkeypatch.setattr(leantool, "strict_sandbox", lambda: False)
    monkeypatch.setattr(leantool, "_cache_dir", lambda: cache)
    monkeypatch.setattr(leantool, "_compile_tool", compile_tool)
    if error == errno.ENOSPC:
        with pytest.raises(OSError, match="user cache unavailable"):
            leantool._tool_dir(project)
    else:
        assert leantool._tool_dir(project).parent == tmp_path / ".lake/prover"


def test_transient_build_never_reuses_project_helpers(helpers):
    borrow, _ = helpers
    ordinary = borrow()
    leantool._give_back(ordinary, True)
    staged = leantool.Project(Path("a"), {}, "lean", transient=True)
    assert leantool._borrow(staged, Path("home")) is None
    assert borrow() is ordinary
    leantool._give_back(ordinary, True)
