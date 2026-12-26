"""Opt-in, loopback-only gateway for inspecting one pre-built Lean project."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from . import lean, mcp, sdk

_LIMIT = 128 * 1024
_MAX_REPORT = 1024 * 1024
_ALLOWED = {"check_file", "proof_steps", "diagnostics", "find_lemmas"}
_QUERY = r"^[\w.?!']+$"
_ACTIVE = ("queued", "running")


def _catalog() -> dict:
    result = sdk.capabilities()
    result["tools"] = [spec for spec in result["tools"] if spec["name"] in _ALLOWED]
    for spec in result["tools"]:
        schema = spec["inputSchema"]
        schema["properties"].pop("source", None)
        if spec["name"] == "find_lemmas":
            spec["description"] = "Search saved project imports by a single Lean name."
            schema["properties"]["query"].update(pattern=_QUERY, maxLength=256)
        if "path" not in schema["required"]:
            schema["required"].append("path")
    return result


@dataclass
class _Job:
    key: str
    digest: bytes
    sources: dict[str, str]
    revision: int = 0
    id: str = field(default_factory=lambda: uuid4().hex)
    state: str = "queued"
    cancelled: threading.Event = field(default_factory=threading.Event)
    messages: deque[str] = field(default_factory=lambda: deque(maxlen=32))
    result: dict | None = None

    def snapshot(self) -> dict:
        return {"id": self.id, "status": self.state, "progress": list(self.messages), "report": self.result,
                "sources": self.sources, "revision": self.revision}


class Service:
    """Authenticated request handler, independent of sockets for offline tests."""

    def __init__(self, workspace: Path, token: str, port: int = 8765, *, tools: list[str] | None = None):
        if not re.fullmatch(r"[!-~]{32,256}", token):
            raise ValueError("set PROVER_SERVICE_TOKEN to a random token of at least 32 ASCII characters")
        if not 1 <= port <= 65535:
            raise ValueError("expected a port between 1 and 65535")
        self._allowed = frozenset(_ALLOWED if tools is None else tools)
        if not self._allowed or not self._allowed <= _ALLOWED:
            raise ValueError("invalid service tool scope")
        self.root = workspace.resolve(strict=True)
        if self.root in (Path("/"), Path.home().resolve()) or not any(
                (self.root / name).is_file() for name in ("lakefile.toml", "lakefile.lean")):
            raise ValueError("serve requires a dedicated Lake project directory")
        self._identity = self.root.stat()
        self._stamp = self._project_stamp()
        self._auth = f"Bearer {token}".encode()
        self._host = f"127.0.0.1:{port}"
        self._lock = threading.Condition()
        self._requests: dict[str | int, _Job] = {}
        self._jobs: dict[str, _Job] = {}
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="prover-job")
        self._catalog = _catalog()
        self._catalog["tools"] = [t for t in self._catalog["tools"] if t["name"] in self._allowed]

    def close(self) -> None:
        with self._lock:
            for job in (*self._jobs.values(), *self._requests.values()):
                job.cancelled.set()
                if job.state == "queued":
                    job.state = "cancelled"
            self._lock.notify_all()
        self._pool.shutdown(cancel_futures=True)

    def _project_stamp(self) -> dict:
        if not os.path.samestat(self.root.stat(), self._identity) or self.root.resolve() != self.root:
            raise ValueError("project directory changed")
        for directory in (".lake", ".lake/prover", "tmp"):
            if (self.root / directory).is_symlink():
                raise ValueError("unsafe project scratch directory")
        stamp = {}
        for name in ("lakefile.lean", "lakefile.toml", "lean-toolchain", "lake-manifest.json"):
            path = self.root / name
            if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_size > 2 * _MAX_REPORT)):
                raise ValueError("unsafe project configuration")
            if path.is_file():
                stamp[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        return stamp

    def _validate(self, name, args) -> dict[str, str]:
        from .leantool import find_root

        if not isinstance(name, str) or name not in self._allowed:
            raise ValueError("tool not available over HTTP")
        if not isinstance(args, dict) or "source" in args or "path" not in args:
            raise ValueError("expected a saved project file")
        if error := mcp._validate_args(name, args):
            raise ValueError(error)
        if not lean.strict_sandbox() or not shutil.which("bwrap"):
            raise ValueError("HTTP calls require PROVER_SANDBOX=strict and bubblewrap")
        if self._project_stamp() != self._stamp:
            raise ValueError("pinned configuration changed")
        if name == "find_lemmas" and (len(args["query"]) > 256 or not re.fullmatch(_QUERY, args["query"])):
            raise ValueError("expected a name lookup")
        files = {}
        for key in ("path", "against"):
            if key not in args:
                continue
            path = Path(args[key])
            if path.is_absolute() or path.suffix != ".lean" or any(p.startswith(".") for p in path.parts):
                raise ValueError("expected a relative Lean file path")
            target = self.root / path
            if (target.resolve(strict=True) != target or not target.is_file()
                    or target.stat().st_size > 2 * _MAX_REPORT or find_root(target) != self.root):
                raise ValueError("file outside pinned project or too large")
            files[key] = str(target)
        if mcp._read_denied(files, self.root) or mcp._acl_denies(name, {**args, **files}, self.root):
            raise ValueError("file operation denied")
        return {key: hashlib.sha256(Path(path).read_bytes()).hexdigest() for key, path in files.items()}

    def _notify(self, job: _Job):
        job.revision += 1
        self._lock.notify_all()

    def updates(self, job_id: str, revision: int):
        """The authenticated HTTP handler sends blank heartbeat lines on idle streams."""
        with self._lock:
            job = self._jobs.get(job_id)
        if not job:
            return
        while True:
            with self._lock:
                changed = self._lock.wait_for(
                    lambda last=revision: job.revision != last or job.state not in _ACTIVE, timeout=5)
                revision = job.revision
                update = job.snapshot() if changed else None
                done = job.state not in _ACTIVE
            yield update
            if done:
                return

    def _full(self):
        return len(self._requests) + sum(j.state in _ACTIVE for j in self._jobs.values()) >= 8

    def _execute(self, job: _Job, name: str, args: dict) -> None:
        def progress(line: str) -> None:
            with self._lock:
                job.messages.append(line[:512])
                self._notify(job)

        with self._lock:
            if job.cancelled.is_set():
                job.state = "cancelled"
                self._notify(job)
                return
            job.state = "running"
        progress("started " + name)
        try:
            if self._validate(name, args) != job.sources:
                raise ValueError("source changed in queue")
            report = sdk.call(name, args, workspace=self.root, cancelled=job.cancelled.is_set,
                              progress=progress, request_id=job.id)
            if self._validate(name, args) != job.sources:
                raise ValueError("source changed during verification")
            if len(json.dumps(report, allow_nan=False)) > _MAX_REPORT:
                report = {"ok": False, "error": "report too large"}
        except Exception:  # noqa: BLE001 — terminate a failed job without exposing internal exceptions
            report = {"ok": False, "error": "project check failed"}
        with self._lock:
            if job.cancelled.is_set():
                job.state = "cancelled"
            else:
                job.result = report
                job.state = "completed" if report["ok"] else "failed"
            self._notify(job)

    def _submit(self, name, args, key: str) -> tuple[int, dict]:
        sources = self._validate(name, args)
        digest = hashlib.sha256(json.dumps([name, args, sources], sort_keys=True, allow_nan=False).encode()).digest()
        with self._lock:
            for job in self._jobs.values():
                if key and job.key == key:
                    if job.digest != digest:
                        return 409, {"error": "idempotency key already used for another request"}
                    return 200, job.snapshot()
            if self._full():
                return 429, {"error": "job queue full"}
            if len(self._jobs) >= 64:
                oldest = next(j for j in self._jobs.values() if j.state not in ("queued", "running"))
                del self._jobs[oldest.id]
            job = _Job(key, digest, sources)
            self._jobs[job.id] = job
            self._pool.submit(self._execute, job, name, args)
            return 202, job.snapshot()

    def _mcp(self, data: dict) -> tuple[int, dict | None]:
        method, rid = data.get("method"), data.get("id")
        params = data.get("params", {})
        if data.get("jsonrpc") != "2.0" or not isinstance(method, str) or not isinstance(params, dict):
            return 400, mcp._error(None, -32600, "invalid request")
        if "id" not in data:
            request_id = params.get("requestId")
            if method == "notifications/cancelled" and type(request_id) in (str, int):
                with self._lock:
                    if job := self._requests.get(request_id):
                        job.cancelled.set()
            return 202, None
        if type(rid) not in (str, int):
            return 400, mcp._error(None, -32600, "invalid request id")
        if method in ("initialize", "ping"):
            return 200, mcp._handle_message(data)
        if method == "tools/list":
            return 200, mcp._reply(rid, {"tools": self._catalog["tools"]})
        if method != "tools/call":
            return 200, mcp._error(rid, -32601, "unsupported method")
        name, args = params.get("name"), params.get("arguments")
        try:
            sources = self._validate(name, args)
        except (ValueError, OSError, RuntimeError):
            return 200, mcp._error(rid, -32602, "unavailable tool or invalid project arguments")
        with self._lock:
            if rid in self._requests or self._full():
                return 429, mcp._error(rid, -32000, "duplicate request id or job queue full")
            job = self._requests[rid] = _Job("", b"", sources)
        try:
            self._pool.submit(self._execute, job, name, args).result()
        finally:
            with self._lock:
                del self._requests[rid]
        report = job.result or {"ok": False, "error": "cancelled"}
        result = report.get("result", report)
        return 200, mcp._reply(rid, {"isError": not report["ok"], "structuredContent": result,
                                    "content": [{"type": "text", "text": json.dumps(result)}]})

    def handle(self, method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, dict | None]:
        fields = {k.lower(): v for k, v in headers.items()}
        if "origin" in fields or fields.get("host") != self._host:
            return 403, {"error": "invalid origin or host"}
        if not secrets.compare_digest(fields.get("authorization", "").encode(), self._auth):
            return 401, {"error": "bearer token required"}
        if len(body) > _LIMIT:
            return 413, {"error": "request too large"}
        if method == "GET" and path == "/v1/tools":
            return 200, self._catalog
        if method in ("GET", "DELETE") and path.startswith("/v1/jobs/"):
            job_id, _, resource = path.removeprefix("/v1/jobs/").partition("/")
            if resource not in ("", "report", "events") or (resource and method != "GET"):
                return 404, {"error": "unknown job resource"}
            with self._lock:
                job = self._jobs.get(job_id)
                if not job:
                    return 404, {"error": "unknown job"}
                if method == "DELETE" and job.state in _ACTIVE:
                    job.cancelled.set()
                if resource == "report":
                    if not job.result:
                        return 409, {"error": "report unavailable", "status": job.state}
                    return 200, job.result
                return 200, job.snapshot()
        if method != "POST":
            return 405, {"error": "method not supported"}
        if fields.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return 415, {"error": "expected application/json"}
        try:
            data = json.loads(body.decode())
            if not isinstance(data, dict):
                raise TypeError
            if path == "/mcp":
                if fields.get("mcp-protocol-version", mcp.PROTOCOL_VERSION) not in (
                        mcp.PROTOCOL_VERSION, "2025-06-18", "2025-11-25"):
                    return 400, {"error": "unsupported MCP version"}
                return self._mcp(data)
            if path == "/v1/jobs":
                key = fields.get("idempotency-key", "")
                if not re.fullmatch(r"[a-zA-Z0-9_.-]{0,128}", key):
                    raise ValueError
                return self._submit(data.get("tool"), data.get("arguments"), key)
        except (ValueError, OSError, RuntimeError, TypeError, OverflowError):
            return 400, {"error": "invalid JSON, tool or project arguments"}
        return 404, {"error": "route not found"}


def add_commands(sub) -> None:
    command = sub.add_parser("serve", help="serve read-only Lean tools on authenticated loopback HTTP")
    command.add_argument("--workspace", type=Path, required=True, help="one pre-built Lake project")
    command.add_argument("--port", type=int, default=8765)
    command.add_argument("--allow-tool", action="append", choices=sorted(_ALLOWED),
                         help="restrict this server token to these read-only tools (repeatable)")
    command.add_argument("--check", action="store_true", help="check isolation and project readiness without binding")
    command.set_defaults(fn=_serve)


class _Server(ThreadingHTTPServer):
    """Leave the HTTP loop available while one client awaits a job or requests cancellation."""

    def __init__(self, *args):
        self._slots = threading.BoundedSemaphore(16)
        super().__init__(*args)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def _handler(service: Service):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass  # never log request targets or authorization data

        def dispatch(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if (size < 0 or "Transfer-Encoding" in self.headers or
                        len({k.lower() for k in self.headers}) != len(self.headers)):
                    raise ValueError
                if size > _LIMIT:
                    status, payload = 413, {"error": "request too large"}
                else:
                    body = self.rfile.read(size)
                    if len(body) != size:
                        raise ValueError
                    status, payload = service.handle(self.command, self.path, dict(self.headers), body)
                if status == 200 and self.path.endswith("/events"):
                    self.stream(payload)
                    return
                raw = json.dumps(payload, allow_nan=False).encode() if payload is not None else b""
            except (ValueError, RecursionError):
                status, raw = 400, b'{"error":"invalid request"}'
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if status == 401:
                self.send_header("WWW-Authenticate", 'Bearer realm="lean-prover"')
            if status == 405 and self.path == "/mcp":
                self.send_header("Allow", "POST")
            self.end_headers()
            self.wfile.write(raw)

        def stream(self, snapshot):
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                self.wfile.write(json.dumps(snapshot).encode() + b"\n")
                if snapshot["status"] in _ACTIVE:
                    for event in service.updates(snapshot["id"], snapshot["revision"]):
                        self.wfile.write((json.dumps(event).encode() if event else b"") + b"\n")
            except OSError:
                pass  # stream closed; the job stays available to poll or cancel

        do_GET = do_DELETE = do_POST = dispatch

    return Handler


def _serve(args: argparse.Namespace) -> int:
    if not lean.strict_sandbox() or not shutil.which("bwrap"):
        raise ValueError("serve requires PROVER_SANDBOX=strict and bubblewrap (bwrap)")
    service = Service(args.workspace, os.getenv("PROVER_SERVICE_TOKEN", ""), args.port,
                      tools=getattr(args, "allow_tool", None))
    try:
        # Test actual mounts, private scratch and network isolation before accepting jobs.
        probe = ('test ! -w . && test -w tmp && test -w .lake && test -w /tmp && '
                 'test -z "$PROVER_SERVICE_TOKEN" && '
                 'test -r /proc/net/dev && ! grep -Ev "^(Inter| face| *lo:)" /proc/net/dev | grep -q :')
        code, _, _ = lean.run_group(["/bin/sh", "-ec", probe], service.root, 10)
        if code:
            raise ValueError("strict sandbox probe failed, check Bubblewrap and user namespaces")
        if getattr(args, "check", False):
            code, _, _ = lean.run_group(["lake", "env", "lean", "--version"], service.root, 45)
            if code:
                raise ValueError("Lean failed in the strict sandbox, check the pinned toolchain and project build")
            print(json.dumps({"ok": True, "sandbox": "strict", "tools": sorted(service._allowed), "listening": False}))
            return 0
        with _Server(("127.0.0.1", args.port), _handler(service)) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        service.close()
    return 0
