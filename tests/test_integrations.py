"""A client should be able to bring its own model and use Lean over any transport."""
from __future__ import annotations

import io
import json
import os
import tomllib
from pathlib import Path

import pytest

from agent import bundled, mcp, operations, review, rpc, sdk
from agent.cli.parser import _build_parser, _run_options
from agent.prover_loop import Result


@pytest.fixture(autouse=True)
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("PROVER_PERMISSION_MODE", raising=False)
    monkeypatch.delenv("PROVER_NO_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "never-export-this")
    monkeypatch.chdir(tmp_path)


def run(*argv):
    args = _build_parser().parse_args(argv)
    with _run_options(args):
        return args.fn(args)


def test_config_formats(capsys, tmp_path):
    for name in ("mcp", "claude", "codex", "opencode", "cursor", "vscode", "acp"):
        assert run("connect", name, "--offline") == 0
        raw = capsys.readouterr().out
        doc = tomllib.loads(raw) if name == "codex" else json.loads(raw)
        item = next(iter(doc.values()))["lean-prover"]
        argv = item.get("args", item["command"])
        assert str(tmp_path) in argv and "--offline" in argv
        assert "--no-model" in argv
        assert "never-export-this" not in raw
    run("connect", "mcp", "--use-model", "--provider", "anthropic", "--model", "test-model")
    argv = json.loads(capsys.readouterr().out)["mcpServers"]["lean-prover"]["args"]
    assert argv[-4:] == ["--provider", "anthropic", "--model", "test-model"]
    assert "--no-model" not in argv and "--use-model" in argv
    assert "PROVER_PROVIDER" not in os.environ or os.environ["PROVER_PROVIDER"] != "anthropic"


@pytest.mark.parametrize("value", ["1", "true", "YES", " On "])
def test_live_session_effect_follows_recorder(value, monkeypatch, tmp_path):
    from agent.session.flat import Session

    folder = tmp_path / "disabled"
    monkeypatch.setenv("PROVER_SESSIONS_DIR", str(folder))
    monkeypatch.setenv("PROVER_NO_SESSIONS", value)
    assert not Session().open()
    assert not folder.exists()
    for tool in sdk._server_capabilities()["tools"]:
        assert tool["_meta"]["effects"] == tool["effects"]
        assert "session" not in tool["effects"]
    monkeypatch.setenv("PROVER_NO_SESSIONS", "0")
    assert {t["name"] for t in sdk._server_capabilities()["tools"] if "session" in t["effects"]} == {
        "prove_theorem", "benchmark_score"
    }


@pytest.mark.parametrize("command", ["mcp", "rpc", "acp"])
def test_agent_launch_does_not_inherit_model_permission(command, monkeypatch):
    monkeypatch.setenv("PROVER_MODEL", "interactive")
    monkeypatch.delenv("PROVER_OFFLINE", raising=False)
    parser = _build_parser()
    with _run_options(parser.parse_args([command])):
        assert os.environ["PROVER_NO_MODEL"] == os.environ["PROVER_OFFLINE"] == "1"
        catalog = rpc._handle_frame({"type": "capabilities"})
        tools = mcp._handle_message({"id": 2, "method": "tools/list"})["result"]["tools"]
        assert catalog["tools"] == tools
        for item in tools:
            if item["name"] in ("prove_theorem", "benchmark_score", "fill_gaps"):
                constraint = item["inputSchema"]["properties"]["use_model"]
                assert constraint["enum"] == [False] and constraint["default"] is False
                assert not {"model", "optional_model"}.intersection(item["effects"])
        assert all("enum" not in t["inputSchema"]["properties"].get("use_model", {})
                   for t in sdk.capabilities()["tools"])
    assert "PROVER_NO_MODEL" not in os.environ and "PROVER_OFFLINE" not in os.environ
    with _run_options(parser.parse_args([command, "--use-model"])):
        assert "PROVER_NO_MODEL" not in os.environ
    monkeypatch.setenv("PROVER_NO_MODEL", "yes")
    with pytest.raises(ValueError, match="conflicts"), _run_options(parser.parse_args([command, "--model", "override"])):
        pytest.fail("unauthorized model request")


def test_launch_real_external_server(capsys):
    assert run("connect", "mcp", "--test") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] and data["protocol"] == "2025-06-18"
    assert data["tools"] == [t["name"] for t in mcp.TOOLS]


def test_model_definitions_and_schema_discovery():
    catalog = sdk.capabilities()["tools"]
    for name in ("openai", "anthropic", "responses"):
        for spec, tool in zip(catalog, sdk.definitions(name), strict=True):
            fn = tool.get("function", tool)
            assert fn["name"] == spec["name"]
            assert fn.get("parameters", fn.get("input_schema")) == spec["inputSchema"]
            assert spec["outputSchema"]["type"] == "object" and isinstance(spec["effects"], list)
    catalog[0].clear()
    assert mcp.TOOLS[0]["name"] == "prove_theorem"


def test_cli_rpc_and_mcp_equivalence(capsys, monkeypatch):
    params = {"name": "problems", "arguments": {"difficulty": "easy"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(params["arguments"])))
    assert run("call", "problems", "-", "--no-model", "--workspace", ".") == 0
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["problems"] and "PROVER_NO_MODEL" not in os.environ
    frame = rpc._handle_frame({"id": "job", "type": "tools/call", "params": params})
    assert frame["id"] == "job" and frame["success"] and frame["result"] == result
    reply = mcp._answer({"id": 1, "method": "tools/call", "params": params})["result"]
    assert reply["structuredContent"] == json.loads(reply["content"][0]["text"]) == result
    assert not reply["isError"]
    assert run("call", "problems", "{bad") == 2
    assert not json.loads(capsys.readouterr().out)["ok"]


def test_sdk_preserves_arguments_and_cancellation(monkeypatch, tmp_path):
    args = {"limit": "3", "query": "Nat"}
    assert sdk.call("find_lemmas", args, cancelled=lambda: True)["result"]["outcome"] == "cancelled"
    assert args["limit"] == "3"
    assert not sdk.call("problems", {"unknown": True})["ok"]
    assert not sdk.call("try_proofs", {"line": 1.5, "proofs": ["simp"], "path": "T.lean"})["ok"]
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "link").symlink_to(tmp_path)
    for name in ("link/Private.lean", "../Private.lean", str(tmp_path / "Private.lean")):
        assert "outside workspace" in sdk.check(name, workspace=root)["error"]
    assert "outside workspace" in sdk.check("T.lean", against="../Other.lean", workspace=root)["error"]
    monkeypatch.setenv("PROVER_NO_MODEL", "1")
    assert not sdk.prove("theorem t : True", use_model=True)["ok"]


@pytest.mark.parametrize("disabled", ["1", "true", "on", "yes"])
def test_agent_model_requests_are_explicit(monkeypatch, disabled):
    steps = []

    def prove(statement, *, max_steps, **kw):
        steps.append(max_steps)
        return Result(statement=statement, proved=False, steps=0, seconds=0.1)

    monkeypatch.setattr("agent.loop.prove", prove)
    monkeypatch.setenv("PROVER_MODEL", "configured")
    statement = "theorem t : True"
    for name in ("prove_theorem", "benchmark_score"):
        options = {"statement": statement} if name == "prove_theorem" else {"limit": 1}
        assert sdk.call(name, options)["ok"] and steps[-1] == 0
        assert sdk.call(name, {**options, "use_model": True, "max_steps": 7})["ok"] and steps[-1] == 7
        with monkeypatch.context() as disabled_models:
            disabled_models.setenv("PROVER_NO_MODEL", disabled)
            assert not sdk.call(name, {**options, "use_model": True})["ok"]
    assert sdk.prove(statement)["ok"] and steps == [0, 7, 0, 7, 0]


def test_validate_proof_returns_checked_source_and_original_request(scripted_audit):
    from agent.validate import validation_source

    statement = "theorem t : True"
    code = statement + " := by trivial"
    reply = sdk.call("validate_proof", {"statement": statement, "lean_code": code})
    assert reply["ok"], reply
    evidence = reply["result"]
    assert evidence["verified"] and evidence["input_sha256"] == operations.digest(code)
    assert evidence["check"]["source_sha256"] == operations.digest(validation_source(code))
    assert evidence["check"]["input_sha256"] == evidence["check"]["source_sha256"]
    assert evidence["statement_sha256"] == evidence["check"]["statement_sha256"] == operations.digest(statement)
    assert not sdk.call("validate_proof", {"lean_code": code})["ok"]


def test_verified_proof_requires_same_statement(monkeypatch, scripted_audit):
    def prove(statement, **kw):
        assert kw["max_steps"] == 0 and kw["notes"] == "try simp"
        proof = statement + " := by trivial"
        return Result(statement=statement, proved=True, steps=0, seconds=0.1, proof=proof,
                      check=scripted_audit(statement, proof))

    monkeypatch.setattr("agent.loop.prove", prove)
    s = "theorem t : True"
    args = {"statement": s, "statement_sha256": operations.digest(s), "use_model": False, "hint": "try simp"}
    assert sdk.call("prove_theorem", args)["result"]["outcome"] == "verified"
    frame = {"id": 1, "type": "prove", "params": args}
    assert rpc._handle_frame(frame)["outcome"] == "verified"
    assert not rpc._handle_frame({**frame, "params": {**args, "statement_sha256": "wrong"}})["success"]
    assert "changed" in sdk.call("prove_theorem", {**args, "statement": s + " ∧ True"})["error"]


def test_code_and_workflow_share_authorization(monkeypatch):
    script = 'rows = tool("problems", {"difficulty": "trivial"})["problems"]\n[r["id"] for r in rows]'
    reply = sdk.call("code_mode", {"script": script})
    assert reply["ok"] and len(reply["result"]["value"]) and reply["result"]["trace"][0]["name"] == "problems"
    first = {"name": "problems", "arguments": {"difficulty": "easy"}}
    again = {"name": "problems", "arguments": {"difficulty": {"$ref": "0.problems.0.difficulty"}}}
    results = sdk.call("workflow", {"steps": [first, again]})["result"]["value"]
    assert results[0] == results[1]
    monkeypatch.setattr(mcp, "_acl_denies", lambda name, *_: name == "problems")
    for tool, args in (("code_mode", {"script": script}), ("workflow", {"steps": [first]})):
        assert "permission denied" in sdk.call(tool, args)["error"]


@pytest.mark.parametrize("script", [
    "import os\n1", "open('a')", "().__class__", "__import__('sys')", "(lambda: 1)()",
    'tool("workflow", {})', 'tool("fill_gaps", {"write": True})', "while True: pass",
    "x = [1]\n" + "x = [x,x]\n" * 28 + "x", "1" * 16385,
    '[tool("problems", {}) for x in [' + ",".join(["0"] * 17) + "]]",
])
def test_reject_unsafe_or_oversized_scripts(script):
    assert not sdk.call("code_mode", {"script": script})["ok"]


def test_candidate_never_trusts_supplied_status(monkeypatch):
    path = Path("T.lean")
    path.write_text("before")
    candidate = {"path": str(path), "base_sha256": operations.digest("before"), "source": "after"}
    Path("patch.json").write_text(json.dumps({"result": {**candidate, "ok": True, "check": {"ok": True}}}))
    assert review.load("patch.json") == candidate
    envelope = {"jsonrpc": "2.0", "id": 3, "result": {"structuredContent": {**candidate, "ok": True}}}
    Path("patch.json").write_text(json.dumps(envelope))
    assert review.load("patch.json") == candidate
    monkeypatch.setattr(operations, "review", lambda *args: {"ok": False, "written": False, "diff": "", "check": {"findings": []}})
    assert run("review", "patch.json", "--apply") == 1
    assert path.read_text() == "before"
    assert not sdk.call("check_file", {"path": "../unknown.lean"})["ok"]


def test_prepare_clean_project(tmp_path):
    dest = bundled.initialize(tmp_path / "new")
    assert (dest / "lean-toolchain").exists() and (dest / "src/ProverSupport/ProverSupport.lean").exists()
    assert (dest / "src/Physics/Dimension.lean").is_file()
    assert not (dest / ".lake").exists()
    with pytest.raises(ValueError, match="exists"):
        bundled.initialize(dest)


def test_scratch_branches_invalidate_after_edit():
    target = Path("Scratch.lean")
    target.write_bytes(b"theorem t : True := by sorry\r\n")
    snap = sdk.Snapshot.open("Scratch.lean")
    branch = snap.branch(snap.source.replace("sorry", "trivial"))
    assert snap.source != branch.source and branch.base_sha256 == snap.base_sha256
    assert branch.source.endswith("\r\n")
    target.write_text("-- edited")
    for result in (branch.diagnostics(), snap.inspect(1, 1), branch.review()):
        assert not result["ok"] and "changed" in result["error"]


def test_unicode_positions_and_goal_pair(monkeypatch):
    class Client:
        def __init__(self, *_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def open_file(self):
            return True

        def goals(self, line, character):
            return [line, character]

    monkeypatch.setattr("agent.lsp.LeanLSP", Client)
    Path("T.lean").write_text("-- 𝔸 test")
    args = {"path": "T.lean", "action": "goals", "line": 1, "column": 4, "end_line": 1, "end_column": 5}
    result = sdk.call("inspect_position", args)
    assert result["result"]["result"] == {"before": [0, 3], "after": [0, 5]}
    assert not sdk.call("inspect_position", {**args, "encoding": "utf16"})["ok"]


def test_cooperative_budget(monkeypatch):
    def prove(statement, *, should_stop, on_event, **kw):
        assert not should_stop()
        on_event({"event": "llm_response", "tokens": 10, "step": 1, "accepted": False})
        assert should_stop()
        return Result(statement=statement, proved=False, steps=1, seconds=0.1, stopped=True)

    monkeypatch.setattr("agent.loop.prove", prove)
    result = sdk.prove("theorem t : True", use_model=True, token_budget=8)
    assert result["ok"] and result["result"]["termination"] == "token_budget"
    assert result["result"]["outcome"] == "unresolved"


def test_reject_executable_lean_before_project_access():
    for name, args in (("diagnostics", {"path": "T.lean", "source": "#eval 42"}),
                       ("try_proofs", {"path": "T.lean", "line": 1, "proofs": ["run_tac pure ()"]}),
                       ("prove_theorem", {"statement": "#eval 42"})):
        result = sdk.call(name, args)
        assert not result["ok"] and "program construct" in result["error"]
    assert "program construct" in rpc._handle_frame({"type": "prove", "params": {"statement": "#eval 42"}})["error"]


def test_missing_comparator(tmp_path, monkeypatch):
    (tmp_path / "lakefile.toml").touch()
    monkeypatch.setattr(operations.lean, "run_group", lambda *_: (0, "COMMANDS:\n  build targets", ""))
    result = operations.handle("compare_challenge", {"path": "."}, None, None, tmp_path)
    assert result["status"] == "unavailable" and not result["ok"]


def test_deny_read_also_applies_to_source_tools(tmp_path):
    from agent.permissions import PermissionStore

    store = PermissionStore()
    store.mode = "auto"
    store.add_rule("read", "Private.lean", False)
    store.save()
    denied = sdk.call("review_patch", {"path": "Private.lean", "source": "theorem example1 : True"})
    assert "permission denied" in denied["error"]
    assert "permission denied" in sdk.check("Visible.lean", against="Private.lean")["error"]


def test_connection_file_check_does_not_cross_workspace(tmp_path):
    (tmp_path / "root").mkdir()
    (tmp_path / "Outside.lean").touch()
    with pytest.raises(ValueError, match="workspace"):
        run("connect", "codex", "--workspace", "root", "--check-file", "../Outside.lean")
    with pytest.raises(ValueError, match="requires"):
        run("connect", "claude", "--against", "Outside.lean")


@pytest.mark.parametrize("against", [False, True])
@pytest.mark.parametrize("mode", ["diagnostic", "accepted", "wrong_spec", "stale", "replaced", "partial", "unavailable"])
def test_connection_check_reports_proof_verdict_separately(monkeypatch, capsys, mode, against, scripted_report):
    import subprocess

    source = "theorem t : True := trivial\r\n"
    original = "theorem t : True := by sorry"
    Path("Main.lean").write_bytes(source.encode())
    Path("Spec.lean").write_text(original)
    accepted = mode == "accepted"

    def probe(argv, input, **kw):
        assert "--no-model" in argv
        frames = [json.loads(line) for line in input.splitlines()]
        args = {"against": "Spec.lean"} if against else {"base_sha256": operations.digest(source), "source": source}
        assert frames[-1]["params"] == {"name": "check_file" if against else "review_patch",
                                       "arguments": {"path": "Main.lean", **args}}
        if mode == "stale":
            Path("Main.lean").write_text("changed")
        if mode == "replaced":
            path = Path("Spec.lean" if against else "Main.lean")
            replacement = Path("replacement.lean")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
        spec = "0"*64 if mode == "wrong_spec" else operations.digest(original if against else source)
        report = scripted_report(operations.digest(source), spec).as_dict()
        report.update(replayed=mode != "unavailable", partial=mode == "partial")
        if mode == "diagnostic":
            report = {"ok": True}
        payload = report if against else {"ok": True, "check": report, "base_sha256": operations.digest(source)}
        responses = [{"serverInfo": {}, "protocolVersion": "test"}, {"tools": mcp.TOOLS}, {},
                     {"content": [{"text": json.dumps(payload)}], "structuredContent": payload, "isError": False}]
        return subprocess.CompletedProcess(argv, 0, stdout="\n".join(
            json.dumps({"id": i, "result": r}) for i, r in enumerate(responses, 1)))

    monkeypatch.setattr(subprocess, "run", probe)
    opts = ["--against", "Spec.lean"] if against else []
    assert run("connect", "claude", "--check-file", "Main.lean", *opts) == (0 if accepted else 1)
    result = json.loads(capsys.readouterr().out)
    assert result["scope"] == ("against" if against else "file_snapshot")
    assert result["ok"] and result["verified"] is accepted


def test_demo_installs_without_overwrites_or_provider_secrets(capsys):
    assert run("init", "--demo") == 0
    folder = Path("prover-demo")
    assert "prover review --project" in capsys.readouterr().out
    assert (folder / "Demo/First.lean").read_bytes() == (folder / "Spec/First.lean").read_bytes()
    assert "never-export-this" not in (folder / "AGENTS.md").read_text()
    assert "require" not in (folder / "lakefile.toml").read_text()
    with pytest.raises(ValueError, match="exists"):
        run("init", "--demo")


def test_fill_gaps_accounts_for_custom_pricing(monkeypatch):
    from types import SimpleNamespace

    from agent import llm, mcp_files

    def fill(path, *args, ask, **kwargs):
        assert ask("policy", []) == "exact h"
        return SimpleNamespace(text="test", original="test", gaps=[])

    path = Path("Demo.lean")
    path.write_text("test")
    monkeypatch.setattr(mcp_files.fill, "fill_file", fill)
    monkeypatch.setattr(llm, "chat", lambda *a, **kw: llm.LLMResponse("exact h", 4, 5))
    monkeypatch.setattr(llm, "model", lambda: "unknown-priced-alias")
    result = mcp_files.fill_gaps({"path": str(path), "use_model": True}, lambda _: None, lambda: False)
    assert result["cost_usd"] is None and result["tokens"] == 9
    assert result["model_calls"] == 1 and result["pricing_status"] == "unknown_price"


def test_review_json_is_machine_readable_on_invalid_reply(capsys):
    Path("patch.json").write_text('{"result": {"structuredContent": {"ok": true}}}')
    assert run("review", "patch.json", "--json") == 1
    reply = json.loads(capsys.readouterr().out)
    assert not reply["ok"] and not reply["written"] and "source" in reply["error"]


@pytest.mark.parametrize(("code", "payload", "passed"), [
    (0, '{"success":true}', True), (0, '[{"ok":true},{"ok":false}]', False),
    (0, '{"ok":true,"status":"error"}', False), (0, 'not json', False),
    (1, '{"status":"passed"}', False), (0, '{"unknown":1}', False),
])
def test_comparator_requires_successful_status_and_exit(tmp_path, monkeypatch, code, payload, passed):
    (tmp_path / "lakefile.toml").touch()
    replies = iter([(0, "  comparator  Compare files", ""), (code, payload, "")])
    monkeypatch.setattr(operations.lean, "run_group", lambda *_: next(replies))
    monkeypatch.setattr(operations.leantool, "invalidate_project", lambda *_: None)
    result = operations.handle("compare_challenge", {"path": "."}, None, None, tmp_path)
    assert result["ok"] == passed and (result["status"] == "passed") == passed
