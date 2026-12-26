"""Actual isolated worker and the host/worker boundary. No external services."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent import mcp, sdk, workflow

_LINUX = pytest.mark.skipif(sys.platform != "linux", reason="Code Mode worker uses Linux seccomp")


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    for name in ("PROVER_PERMISSION_MODE", "PROVER_SANDBOX", "PROVER_TRUST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BROKER_SECRET", "never-in-the-worker")
    monkeypatch.chdir(tmp_path)


def script(source):
    return sdk.call("code_mode", {"script": source})


@_LINUX
def test_worker_environment_fds_and_limits(monkeypatch):
    seen = []
    original = workflow._exchange

    def inspect(child, packet, stop):
        response = original(child, packet, stop)
        if packet is None:
            root = Path(f"/proc/{child.pid}")
            assert (root / "cwd").resolve() == Path("/")
            assert b"BROKER_SECRET" not in (root / "environ").read_bytes()
            assert sorted(f.name for f in (root / "fd").iterdir()) == ["0", "1", "2"]
            limits = (root / "limits").read_text().splitlines()
            assert next(x for x in limits if x.startswith("Max cpu time")).split()[3:5] == ["3", "3"]
            assert next(x for x in limits if x.startswith("Max address space")).split()[3:5] == ["134217728"] * 2
            seen.append(child.pid)
        return response

    monkeypatch.setattr(workflow, "_exchange", inspect)
    assert script('search("check_file")[0]["name"]')["result"]["value"] == "check_file"
    assert seen and seen[0] != os.getpid()


@_LINUX
def test_seccomp_denies_file_access_and_socket_creation():
    # Only test the filter itself inside a throwaway interpreter.
    program = """
import os, runpy, socket, sys
isolate = runpy.run_path(sys.argv[1])['_isolate']
isolate()
for probe in (lambda: os.stat('/'), lambda: os.open('/', os.O_RDONLY), socket.socket):
    try:
        probe()
    except PermissionError:
        continue
    raise AssertionError('operation was not blocked')
"""
    subprocess.run([sys.executable, "-ISB", "-c", program, str(workflow._WORKER)],
                   env={}, check=True, timeout=15)


def test_unavailable_runtime_does_not_run_script(monkeypatch, tmp_path):
    monkeypatch.setattr(workflow, "_WORKER", tmp_path / "missing")
    assert "unsupported" in script("42")["error"]
    steps = [{"name": "problems", "arguments": {"difficulty": "easy"}}]
    assert sdk.call("workflow", {"steps": steps})["ok"]


@_LINUX
def test_parent_controls_each_call(monkeypatch, tmp_path):
    calls = []

    def fake(name, args, progress, stopped, workspace):
        calls.append((name, args, workspace))
        return ({"ok": True}, False) if len(calls) == 1 else ({"error": "denied"}, True)

    original = mcp._call_tool
    monkeypatch.setattr(mcp, "_call_tool", lambda name, *a, **kw: (original if name == "code_mode" else fake)(name, *a, **kw))
    result = script('a = tool("check_file", {"path":"A.lean"})\ntool("problems", {}) if a["ok"] else []')
    assert "denied" in result["error"]
    assert calls == [("check_file", {"path": "A.lean"}, tmp_path), ("problems", {}, tmp_path)]
    for call in ['tool("diagnostics", {"path":"A.lean", "source":"theorem x : True := trivial"})',
                 'tool("try_proofs", {"path":"A.lean","line":1,"proofs":["custom_tactic"]})']:
        assert "strict" in script(call)["error"]
    assert len(calls) == 2


@_LINUX
def test_broker_enforces_deadline_and_reaps_worker(monkeypatch, tmp_path):
    hanging = tmp_path / "hanging.py"
    hanging.write_text("import time\nprint('{\"ready\":true}')\ntime.sleep(60)\n")
    monkeypatch.setattr(workflow, "_WORKER", hanging)
    monkeypatch.setattr(workflow, "_DEADLINE", 0.3)
    started = time.monotonic()
    assert "timed out" in script("1")["error"]
    assert time.monotonic() - started < 10


@_LINUX
def test_cli_code_mode():
    proc = subprocess.run([sys.executable, "-m", "agent.main", "codemode", "--offline", "--no-model"],
                          input='rows = tool("problems", {"difficulty":"easy"})["problems"]\n'
                                '[r["id"] for r in rows if r["difficulty"] == "easy"]',
                          capture_output=True, text=True, timeout=60, check=True)
    answer = json.loads(proc.stdout)
    assert not proc.stderr and answer["ok"] and answer["result"]["value"]
    assert answer["result"]["trace"][0]["name"] == "problems"
