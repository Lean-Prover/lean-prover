"""Trusted workspace client. No model or remote service is used by default."""
from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from .modules import CONFIG_FILES, PROJECT_FILES, Snapshot, current, local_inputs
from .modules import signal as file_signal
from .report import _fresh_report, _matches, digest, matches_dependent_reply
from .toolchain import PIN, read_pin

if TYPE_CHECKING:
    from .session import Inspection


class EngineError(RuntimeError):
    """Unavailable tool, unsafe operation or invalid reply."""


class Cancelled(EngineError):
    pass


class Timeout(EngineError):
    pass


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite number in JSON.")
    return number


def _unique(items: list[tuple[str, object]]) -> dict:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Duplicate field in JSON.")
    return obj


def strict_json(raw: bytes | str):
    """Read a single JSON value without ambiguous keys or non-finite numbers."""
    return json.loads(raw, parse_float=_finite, parse_constant=_finite, object_pairs_hook=_unique)


def _project_hashes(root: Path, *, settings: bool = False) -> dict[str, str]:
    names = PROJECT_FILES if settings else CONFIG_FILES
    inputs = {}
    for name in names:
        path = root / name
        if path.is_file() and path.resolve().is_relative_to(root):
            inputs[name] = digest(path.read_bytes())
    return inputs


def project_identity(root: Path) -> str:
    return digest(json.dumps(_project_hashes(root, settings=True), sort_keys=True))


def _terminate(process: subprocess.Popen) -> None:
    if process.poll() is None:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
    process.wait()


class Engine:
    """Use with operator-approved local projects or inside an isolated worker.

    Trust comes from the host application. It cannot be asserted by the contents
    of a project, by an imported proof or by the response to a model request.
    """
    def __init__(self, root: Path, executable: str = "prover", *, trusted: bool = False,
                 timeout: float = 120, cancelled: Callable[[], bool] = lambda: False,
                 env: dict[str, str] | None = None, inspection: Inspection | None = None):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir() or self.root == self.root.parent:
            raise EngineError("Select a project directory.")
        self.env = dict(os.environ if env is None else env)
        # Application and Cloud secrets never belong to project processes.
        for private in ("LP_CLOUD_API_KEY", "LP_API_KEY", "LP_DATABASE",
                        "LP_GITHUB_FIXTURE_SECRET", "LP_STRIPE_TEST_WEBHOOK_SECRET"):
            self.env.pop(private, None)
        self.executable = shutil.which(executable, path=self.env.get("PATH")) or ""
        if self.executable:
            self.executable = str(Path(self.executable).resolve())
        self.trusted = trusted
        self.timeout = timeout
        self.cancelled = cancelled
        self.inspection = inspection
        # Private, process-local observations. Never copied into a portable
        # certificate or accepted from a remote source.
        self.checked_inputs: Snapshot = {}
        self.inspected_inputs: Snapshot = {}

    def _guard(self) -> None:
        if not self.trusted:
            raise EngineError("Trust this project before running Lean or Lake. Projects can execute code.")
        if not self.executable:
            raise EngineError("Install the native prover or choose its executable.")
        if self.cancelled():
            raise Cancelled("Cancelled.")

    def path(self, name: str, *, require: bool = True) -> Path:
        rel = Path(name)
        if (not name or "\0" in name or rel.is_absolute() or ".." in rel.parts
                or rel.suffix != ".lean" or any(p.startswith(".") for p in rel.parts)):
            raise EngineError("Select a project-relative Lean source file.")
        path = self.root / rel
        if (path.resolve() != path or not path.parent.is_dir()
                or (require and not path.is_file())):
            raise EngineError("Choose an existing file inside the project. Links are excluded.")
        return path

    def _revision(self, source: Path) -> tuple:
        """In-process identity. Even same-byte saves can supersede a pending operation."""
        return (file_signal(source), file_signal(Path(self.executable)),
                *(file_signal(self.root / name) for name in PROJECT_FILES))

    def _project(self, source: Path) -> None:
        """Lake walks up the tree. Trust applies only to the selected project."""
        for folder in source.parents:
            markers = [folder / name for name in ("lakefile.lean", "lakefile.toml")]
            if any(p.is_symlink() for p in markers):
                raise EngineError("Open a project with a regular Lake configuration file.")
            if any(p.is_file() for p in markers):
                if folder != self.root:
                    raise EngineError("Open and trust the nested Lake project separately.")
                return
            if folder == self.root:
                break
        raise EngineError("Select the Lake project root or request a standalone check.")

    def command(self, args: list[str], data: str = "", *, model: bool = False,
                pin: str | None = None) -> tuple[int, dict]:
        self._guard()
        env = dict(self.env)
        if not model:
            env.update(PROVER_OFFLINE="1", PROVER_NO_MODEL="1")
        if pin:
            if env.get("PROVER_SPEC_SHA256") not in (None, "", pin):
                raise EngineError("The operator's approved specification digest does not match.")
            env["PROVER_SPEC_SHA256"] = pin
        deadline = time.monotonic() + self.timeout
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            try:
                proc = subprocess.Popen(
                    [self.executable, *args], cwd=self.root, stdin=subprocess.PIPE, stdout=stdout,
                    stderr=stderr, env=env, start_new_session=os.name == "posix",
                )
            except OSError as exc:
                raise EngineError("Cannot start the native prover.") from exc
            try:
                pending = data.encode()
                while True:
                    if self.cancelled():
                        raise Cancelled("Cancelled.")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise Timeout("The prover reached its deadline.")
                    if stdout.tell() > 16_777_216 or stderr.tell() > 1_048_576:
                        raise EngineError("Checker output exceeds the safe display size.")
                    try:
                        proc.communicate(pending, timeout=min(remaining, 0.1))
                        break
                    except subprocess.TimeoutExpired:
                        pending = None
            finally:
                if proc.poll() is None:
                    _terminate(proc)
                if proc.stdin:
                    proc.stdin.close()
            if self.cancelled():
                raise Cancelled("Cancelled.")
            stdout.seek(0)
            raw = stdout.read(16_777_217)
            if len(raw) > 16_777_216:
                raise EngineError("Checker reply exceeds the safe display size.")
            try:
                reply = strict_json(raw)
                if not isinstance(reply, dict):
                    raise TypeError()
            except (ValueError, TypeError, RecursionError) as exc:
                stderr.seek(0)
                detail = stderr.read(1800).decode(errors="replace").strip()
                raise EngineError(detail or "Invalid reply from the native prover.") from exc
            return proc.returncode, reply

    def call(self, name: str, arguments: dict, *, model_flags: tuple[str, ...] = ()) -> dict:
        self._guard()
        if name in ("build_project", "project_status"):
            if arguments.get("path", ".") != ".":
                raise EngineError("Select the trusted Lake root for a project operation.")
            self._project(self.root / "Main.lean")
        elif "path" in arguments:
            self._project(self.path(arguments["path"]))
        if "against" in arguments:
            self._project(self.path(arguments["against"]))
        flags = list(model_flags) if model_flags else ["--offline", "--no-model"]
        code, envelope = self.command(["call", name, "-", *flags],
                                      json.dumps(arguments), model=bool(model_flags))
        if code or envelope.get("ok") is not True or envelope.get("tool") != name:
            raise EngineError(str(envelope.get("error") or "The prover declined the operation.")[:4096])
        result = envelope.get("result")
        if not isinstance(result, dict):
            raise EngineError("Unexpected tool result.")
        return result

    @contextmanager
    def _branch(self, path: str, source: str) -> Iterator[str]:
        """The native steps and check operations read files. Never replace a user's buffer."""
        self._guard()
        parent = self.path(path, require=False).parent
        fd, name = tempfile.mkstemp(dir=parent, prefix="ProverBranch", suffix=".lean")
        branch = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(source.encode())
            mark = file_signal(branch)
            yield branch.relative_to(self.root).as_posix()
            if mark is None or file_signal(branch) != mark or branch.read_bytes() != source.encode():
                raise EngineError("A temporary proof branch changed during compilation.")
        finally:
            branch.unlink(missing_ok=True)

    def verify(self, path: str, source: str, specification: str, *, revision: str = "",
               standalone: bool = False, assumptions: frozenset[str] = frozenset()) -> dict:
        """No stored or downloaded boolean can enter this verdict path."""
        self.checked_inputs = {}
        self._guard()
        if not specification.strip():
            raise EngineError("Pin a separate, trusted theorem specification before checking.")
        original = self.path(path, require=False)
        if not standalone:
            self._project(original)
            if read_pin(self.root) != PIN:
                raise EngineError(f"Verification requires a regular lean-toolchain file pinned to {PIN}.")
        started = self._revision(original)
        before = original.read_bytes() if original.exists() else None
        environment = project_identity(self.root)
        project = None if standalone else _project_hashes(self.root)
        start = time.monotonic()
        # Standalone checks run against the standard library. In a Lake
        # workspace, a change to a local dependency can invalidate a result
        # even when the open editor buffer and Lake settings are unchanged.
        def watch(observe=None):
            return None if standalone else local_inputs(
                self.root, source, specification, self._guard, observe=observe
            )

        dependencies = watch(self.checked_inputs)
        with self._branch(path, source) as candidate, self._branch(path, specification) as reference:
            args = ["check", candidate, "--against", reference, "--json",
                    "--timeout", str(max(1, int(self.timeout)))]
            if standalone:
                args.append("--stdlib")
            status, raw = self.command(args, pin=digest(specification))
        after = original.read_bytes() if original.is_file() and not original.is_symlink() else None
        report = _fresh_report(
            raw, source, specification, returncode=status, environment=environment, revision=revision,
            duration_ms=round(1000 * (time.monotonic() - start)), assumptions=assumptions, project=project,
            changed=(started != self._revision(original) or before != after or project_identity(self.root) != environment
                     or watch() != dependencies or not current(self.root, self.checked_inputs)),
        )
        if dependencies is not None:
            report["local_sources_sha256"] = dependencies[0]
        return report

    def review_dependents(self, path: str, candidate: str, base: str) -> list[dict]:
        """Review a saved file and its built dependents. This never establishes a theorem."""
        self._guard()
        if read_pin(self.root) != PIN:
            raise EngineError("Check the pinned Lean version before reviewing dependent files.")
        project = _project_hashes(self.root)
        if digest(self.path(path).read_bytes()) != base:
            raise EngineError("The selected file changed before dependent review.")
        result = self.call("review_patch", {"path": path, "source": candidate, "base_sha256": base, "dependents": True})
        rows = result.get("files")
        if (result.get("ok") is not True or result.get("scope") != "built_dependents"
                or result.get("written") is not False or not isinstance(rows, list)):
            raise EngineError("The review did not cover the requested built dependents.")
        observed: Snapshot = {}
        summaries = []
        modules = set()
        try:
            for row in rows:
                self._guard()
                name, module = row["path"], row["module"]
                if (not isinstance(module, str) or not module or module in modules or name in observed
                        or row["dependent"] is not (name != path)):
                    raise EngineError("Unexpected dependent file or module.")
                modules.add(module)
                file = self.path(name)
                self._project(file)
                observed[name] = file_signal(file)
                original = file.read_bytes().decode("utf-8")
                source = original if name != path else candidate
                check = row["check"]
                if (observed[name] is None or (name == path and digest(original) != base)
                        or digest(source) != row["sha256"]
                        or not (matches_dependent_reply(check, source) if name != path
                                else _matches(check, source, original, frozenset()))
                        or check["certificate"]["environment"]["project_sha256"] != project):
                    raise EngineError("Incomplete or stale evidence for a dependent module.")
                summaries.append({key: row[key] for key in ("path", "module", "dependent", "sha256")}
                                 | {"certificate": check["certificate"]})
        except (KeyError, AttributeError, ValueError, TypeError, RecursionError) as exc:
            raise EngineError("Malformed evidence for a dependent module.") from exc
        if (path not in observed or project != _project_hashes(self.root) or not current(self.root, observed)
                or not current(self.root, self.checked_inputs)):
            raise EngineError("The project changed during dependent review.")
        self.checked_inputs.update({name: mark for name, mark in observed.items() if name != path})
        return summaries

    def inspect(self, path: str, source: str, line: int, column: int,
                action: str = "goals", **options) -> dict:
        self._guard()
        file = self.path(path)
        self._project(file)
        started = self._revision(file)
        base = digest(file.read_bytes())
        if not self.inspection:
            self.inspected_inputs = {}
            local_inputs(self.root, source, "", self._guard, observe=self.inspected_inputs)
        args = {**options, "path": path, "line": line, "column": column, "action": action,
                "source": source, "base_sha256": base}
        result = self.inspection.query(self, args) if self.inspection else self.call("inspect_position", args)
        if self._revision(file) != started or not current(self.root, self.inspected_inputs):
            raise EngineError("Discarded analysis after a project change.")
        if result.get("sha256") != digest(source) or result.get("action") != action:
            raise EngineError("Discarded language server reply for a different document.")
        return result

    def steps(self, path: str, source: str) -> list[dict]:
        self._guard()
        file = self.path(path, require=False)
        self._project(file)
        started = self._revision(file)
        self.inspected_inputs = {}
        local_inputs(self.root, source, "", self._guard, observe=self.inspected_inputs)
        with self._branch(path, source) as name:
            proofs = self.call("proof_steps", {"path": name}).get("proofs")
        if self._revision(file) != started or not current(self.root, self.inspected_inputs):
            raise EngineError("Discarded proof steps after a project change.")
        if not isinstance(proofs, list):
            raise EngineError("No Lean trace was returned.")
        return proofs
