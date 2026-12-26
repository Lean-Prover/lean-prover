"""Session versions and warnings use the actual event stream, with scripted Lean and model replies."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent import events, llm, prover_loop, session_export
from agent.session import read_session
from agent.tui_render import render_event

STATEMENT = "theorem identity (n : Nat) : n = n := by sorry"


@pytest.fixture
def recorded(monkeypatch, tmp_path):
    root = tmp_path / "private-project"
    root.mkdir()
    monkeypatch.setenv("PROVER_LEAN_DIR", str(root))
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("PROVER_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("PROVER_SKIP_AXIOM_AUDIT", "1")
    monkeypatch.setenv("PROVER_AUTOMATION", "0")
    monkeypatch.setenv("PROVER_RETRIEVE", "0")
    monkeypatch.setenv("PROVER_MODEL", "scripted")
    for key in ("PROVER_PROVIDER", "PROVER_NO_SESSIONS", "PROVER_NO_MODEL", "ELAN_TOOLCHAIN"):
        monkeypatch.delenv(key, raising=False)
    (root / "lakefile.toml").write_text('name = "private-project"')
    (root / "lake-manifest.json").write_text('{"private-url":"secret"}')
    (root / "lean-toolchain").write_text("leanprover/lean4:v4.33.0")

    def check(path, _root):
        return ("rfl" in path.read_text(), "goals remain")

    monkeypatch.setattr(prover_loop.lean, "check_file", check)
    monkeypatch.setattr(llm, "chat", lambda *_a, **_k: llm.LLMResponse("```lean\n  rfl\n```"))
    result = _prove()
    assert result.proved and result.session_path
    path = Path(result.session_path)
    return root, path


def _prove(statement=STATEMENT, **options):
    return prover_loop.prove(statement, max_steps=1, verbose=False, goal_feedback=False,
                             skip_hammers=True, **options)


def _warnings(result):
    return [ev for ev in result.trace if ev["event"] == "resume_warning"]


def test_unchanged_resume_and_digests(recorded):
    root, path = recorded
    start = read_session(path)[0]
    assert start["statement_sha256"] == hashlib.sha256(STATEMENT.encode()).hexdigest()
    assert all(len(start[k]) == 64 for k in ("project_sha256", "toolchain_sha256"))
    assert not any(s in json.dumps(start) for s in (str(root), "private-url", "secret"))
    (root / "lakefile.toml").touch()
    result = _prove(f"  {STATEMENT}\n", resume_from=path.stem)
    assert result.proved and not _warnings(result)
    assert next(e for e in result.trace if e["event"] == "resume")["seed_turns"] == 1


@pytest.mark.parametrize(("filename", "changed"), [
    ("lake-manifest.json", "project"), ("lakefile.lean", "project"),
    ("lakefile.toml", "project"), ("lean-toolchain", "toolchain"),
])
def test_resume_warns_for_modified_build_inputs(recorded, filename, changed):
    root, path = recorded
    (root / filename).write_text("secret replacement")
    result = _prove(resume_from=path.stem, branch_at=1)
    warning, = _warnings(result)
    assert warning["changed"] == [changed]
    assert warning["session_id"] == path.stem
    assert "secret" not in json.dumps(warning)
    assert [r["event"] for r in result.trace][:3] == ["start", "resume_warning", "resume"]
    assert result.proved


def test_warning_survives_exports_and_replay(recorded, tmp_path, monkeypatch):
    root, path = recorded
    (root / "lakefile.toml").unlink()
    monkeypatch.setenv("ELAN_TOOLCHAIN", "alternate-toolchain")
    result = _prove(STATEMENT.replace("identity", "renamed"), resume_from=path.stem)
    warning, = _warnings(result)
    assert warning["changed"] == ["statement", "project", "toolchain"]
    assert "Resume warning" in events.format(warning)
    records = read_session(Path(result.session_path))
    assert warning in records
    for suffix in ("html", "md"):
        out = session_export.export_session(records, tmp_path / f"export.{suffix}").read_text()
        assert "Resume warning" in out and "toolchain" in out and "alternate-toolchain" not in out
    log = Mock()
    render_event(warning, "t", log, Mock(), Mock(), Mock())
    assert "Resume warning" in log.write.call_args.args[0].plain


def test_old_sessions_use_available_statement_and_ignore_missing_versions(recorded):
    root, path = recorded
    records = read_session(path)
    records[0] = {"event": "start", "statement": STATEMENT}
    path.write_text("\n".join(map(json.dumps, records)))
    (root / "lean-toolchain").unlink()
    assert not _warnings(_prove(resume_from=path.stem))
    updated = STATEMENT.replace("identity", "different")
    warning, = _warnings(_prove(updated, resume_from=path.stem))
    assert warning["changed"] == ["statement"]
    assert not _warnings(_prove(updated, resume_from=path.stem, branch_at=0))
