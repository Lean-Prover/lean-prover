"""Send real curl requests to a temporary HTTP server on the loopback interface."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

from chat_protocol import chat_reply

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / "target/prover"
ROUTES = [
    ("openai", "openai_compatible", "chat/completions"),
    ("responses", "openai_responses", "responses"),
    ("anthropic", "anthropic", "messages"),
]


class Endpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        wire = next(w for w, _, path in ROUTES if self.path == f"/v1/{path}")
        history = self.server.received[wire]
        history.append((dict(self.headers.items()), body))
        status = 200
        if body["model"] == "proof-test":
            attempt = sum(row["model"] == "proof-test" for _, row in history)
            reply = chat_reply(wire, "sorry" if attempt == 1 else "rfl")
        elif len(history) == 1:
            status = 429
            reply = {"error": {"type": "rate_limit_error"}}
        elif len(history) == 2:
            reply = chat_reply(
                wire, "Checking.", [("read_1", "read", {"path": "Demo α.lean"})]
            )
        else:
            reply = chat_reply(wire, "Finished.")
        data = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def check(server, workspace, lean=False):
    config = workspace / ".prover"
    config.mkdir()
    name = "Demo α.lean"
    (workspace / name).write_text("theorem checkLoopback : True := by trivial\n")
    for wire, kind, _ in ROUTES:
        provider = {
            "name": "fixture",
            "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            "kind": kind,
            "headers": {"X-Fixture": "test"},
        }
        (config / "providers.json").write_text(json.dumps({"providers": [provider]}))
        result = subprocess.run(
            [
                BINARY,
                "code",
                "--offline",
                "--json",
                "--provider",
                "fixture",
                "--model",
                "sample",
                "--session-id",
                wire,
                f"Read {name}",
            ],
            check=False,
            cwd=workspace,
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(workspace),
                "PROVER_CONFIG_DIR": str(config),
                "PROVER_ROOT": str(ROOT.parent),
                "PROVER_LLM_TIMEOUT": "10",
            },
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == 0 and not result.stderr, result
        reply = json.loads(result.stdout)
        assert reply["answer"] == "Finished." and reply["model_calls"] == 2, reply
        assert [t["name"] for t in reply["tools"]] == ["read"], reply
        first, retry, final = server.received[wire]
        for headers, payload in [first, retry, final]:
            headers = {k.lower(): v for k, v in headers.items()}
            assert headers["x-fixture"] == "test" and payload["model"] == "sample"
            assert headers["content-type"] == "application/json"
            assert payload["tools"]
        assert first[1] == retry[1]
        assert name in json.dumps(first[1], ensure_ascii=False)
        assert "theorem checkLoopback" in json.dumps(final[1])
        assert "private-block" not in json.dumps(final[1])
        print(f"{wire} completed a retry and tool round trip with real curl")
        if lean:
            proof_round_trip(server, workspace, config, wire)


def proof_round_trip(server, workspace, config, wire):
    """Real Lean and curl. Only the HTTP response is scripted."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(workspace),
        "ELAN_HOME": os.environ.get("ELAN_HOME", str(Path.home() / ".elan")),
        "PROVER_CONFIG_DIR": str(config),
        "PROVER_ROOT": str(ROOT.parent),
        "PROVER_LLM_TIMEOUT": "10",
        "PROVER_NO_SESSIONS": "1",
        "PROVER_OFFLINE": "1",
    }
    receipt = workspace / f"{wire}.json"
    run = subprocess.run(
        [
            BINARY,
            "setup",
            "--offline",
            "--live",
            "--json",
            "--provider",
            "fixture",
            "--model",
            "proof-test",
            "--max-steps",
            "2",
            "--save-certificate",
            receipt,
        ],
        cwd=workspace,
        env=env,
        text=True,
        capture_output=True,
        timeout=600,
        check=False,
    )
    assert run.returncode == 0 and not run.stderr, run
    report = json.loads(run.stdout)
    assert report["ok"] and report["checker"]["ok"], report
    assert len(report["checker"]["cases"]) == 6
    proof = report["proof"]
    for key in ("verified", "seed_rejected", "replayed", "target_matched", "audited"):
        assert proof[key], proof
    assert proof["model_calls"] == 2 and proof["replies_rejected"] == 1, proof
    first, second = [
        body for _, body in server.received[wire] if body["model"] == "proof-test"
    ]
    assert "exact True.intro" in json.dumps(first) and "probe_repair" in json.dumps(
        first
    )
    assert "private-block" not in json.dumps(second) and "tools" not in second
    assert "checkLoopback" not in json.dumps([first, second])
    record = json.loads(receipt.read_text())
    assert proof["proof"] == record["source"]
    assert (
        proof["source_sha256"] == hashlib.sha256(record["source"].encode()).hexdigest()
    )
    src, ref = workspace / "Proof.lean", workspace / "Reference.lean"
    src.write_text(record["source"])
    ref.write_text(record["reference"])
    check_result = subprocess.run(
        [
            BINARY,
            "check",
            src,
            "--against",
            ref,
            "--stdlib",
            "--json",
            "--expect-certificate",
            receipt,
        ],
        cwd=workspace,
        env=env,
        text=True,
        capture_output=True,
        timeout=300,
        check=True,
    )
    assert json.loads(check_result.stdout)["verified"] and not check_result.stderr, (
        check_result
    )
    print(f"{wire} completed a bounded repair and a fresh certificate check with Lean")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--lean", action="store_true", help="also verify a repair with installed Lean"
    )
    options = parser.parse_args()
    if not shutil.which("curl"):
        raise SystemExit("Install curl to run the loopback transport test.")
    try:
        server = HTTPServer(("127.0.0.1", 0), Endpoint)
    except PermissionError as error:
        raise SystemExit(f"Loopback sockets are unavailable ({error}).") from error
    with server, tempfile.TemporaryDirectory(prefix="blood loopback ") as folder:
        server.received = {w: [] for w, _, _ in ROUTES}
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            check(server, Path(folder), options.lean)
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    main()
