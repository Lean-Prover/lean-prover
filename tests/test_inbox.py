"""A local agent can reply exactly once, without trusting proof claims or editing the file."""
import io
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent import inbox
from agent.cli.parser import _build_parser

TURN = "3" * 32
PATCH = {"path": "T.lean", "base_sha256": "b" * 64, "source": "theorem t : True := by trivial"}


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "conversation"
    folder.mkdir()
    (folder / "session.json").write_text('{"schema_version":"1","kind":"lean-prover-inbox"}')
    (tmp_path / "T.lean").write_text("theorem t : True := by sorry")
    brief = {"task": "one", "path": "T.lean", "base_sha256": PATCH["base_sha256"], "local_check": {"stdin": {}}}
    question = {"schema_version": "1", "turn": TURN, "brief": brief, "question": "What closes this?"}
    (folder / f"question-{TURN}.json").write_text(json.dumps(question))
    return folder


def run(capsys, *argv, expected=0):
    args = _build_parser().parse_args(list(argv))
    assert args.fn(args) == expected
    return json.loads(capsys.readouterr().out)


def test_agent_instructions_describe_optional_inbox(capsys):
    args = _build_parser().parse_args(["connect", "instructions"])
    assert args.fn(args) == 0
    output = capsys.readouterr().out
    assert "prover inbox DIR" in output and "prover reply DIR TURN" in output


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
