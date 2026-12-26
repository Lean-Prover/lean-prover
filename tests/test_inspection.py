"""Inspect isolated SDK branches through the actual tool dispatcher."""

from pathlib import Path

import pytest

from agent import lsp, mcp, sdk
from tests.lean_project import make_project, needs_lean

TEXT = """import Demo.Basic

theorem target (𝕜 : Nat) : 𝕜 = 𝕜 := by
  exact missing
"""


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("PROVER_PERMISSION_MODE", raising=False)
    monkeypatch.chdir(tmp_path)


def test_notification_version_and_incremental_batches(tmp_path, monkeypatch):
    with lsp.LeanLSP(tmp_path, tmp_path / "A.lean") as client:
        client._opened, client.version = True, 4
        sent = []
        monkeypatch.setattr(client, "_send", sent.append)

        def batch(version, message, **extra):
            return {"method": "textDocument/publishDiagnostics",
                    "params": {"uri": client.uri, "version": version, "diagnostics": [{"message": message}], **extra}}

        messages = iter([
            batch(3, "partial"), batch(2, "old"), batch(3, "wrong", uri="file:///different.lean"),
            batch(3, "current"), batch(3, "additional", isIncremental=True),
            {"method": "workspace/applyEdit", "id": 1}, {"id": 1, "result": {}},
        ])
        monkeypatch.setattr(client, "_read_msg", lambda: next(messages))
        version, diagnostics = client.diagnostics()
        assert sent[0]["method"] == "textDocument/waitForDiagnostics"
        assert sent[0]["params"] == {"uri": client.uri, "version": 3}
        assert sent[1]["error"]["code"] == -32601
        assert version == 3 and [d["message"] for d in diagnostics] == ["current", "additional"]
        diagnostics.clear()
        assert len(client.diagnostics()[1]) == 2


@pytest.fixture
def fake_server(monkeypatch):
    clients = []
    real = lsp.LeanLSP

    class Client(real):
        def __init__(self, *a):
            super().__init__(*a)
            clients.append(self)

        def _ensure_started(self):
            return True

        def _send(self, message):
            pass

        def _request(self, method, params, timeout=None):
            if method == "textDocument/waitForDiagnostics":
                self._diagnostics = [{"range": {"start": {"line": i}, "end": {"line": i}}} for i in (0, 3)]
                return {"result": {}}
            return {"result": {"method": method, "params": params}}

        def goals(self, line, character):
            return self.source

    monkeypatch.setattr(lsp, "LeanLSP", Client)
    Path("T.lean").write_text(TEXT)
    return clients


def test_private_clients_and_branch_switches(fake_server):
    snap = sdk.Snapshot.open("T.lean")
    with snap.session() as a, snap.session() as b:
        branch = a.branch(TEXT.replace("missing", "rfl"))
        first = a.inspect(4, 3)["result"]
        second = branch.inspect(4, 3)["result"]
        assert first["diagnostic_count"] == 2 and len(first["diagnostics"]) == 1
        assert first["result"] == TEXT and second["result"] == branch.source
        assert second["document_version"] == 2
        assert b.inspect(4, 3)["result"]["document_version"] == 1
        assert branch.inspect(4, 3)["result"]["document_version"] == 2
        assert a.inspect(4, 3)["result"]["document_version"] == 3
        action = a.inspect(4, 3, "actions", end_line=4, end_column=8)["result"]["result"]["params"]
        assert action["context"]["diagnostics"] == first["diagnostics"]
        assert action["range"]["end"] == {"line": 3, "character": 7}
    assert len(fake_server) == 2
    assert all(c.source is None for c in fake_server)
    assert "closed" in branch.inspect(4, 3)["error"]


def test_recheck_access_and_invalidate_stale_sessions(fake_server, monkeypatch):
    snap = sdk.Snapshot.open("T.lean")
    with snap.session() as a:
        assert a.inspect(1, 1)["ok"]
        with monkeypatch.context() as patch:
            patch.setattr(mcp, "_acl_denies", lambda *_: True)
            assert "permission denied" in a.inspect(1, 1)["error"]
        assert "program construct" in a.branch("#eval 1").inspect(1, 1)["error"]
        Path("T.lean").write_text("-- changed")
        assert "changed" in a.inspect(1, 1)["error"]
        Path("T.lean").write_text(TEXT)
        assert "closed" in a.inspect(1, 1)["error"]
    assert len(fake_server) == 1


def test_policy_change_releases_worker(fake_server, monkeypatch):
    with sdk.Snapshot.open("T.lean").session() as a:
        assert a.inspect(1, 1)["ok"]
        monkeypatch.setenv("PROVER_SANDBOX", "strict")
        assert "invalidated" in a.inspect(1, 1)["error"]
    assert fake_server[0].source is None


@needs_lean
def test_actual_lsp_lean_diagnostics_goals_and_term(tmp_path):
    project = make_project(tmp_path / "project")
    target = project / "Demo" / "TestPosition.lean"
    target.write_text(TEXT)
    original = sdk.Snapshot.open("Demo/TestPosition.lean", workspace=project)
    with original.session() as live:
        first = live.inspect(4, 3, end_line=4, end_column=16)["result"]
        assert first["document_version"] == 1
        assert "⊢ 𝕜 = 𝕜" in first["result"]["before"]
        assert first["diagnostics"][0]["severity"] == 1
        assert "missing" in first["diagnostics"][0]["message"]
        branch = live.branch(TEXT.replace("missing", "rfl"))
        term = branch.inspect(4, 9, "term")["result"]
        assert term["document_version"] == 2 and term["diagnostic_count"] == 0
        assert "⊢ 𝕜 = 𝕜" in term["result"]["goal"]
        assert branch.inspect(4, 9, "hover")["result"]["document_version"] == 2
        reply = branch.inspect(3, 10, "rename", new_name="changed")
        assert "theorem changed" in branch.with_edit(reply).source
        rename = reply["result"]["result"]
        assert rename["changes"][target.as_uri()][0]["newText"] == "changed"
        again = live.inspect(4, 9)["result"]
        assert again["document_version"] == 3 and again["diagnostics"] == first["diagnostics"]
    assert target.read_text() == TEXT


def test_single_file_actions_check_version_uri_and_unicode():
    path = Path("T.lean").resolve()
    source = "-- 𝕜\r\ntheorem t : True := trivial\r\n"
    path.write_bytes(source.encode())
    snap = sdk.Snapshot.open("T.lean")
    edit = {"newText": "x", "range": {"start": {"line": 0, "character": 3}, "end": {"line": 0, "character": 5}}}
    document = {"uri": path.as_uri(), "version": 2}
    change = {"textDocument": document, "edits": [edit]}
    action = {"edit": {"documentChanges": [change]}, "command": {"command": "unavailable"}}
    answer = {"ok": True, "result": {"action": "actions", "document_version": 2,
              "base_sha256": snap.base_sha256, "sha256": snap.base_sha256, "result": [action]}}
    proposal = snap.with_edit(answer)
    assert proposal.source == source.replace("𝕜", "x")
    assert path.read_bytes() == source.encode()
    with pytest.raises(ValueError, match="revision"):
        proposal.with_edit(answer)
    document["version"] = 1
    with pytest.raises(ValueError, match="document version"):
        snap.with_edit(answer)
    document.update(uri="file:///unrelated.lean", version=2)
    with pytest.raises(ValueError, match="document version"):
        snap.with_edit(answer)
    document.update(uri=path.as_uri())
    change["edits"] = [edit, edit]
    with pytest.raises(ValueError, match="overlapping"):
        snap.with_edit(answer)
    edit["range"]["start"]["character"] = 4
    with pytest.raises(UnicodeDecodeError):
        snap.with_edit(answer)


def test_rebuild_restarts_only_stale_documents(fake_server):
    from agent import leantool

    Path("lakefile.toml").touch()
    root = Path.cwd()
    with sdk.Snapshot.open("T.lean").session() as a:
        assert a.inspect(1, 1)["ok"]
        leantool.invalidate_project(root / "other")
        assert a.inspect(1, 1)["ok"] and len(fake_server) == 1
        leantool.invalidate_project(root)
        assert a.inspect(1, 1)["ok"] and len(fake_server) == 2
        assert fake_server[0].source is None
        compiled = root / ".lake/build/lib/lean/T.olean"
        compiled.parent.mkdir(parents=True)
        compiled.touch()
        assert a.inspect(1, 1)["ok"] and len(fake_server) == 3
        assert fake_server[1].source is None
        Path("lean-toolchain").write_text("different")
        assert a.inspect(1, 1)["ok"] and len(fake_server) == 4
