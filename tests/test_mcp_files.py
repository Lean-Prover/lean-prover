"""The MCP tools for Lean files, on real Lean, and how the server runs long calls."""

from __future__ import annotations

import io
import json
import threading
import time

import pytest

from agent import disprove, mcp, mcp_files, permissions
from agent.mcp_files import HANDLERS
from agent.prover_loop import Result
from tests.lean_project import make_project, needs_lean

SOURCE = """import Demo.Basic

theorem easy (n : Nat) : 0 + n = n := by
  sorry

theorem wrong (n : Nat) : n < 4 := by
  sorry

theorem hard (a b : Nat) (h : Demo.twice a = Demo.twice b) : b = a := by
  sorry
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    return make_project(tmp_path_factory.mktemp("mcp") / "demo")


@pytest.fixture
def file(project, monkeypatch):
    monkeypatch.setenv("PROVER_LEAN_DIR", str(project))
    path = project / "Demo" / "Work.lean"
    path.write_text(SOURCE, encoding="utf-8")
    yield path
    path.unlink()


def call(name: str, **args) -> dict:
    said: list[str] = []
    answer = HANDLERS[name](args, said.append, lambda: False)
    json.dumps(answer)                      # has to go over the wire
    return {**answer, "said": said}


@needs_lean
def test_fill_gaps_reports_every_gap_and_writes_only_when_asked(file) -> None:
    answer = call("fill_gaps", path=str(file))
    easy, wrong, hard = answer["gaps"]
    assert (easy["status"], easy["line"]) == ("filled", 4)
    assert (wrong["status"], wrong["counterexample"]["values"]) == ("false", [["n", "4"]])
    assert hard["status"] in ("open", "filled")
    assert len(answer["said"]) == 3 and "line 7: false" in answer["said"]
    assert not answer["written"] and "-  sorry" in answer["diff"]
    assert file.read_text(encoding="utf-8") == SOURCE

    answer = call("fill_gaps", path=str(file), declaration="easy", write=True)
    assert answer["written"] and len(answer["gaps"]) == 1
    text = file.read_text(encoding="utf-8")
    assert text != SOURCE and text.count("sorry") == 2


@needs_lean
def test_try_proofs_explains_each_attempt(file) -> None:
    works, unknown, open_goal = call("try_proofs", path=str(file), line=10, proofs=[
        "simp only [Demo.twice] at h\nomega", "exact Nat.add_right_cancell h", "apply Eq.symm"])["results"]
    replacement = works.pop("replacement")
    assert replacement["start"] < replacement["stop"] and "omega" in replacement["text"]
    assert works == {"proof": "simp only [Demo.twice] at h\nomega", "works": True}
    assert not unknown["works"]
    assert "add_right_cancell" in unknown["error"] and "Nat.add_right_cancel" in unknown["hint"]
    assert not open_goal["works"] and "a = b" in open_goal["goals"][0]
    assert file.read_text(encoding="utf-8") == SOURCE
    with pytest.raises(ValueError, match="no `sorry` on line 1"):
        call("try_proofs", path=str(file), line=1, proofs=["simp"])


@needs_lean
def test_check_file_against_the_original(file) -> None:
    spec = file.with_name("Spec.lean")
    spec.write_text("theorem t (n : Nat) : 0 + n = n := by sorry\n", encoding="utf-8")
    file.write_text("theorem t (n : Nat) : 0 + n = n := by omega\n", encoding="utf-8")
    try:
        assert call("check_file", path=str(file), against=str(spec))["ok"]
        file.write_text("theorem t (n : Nat) : n + 0 = n := by omega\n", encoding="utf-8")
        assert not call("check_file", path=str(file), against=str(spec))["ok"]
    finally:
        spec.unlink()


@needs_lean
def test_project_status(project) -> None:
    answer = call("project_status", path=str(project))        # it has one definition and no theorem
    assert answer["ok"] and answer["root"] == str(project.resolve())
    assert (answer["theorems"], answer["gaps"], answer["changed"], answer["missing"]) == (0, [], [], [])


@needs_lean
def test_disprove_and_find_lemmas(file, monkeypatch) -> None:
    monkeypatch.setattr(disprove, "HEADER", "open Nat\n\n")
    assert call("disprove", statement="∀ n : Nat, n * n < 50")["verdict"] == "false"
    by_name = call("find_lemmas", path=str(file), query="Nat.succLeOfLt")
    assert not by_name["exists"]
    assert any(x.startswith("Nat.succ_le_of_lt ") for x in by_name["lemmas"])
    # A statement and a goal with its variables are read by Lean, so what they say counts.
    for query in ("(a b c : Nat) : a * (b + c) = a * b + a * c", "a b c : Nat\n⊢ a * (b + c) = a * b + a * c"):
        found = call("find_lemmas", path=str(file), query=query)["lemmas"]
        assert any(x.startswith(("Nat.mul_add ", "Nat.left_distrib ")) for x in found[:3]), found
    # Without the types only the words are left.
    assert call("find_lemmas", path=str(file), query="a * (b + c) = a * b + a * c", limit=20)["lemmas"]
    assert call("find_lemmas", path=str(file), query="Nat.succ_le_of_lt")["exists"]


def test_only_lean_files(tmp_path) -> None:
    (tmp_path / "secrets.txt").write_text("x")
    for bad in (str(tmp_path / "secrets.txt"), str(tmp_path / "missing.lean")):
        payload, failed = mcp._handle_tool("check_file", {"path": bad})
        assert failed and "not a Lean file" in payload["error"]


def test_a_deny_rule_for_edits_also_stops_fill_gaps(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(permissions, "ProverPaths", lambda: type("P", (), {"config_dir": tmp_path / "config"})())
    store = permissions.PermissionStore()
    store.mode = "yolo"
    store.add_rule("edit", "Locked.lean", allow=False)
    store.save()
    locked = tmp_path / "Locked.lean"
    locked.write_text("theorem t : True := by sorry\n")
    assert not mcp_files._may_write(locked)
    assert mcp_files._may_write(tmp_path / "Free.lean")
    payload, failed = mcp._handle_tool("fill_gaps", {"path": str(locked), "write": True})
    assert failed and "permissions" in payload["error"]


# ---- the server ----

class Client:
    """Talks to `mcp.serve` through pipes, so that calls can overlap."""

    def __init__(self, monkeypatch) -> None:
        self.lines: list[dict] = []
        self._ready = threading.Condition()
        self._input: list[str] = []
        self._closed = False
        monkeypatch.setattr(mcp.sys, "stdin", self)
        monkeypatch.setattr(mcp, "_write_message", self._written)
        self.thread = threading.Thread(target=mcp.serve, daemon=True)

    def readline(self, _limit: int = -1) -> str:
        with self._ready:
            self._ready.wait_for(lambda: self._input or self._closed, 20)
            return self._input.pop(0) if self._input else ""

    def _written(self, message: dict) -> None:
        with self._ready:
            self.lines.append(message)
            self._ready.notify_all()

    def send(self, **message) -> None:
        with self._ready:
            self._input.append(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            self._ready.notify_all()

    def wait(self, test) -> dict:
        with self._ready:
            assert self._ready.wait_for(lambda: any(map(test, self.lines)), 20), self.lines
            return next(filter(test, self.lines))

    def close(self) -> None:
        with self._ready:
            self._closed = True
            self._ready.notify_all()
        self.thread.join(20)
        assert not self.thread.is_alive()


@pytest.fixture
def client(monkeypatch):
    """A server whose `check_file` runs until it is told to stop."""
    def slow(args: dict, progress, stop) -> dict:
        progress("started")
        for _ in range(2000):
            if stop():
                return {"stopped": True}
            time.sleep(0.01)
        return {"stopped": False}

    monkeypatch.setitem(HANDLERS, "check_file", slow)
    monkeypatch.setattr(mcp, "_acl_denies", lambda *_: False)
    client = Client(monkeypatch)
    client.thread.start()
    yield client
    client.close()


def test_a_long_call_reports_progress_and_can_be_cancelled(client) -> None:
    client.send(id=7, method="tools/call", params={"name": "check_file", "arguments": {"path": "A.lean"},
                                                   "_meta": {"progressToken": "p1"}})
    note = client.wait(lambda m: m.get("method") == "notifications/progress")
    assert note["params"] == {"progressToken": "p1", "progress": 1, "message": "started"}
    client.send(id=8, method="ping")                     # answered while the call is running
    client.wait(lambda m: m.get("id") == 8)
    client.send(method="notifications/cancelled", params={"requestId": 7})
    client.close()
    assert not [m for m in client.lines if m.get("id") == 7]          # no answer after a cancel


def test_no_progress_without_a_token(client) -> None:
    client.send(id=1, method="tools/call", params={"name": "check_file", "arguments": {"path": "A.lean"}})
    client.send(id=2, method="ping")
    client.wait(lambda m: m.get("id") == 2)
    client.send(method="notifications/cancelled", params={"requestId": 1})
    client.close()
    assert [m for m in client.lines if m.get("method")] == []


def test_tools_that_prove(client, monkeypatch, scripted_audit) -> None:
    ran: list[tuple[str, str, int]] = []

    def prove(statement, *, problem_id, max_steps, on_event=None, **_):
        ran.append((statement, problem_id, max_steps))
        if on_event:
            on_event({"event": "hammer", "i": 1, "total": 1, "tactic": "omega", "ok": True, "t": 0})
        if "5" in statement:
            return Result(statement=statement, proved=False, steps=0, seconds=1.0,
                          refutation={"values": [["n", "5"]], "proof": "x", "lean": "example : ..."})
        from agent import lean

        proof = lean.split_signature(statement) + " omega"
        return Result(statement=statement, proved=True, steps=1, seconds=1.0, proof=proof,
                      check=scripted_audit(statement, proof))

    monkeypatch.setattr("agent.loop.prove", prove)

    def answer(number: int, tool: str, **arguments) -> dict:
        client.send(id=number, method="tools/call",
                    params={"name": tool, "arguments": arguments, "_meta": {"progressToken": f"p{number}"}})
        result = client.wait(lambda m: m.get("id") == number)["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    good = answer(1, "prove_theorem", statement="theorem le (n : Nat) : n ≤ n", max_steps="3", use_model=True)
    assert good["proved"] and good["proof"].endswith("by omega") and "counterexample" not in good
    assert ran == [("theorem le (n : Nat) : n ≤ n", "le", 3)]
    note = client.wait(lambda m: m.get("method") == "notifications/progress")["params"]
    assert note["progressToken"] == "p1" and "omega" in note["message"]
    false = answer(2, "prove_theorem", statement="theorem lt (n : Nat) : n < 5")
    assert false["outcome"] == "unresolved" and "refutation_check" not in false
    assert false["counterexample_scope"] == "goal" and not false["verified"]
    assert not false["proved"] and false["counterexample"] == {"values": [["n", "5"]], "lean": "example : ..."}

    ran.clear()
    score = answer(3, "benchmark_score", limit=2, max_steps=1)
    assert (score["score"], score["total"], len(ran)) == (2, 2, 2)
    assert not any(steps for _, _, steps in ran)
    assert not score["complete"] and score["unjudged"] == score["problems"] - 2
    assert (score["attempted"], score["remaining"]) == (2, score["problems"] - 2)
    assert score["status"] == "incomplete" and score["unresolved"] == 0
    assert score["model_calls"] == 0 and all(row["check"]["replayed"] for row in score["results"])
    listed = answer(4, "problems", difficulty="hard")["problems"]
    assert len(listed) == 28 and {p["difficulty"] for p in listed} == {"hard"}
    client.send(id=5, method="tools/list")
    offered = client.wait(lambda m: m.get("id") == 5)["result"]["tools"]
    assert {t["name"] for t in offered} == {t["name"] for t in mcp.TOOLS}
    assert {"proof_steps", "code_mode", "formalize", "review_patch"} <= {t["name"] for t in offered}


def test_benchmark_separates_open_unavailable_and_unattempted_tasks(client, monkeypatch) -> None:
    outcomes = iter(("", "unavailable", "timed_out"))

    def prove(statement, *, max_steps, **_):
        assert max_steps == 0
        reason = next(outcomes)
        return Result(statement=statement, proved=False, steps=0, seconds=0.0,
                      termination=reason, error=reason)

    monkeypatch.setattr("agent.loop.prove", prove)
    client.send(id=1, method="tools/call", params={"name": "benchmark_score", "arguments": {"limit": 3}})
    answer = client.wait(lambda msg: msg.get("id") == 1)["result"]
    assert not answer.get("isError"), answer
    data = json.loads(answer["content"][0]["text"])
    assert [row["outcome"] for row in data["results"]] == ["unresolved", "unavailable", "timed_out"]
    assert data["total"] == data["attempted"] == 3
    assert data["remaining"] == data["problems"] - 3
    assert data["unresolved"] == 1 and data["unjudged"] == data["remaining"] + 2
    assert data["status"] == "incomplete" and data["complete"] is False
    assert data["model_calls"] == data["score"] == data["refuted"] == data["total_tokens"] == 0
    exercises, failed = mcp._handle_tool("problems", {})
    assert not failed
    for row, task in zip(data["results"], exercises["problems"][:3], strict=True):
        assert {name: row[name] for name in ("id", "difficulty", "statement")} == task


def test_every_file_tool_is_offered_with_a_schema() -> None:
    offered = {tool["name"]: tool for tool in mcp.TOOLS}
    assert set(HANDLERS) <= set(offered)
    assert mcp._validate_args("try_proofs", {"path": "A.lean", "line": 3, "proofs": ["simp"]}) is None
    for bad in ({"proofs": []}, {"proofs": "simp"}, {"proofs": [1]}, {"proofs": ["simp"], "line": 0}):
        assert mcp._validate_args("try_proofs", {"path": "A.lean", "line": 3, **bad}) is not None


def test_stdin_that_closes_ends_the_server(monkeypatch) -> None:
    monkeypatch.setattr(mcp.sys, "stdin", io.StringIO(""))
    assert mcp.serve() == 0
