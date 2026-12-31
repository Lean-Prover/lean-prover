"""A local agent can reply exactly once, without trusting proof claims or editing the file."""
import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent import inbox
from agent.cli.parser import _build_parser, _run_options
from tests.lean_project import make_project, needs_lean

TURN = "3" * 32
PATCH = {"path": "T.lean", "base_sha256": "b" * 64, "source": "theorem t : True := by trivial"}


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "conversation"
    folder.mkdir()
    (folder / "session.json").write_text('{"schema_version":"1","kind":"lean-prover-inbox"}')
    (tmp_path / "T.lean").write_text("theorem t : True := by sorry")
    brief = {"task": "one", "line": 1, "path": "T.lean", "base_sha256": PATCH["base_sha256"], "local_check": {"stdin": {}}}
    question = {"schema_version": "1", "turn": TURN, "brief": brief, "question": "What closes this?"}
    (folder / f"question-{TURN}.json").write_text(json.dumps(question))
    return folder


def run(capsys, *argv, expected=0):
    args = _build_parser().parse_args(list(argv))
    with _run_options(args):
        assert args.fn(args) == expected
    return json.loads(capsys.readouterr().out)


def test_agent_instructions_describe_optional_inbox(capsys):
    args = _build_parser().parse_args(["connect", "instructions"])
    assert args.fn(args) == 0
    output = capsys.readouterr().out
    assert "prover inbox DIR" in output and "prover reply DIR TURN" in output and "--search beam" in output


def test_cli_proposal_and_history(folder, monkeypatch, capsys):
    assert run(capsys, "inbox", str(folder))["turn"] == TURN
    candidate = {**PATCH, "path": str(folder.parent / "T.lean"), "ok": True, "diff": "fake"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"result": {"structuredContent": candidate}})))
    result = run(capsys, "reply", str(folder), TURN, "--message", "Try trivial.", "--candidate", "-")
    assert result["attached"] and not result["verified"]
    assert run(capsys, "inbox", str(folder)) == {"pending": False}
    previous = run(capsys, "inbox", str(folder), "--turn", TURN)
    assert previous["answer"] == {"turn": TURN, "message": "Try trivial.", "candidate": PATCH}
    assert "already" in run(capsys, "reply", str(folder), TURN, "--message", "again", expected=1)["error"]
    assert (folder.parent / "T.lean").read_text().endswith("sorry")


def test_refuse_bad_input_and_symlinks(folder, capsys):
    path = folder / f"question-{TURN}.json"
    path.unlink()
    path.symlink_to(folder.parent / "T.lean")
    for args in [[], ["--turn", "../T.lean"], ["--wait", "-1"], ["--wait", "301"]]:
        assert not run(capsys, "inbox", str(folder), *args, expected=1)["ok"]
    assert not run(capsys, "reply", str(folder), TURN, "--message", "hello", expected=1)["ok"]


def test_reject_mismatched_and_already_written_proposals(folder):
    name = folder / "candidate.json"
    for change in [{"path": "Else.lean"}, {"base_sha256": "wrong"}, {"written": True},
                   {"write": True}, {"dependents": True}, {"repair_declaration": "t"},
                   {"source": "x\0"}, {"source": "x" * 524289}]:
        name.write_text(json.dumps({**PATCH, **change}))
        with pytest.raises(ValueError):
            inbox._reply(folder, TURN, "test", str(name))
    assert not (folder / f"answer-{TURN}.json").exists()


def test_only_one_concurrent_answer_wins(folder):
    def submit(i):
        try:
            inbox._reply(folder, TURN, str(i), None)
            return i
        except ValueError as exc:
            assert "already" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        winners = [n for n in pool.map(submit, range(12)) if n is not None]
    assert len(winners) == 1
    assert inbox._inbox(folder, TURN, 0)["answer"]["message"] == str(winners[0])


def test_search_needs_replay_and_ignores_inbox_tactics(folder, capsys, monkeypatch, scripted_report):
    import os

    from agent import sdk

    path = folder / f"question-{TURN}.json"
    data = json.loads(path.read_bytes())
    data["brief"].update(proofs=["untrusted"], local_check={"command": "do not execute"}, write=True)
    path.write_text(json.dumps(data))
    calls = []
    replay = False

    def call(name, args, *, workspace, cancelled):
        assert os.getenv("PROVER_NO_MODEL") == os.getenv("PROVER_OFFLINE") == "1"
        assert workspace == folder.parent and not cancelled()
        calls.append(name)
        if name == "try_proofs":
            assert args == {"path": "T.lean", "line": 1, "search": "beam", "attempts": 4,
                            "base_sha256": PATCH["base_sha256"], "proofs": ["trivial"]}
            return {"ok": True, "result": {**PATCH, "attempts_used": 1, "termination": "closed", "written": False}}
        assert args == PATCH and name == "review_patch"
        proposal = hashlib.sha256(PATCH["source"].encode()).hexdigest()
        report = scripted_report(proposal, PATCH["base_sha256"]).as_dict()
        report["replayed"] = replay
        return {"ok": True, "result": {**PATCH, "ok": True, "written": False, "sha256": proposal,
                                      "check": report}}

    monkeypatch.setattr(sdk, "call", call)
    params = ["reply", str(folder), TURN, "--search", "beam", "--attempts", "4", "--seed", "trivial"]
    assert not run(capsys, *params, expected=1)["verified"]
    assert run(capsys, "inbox", str(folder))["pending"]
    replay = True
    result = run(capsys, *params)
    assert result["verified"] and result["check"]["replayed"]
    assert run(capsys, "inbox", str(folder), "--turn", TURN)["answer"]["candidate"] == PATCH
    assert not run(capsys, *params, expected=1)["ok"]
    assert calls == ["try_proofs", "review_patch"] * 2


def test_search_refuses_stale_source_and_escapes(folder, capsys):
    params = ["reply", str(folder), TURN, "--search", "sketch"]
    assert "changed" in run(capsys, *params, expected=1)["error"]
    path = folder / f"question-{TURN}.json"
    data = json.loads(path.read_bytes())
    for target in ("../T.lean", "/other/T.lean", "linked.lean"):
        if target == "linked.lean":
            (folder.parent / target).symlink_to(folder.parent / "T.lean")
        data["brief"]["path"] = target
        path.write_text(json.dumps(data))
        assert not run(capsys, *params, expected=1)["ok"]
    assert run(capsys, "inbox", str(folder))["pending"]


@needs_lean
def test_local_search_only_posts_after_whole_file_replay(folder, capsys, monkeypatch):
    root = make_project(folder.parent / "project")
    monkeypatch.chdir(root)
    target = root / "Demo" / "Gap.lean"
    original = "theorem chain (P Q R : Prop) (f : P → Q) (g : Q → R) (h : P) : R := by\n  sorry\n"
    target.write_text(original)
    question = folder / f"question-{TURN}.json"
    data = json.loads(question.read_bytes())
    data["brief"].update(path="Demo/Gap.lean", line=2, base_sha256=hashlib.sha256(target.read_bytes()).hexdigest())
    question.write_text(json.dumps(data))
    args = ["reply", str(folder), TURN, "--search", "beam", "--seed", "apply g"]
    limited = run(capsys, *args, "--attempts", "1", expected=1)
    assert limited["termination"] == "attempt_limit" and not limited["attached"]
    assert run(capsys, "inbox", str(folder))["pending"]
    result = run(capsys, *args)
    assert result["verified"] and result["check"]["replayed"]
    answer = run(capsys, "inbox", str(folder), "--turn", TURN)["answer"]
    assert set(answer["candidate"]) == {"source", "path", "base_sha256"}
    assert hashlib.sha256(answer["candidate"]["source"].encode()).hexdigest() == result["sha256"]
    assert target.read_text() == original
