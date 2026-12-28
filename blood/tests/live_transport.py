"""Send real curl requests to a temporary HTTP server on the loopback interface."""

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
        if len(history) == 1:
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


def check(server, workspace):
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


def main():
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
            check(server, Path(folder))
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    main()
