"""In-memory HTTP/MCP contracts. No port binding or model calls."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from agent import sdk, service

_HEADERS = {"Host": "127.0.0.1:8765", "Authorization": "Bearer " + "s" * 32, "Content-Type": "application/json"}
_TOOL = {"tool": "check_file", "arguments": {"path": "A.lean"}}


@pytest.fixture
def api(tmp_path, monkeypatch):
    (tmp_path / "lakefile.toml").write_text('name = "Test"\n')
    (tmp_path / "A.lean").write_text("theorem t : True := by trivial\n")
    monkeypatch.setenv("PROVER_SANDBOX", "strict")
    locate = shutil.which
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else locate(name))
    instance = service.Service(tmp_path, "s" * 32)
    yield instance
    instance.close()


def post(api, data, path="/v1/jobs", **headers):
    return api.handle("POST", path, {**_HEADERS, **headers}, json.dumps(data).encode())


def poll(api, jid):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        _, job = api.handle("GET", "/v1/jobs/" + jid, _HEADERS)
        if job["status"] not in {"queued", "running"}:
            return job
        time.sleep(0.01)
    pytest.fail("job still running")


def test_origin_token_limits_and_catalog(api):
    with pytest.raises(ValueError, match="TOKEN"):
        service.Service(api.root, "")
    for headers, expected in [({"Authorization": ""}, 401), ({"Host": "evil.test"}, 403),
                              ({"Origin": "null"}, 403), ({"Content-Type": "text/plain"}, 415)]:
        assert post(api, _TOOL, **headers)[0] == expected
    assert api.handle("POST", "/mcp", _HEADERS, b"x" * 140_000)[0] == 413
    assert api.handle("GET", "/mcp", _HEADERS)[0] == 405
    status, response = api.handle("GET", "/v1/tools", _HEADERS)
    assert status == 200
    assert {spec["name"] for spec in response["tools"]} == {"check_file", "find_lemmas", "proof_steps", "diagnostics"}
    for spec in response["tools"]:
        assert "path" in spec["inputSchema"]["required"]
        assert "source" not in spec["inputSchema"]["properties"]


def test_policy_precedes_execution(api, monkeypatch):
    monkeypatch.setattr(sdk, "call", lambda *_a, **_k: pytest.fail("unexpected tool execution"))
    (api.root / "link.lean").symlink_to(api.root / "A.lean")
    for path in ("../A.lean", "link.lean", "/etc/passwd", ".lake/data.lean", "missing.lean"):
        assert post(api, {"tool": "check_file", "arguments": {"path": path}})[0] == 400
    for name in ("bash", "code_mode", "prove_theorem", "workflow", "fill_gaps", "loogle_search"):
        assert post(api, {**_TOOL, "tool": name})[0] == 400
    assert post(api, {"tool": "diagnostics", "arguments": {"path": "A.lean", "source": "bad"}})[0] == 400
    monkeypatch.delenv("PROVER_SANDBOX")
    assert post(api, _TOOL)[0] == 400


def test_mcp_requests(api, monkeypatch):
    def request(method, **params):
        return post(api, {"jsonrpc": "2.0", "id": 3, "method": method, "params": params}, "/mcp")[1]

    assert request("initialize")["result"]["serverInfo"]["name"] == "lean-prover"
    assert len(request("tools/list")["result"]["tools"]) == 4
    assert "error" in request("tools/call", name="build_project", arguments={"path": "."})
    monkeypatch.setattr(sdk, "call", lambda *a, **kw: {"ok": True, "result": {"ok": False}})
    result = request("tools/call", name="check_file", arguments={"path": "A.lean"})["result"]
    assert result["isError"] is False and result["structuredContent"]["ok"] is False


def test_job_progress_report_retries_and_conflicts(api, monkeypatch):
    calls = []

    def fake(name, args, *, workspace, request_id, progress, cancelled):
        calls.append((workspace, name))
        progress("checked")
        return {"ok": True, "result": {"ok": False}}

    monkeypatch.setattr(sdk, "call", fake)
    headers = {"Idempotency-Key": "abc"}
    status, job = post(api, _TOOL, **headers)
    assert status == 202
    assert post(api, _TOOL, **headers)[1]["id"] == job["id"]
    assert post(api, {**_TOOL, "tool": "proof_steps"}, **headers)[0] == 409
    final = poll(api, job["id"])
    assert calls == [(api.root, "check_file")]
    assert final["progress"][-1] == "checked" and final["report"]["result"]["ok"] is False


def test_cancelled_job_has_no_report(api, monkeypatch):
    started = threading.Event()

    def fake(*a, cancelled, **kwargs):
        started.set()
        deadline = time.monotonic() + 4
        while not cancelled() and time.monotonic() < deadline:
            time.sleep(0.01)
        return {"ok": False}

    monkeypatch.setattr(sdk, "call", fake)
    jid = post(api, _TOOL)[1]["id"]
    assert started.wait(3)
    api.handle("DELETE", "/v1/jobs/" + jid, _HEADERS)
    job = poll(api, jid)
    assert job["status"] == "cancelled" and job["report"] is None


def test_typescript_arguments_match_restricted_catalog():
    import runpy

    client = Path(__file__).resolve().parents[1] / "clients" / "typescript"
    generate = runpy.run_path(str(client / "generate.py"))["generate"]
    assert (client / "tools.ts").read_text(encoding="utf-8") == generate()


def test_pin_files_and_configuration(api, monkeypatch):
    started, finish = threading.Event(), threading.Event()

    def check(*a, **kw):
        started.set()
        finish.wait(5)
        return {"ok": True, "result": {"ok": True}}

    monkeypatch.setattr(sdk, "call", check)
    key = {"Idempotency-Key": "project"}
    job = post(api, _TOOL, **key)[1]
    assert started.wait(5)
    path = "/v1/jobs/" + job["id"]
    assert api.handle("GET", path + "/report", _HEADERS)[0] == 409
    (api.root / "A.lean").write_text("theorem changed : False := by sorry\n")
    finish.set()
    final = poll(api, job["id"])
    assert final["status"] == "failed" and not final["report"]["ok"]
    assert post(api, _TOOL, **key)[0] == 409
    (api.root / "lean-toolchain").write_text("different")
    assert post(api, _TOOL)[0] == 400


def test_mcp_cancel_and_auth(api, monkeypatch):
    started = threading.Event()

    def check(*a, cancelled, **kwargs):
        started.set()
        deadline = time.monotonic() + 5
        while not cancelled() and time.monotonic() < deadline:
            time.sleep(0.01)
        return {"ok": True, "result": {"ok": False}}

    monkeypatch.setattr(sdk, "call", check)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "check_file", "arguments": {"path": "A.lean"}}}
    cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}
    replies = []
    caller = threading.Thread(target=lambda: replies.append(post(api, request, "/mcp")))
    caller.start()
    assert started.wait(5)
    assert post(api, request, "/mcp")[0] == 429
    assert post(api, cancel, "/mcp", Authorization="wrong")[0] == 401
    assert post(api, cancel, "/mcp") == (202, None)
    caller.join(5)
    assert replies[0][1]["result"]["structuredContent"]["error"] == "cancelled"


def test_agent_cannot_pass_code_through_lemma_search(api):
    for query in ("by skip", "Nat.add_comm\n", "A" * 257):
        assert post(api, {"tool": "find_lemmas", "arguments": {"path": "A.lean", "query": query}})[0] == 400


def test_startup_requires_live_sandbox(api, monkeypatch):
    import argparse

    monkeypatch.setenv("PROVER_SERVICE_TOKEN", "s" * 32)
    monkeypatch.setattr(service.lean, "run_group", lambda *a: (1, "", "probe failed"))
    monkeypatch.setattr(service, "_Server", lambda *a: pytest.fail("bind attempted"))
    with pytest.raises(ValueError, match="sandbox probe failed"):
        service._serve(argparse.Namespace(port=8765, workspace=api.root))


def http(api, method, path, headers, body=""):
    """Exercise the actual HTTP request parser, status line and response framing without TCP."""
    raw = body.encode()
    fields = {"Host": _HEADERS["Host"], "Content-Length": len(raw), **headers}
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in fields.items())

    class Transport:
        def settimeout(self, timeout):
            pass

        def makefile(self, *args):
            return io.BytesIO(head.encode() + b"\r\n" + raw)

        def sendall(self, chunk):
            data.extend(chunk)

    data = bytearray()
    service._handler(api)(Transport(), ("127.0.0.1", 12345), None)
    head, _, payload = bytes(data).partition(b"\r\n\r\n")
    return int(head.split()[1]), head.decode(), payload.decode()


def test_live_updates_and_wire_framing(api, monkeypatch):
    first, finish = threading.Event(), threading.Event()

    def check(*a, progress, **kw):
        progress("working")
        first.set()
        finish.wait(5)
        return {"ok": True, "result": {"ok": False}}

    monkeypatch.setattr(sdk, "call", check)
    job = post(api, _TOOL)[1]
    assert first.wait(5)
    path = "/v1/jobs/" + job["id"]
    updates = api.updates(job["id"], job["revision"])
    assert next(updates)["progress"][-1] == "working"
    finish.set()
    final = next(updates)
    assert final["report"]["result"]["ok"] is False
    assert not list(updates)
    assert http(api, "GET", path + "/events", {})[0] == 401
    status, head, payload = http(api, "GET", path + "/events", _HEADERS)
    assert status == 200 and "application/x-ndjson" in head and json.loads(payload) == final
    assert json.loads(http(api, "GET", path + "/report", _HEADERS)[2]) == final["report"]
    assert http(api, "POST", "/mcp", {**_HEADERS, "content-length": "0"})[0] == 400
    assert http(api, "POST", "/mcp", {**_HEADERS, "Transfer-Encoding": "chunked"})[0] == 400


def test_second_process_typescript_client(api, tmp_path, monkeypatch):
    """Use pipes between the Node fetch adapter and Python's real HTTP handler."""
    client = Path(__file__).resolve().parents[1] / "clients" / "typescript"
    compiler = client / "node_modules" / "typescript" / "bin" / "tsc"
    if not shutil.which("node") or not compiler.is_file():
        pytest.skip("Requires Node and the locked clients/typescript dependencies")
    monkeypatch.setattr(sdk, "call", lambda *a, **kw: {"ok": True, "result": {"ok": False}})
    # Resolve Node's declarations from the SDK package, even when pytest runs
    # from a different directory. Keep the generated client in this test only.
    subprocess.run(["node", str(compiler), "--strict", "--types", "node", "--target", "es2022",
                    "--module", "commonjs", "--outDir", str(tmp_path), "index.ts"],
                   cwd=client, check=True, timeout=90)
    test = r"""
const {Prover} = require("./index.js")
const input = require("node:readline").createInterface({input:process.stdin})[Symbol.asyncIterator]()
global.fetch = async (url, options) => {
  const {method, body, headers} = options
  console.log(JSON.stringify({path: new URL(url).pathname, method, headers, body}))
  const {status, reply} = JSON.parse((await input.next()).value)
  return new Response(reply, {status})
}
async function run() {
  const client = new Prover("s".repeat(32))
  const submit = () => client.submit("check_file", { path: "A.lean" }, "file-1")
  const {id} = await submit()
  if ((await submit()).id !== id || (await client.poll(id)).id !== id) throw Error("retry or poll")
  let final
  for await (const job of client.stream(id)) final = job
  if (final.status !== "completed" || (await client.report(id)).result.ok !== false) throw Error("result")
}
run().then(() => process.exit(0)).catch(e => {console.error(e);process.exit(1)})
"""
    with subprocess.Popen(["node", "-e", test], cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True) as node:
        timer = threading.Timer(30, node.kill)
        timer.start()
        try:
            for request in node.stdout:
                status, _, reply = http(api, **json.loads(request))
                node.stdin.write(json.dumps({"status": status, "reply": reply}) + "\n")
                node.stdin.flush()
            assert node.wait(timeout=5) == 0
        finally:
            timer.cancel()
            if node.poll() is None:
                node.kill()


def test_restricted_token_scope_applies_to_jobs_mcp_and_discovery(api):
    with pytest.raises(ValueError, match="scope"):
        service.Service(api.root, "q" * 32, tools=["fill_gaps"])
    limited = service.Service(api.root, "s" * 32, tools=["diagnostics"])
    try:
        listing = {"id": 1, "jsonrpc": "2.0", "method": "tools/list"}
        catalog = limited.handle("GET", "/v1/tools", _HEADERS)[1]["tools"]
        assert [entry["name"] for entry in catalog] == ["diagnostics"]
        assert post(limited, listing, "/mcp")[1]["result"]["tools"] == catalog
        assert post(limited, _TOOL)[0] == 400
        blocked = {**listing, "method": "tools/call", "params": {"name": "check_file", "arguments": {"path": "A.lean"}}}
        assert post(limited, blocked, "/mcp")[1]["error"]["code"] == -32602
        assert len(api.handle("GET", "/v1/tools", _HEADERS)[1]["tools"]) == 4
    finally:
        limited.close()


def test_check_runs_project_probe_without_binding(api, monkeypatch, capsys):
    from agent.cli.parser import _build_parser

    args = _build_parser().parse_args(["serve", "--check", "--workspace", str(api.root), "--allow-tool", "proof_steps"])
    monkeypatch.setenv("PROVER_SERVICE_TOKEN", "s" * 32)
    calls = []

    def run(cmd, cwd, timeout):
        calls.append(cmd)
        assert cwd == api.root
        return 0, "", ""

    monkeypatch.setattr(service.lean, "run_group", run)
    monkeypatch.setattr(service, "_Server", lambda *a: pytest.fail("bind attempted"))
    assert args.fn(args) == 0
    assert calls[-1] == ["lake", "env", "lean", "--version"] and len(calls) == 2
    assert json.loads(capsys.readouterr().out) == {
        "sandbox": "strict", "ok": True, "listening": False, "tools": ["proof_steps"]}
