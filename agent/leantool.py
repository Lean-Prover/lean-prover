"""Run Lean inside the project that owns a file.

``prove`` always works in the bundled ``lean/`` project. The file commands
(``fill``, ``check``, ``disprove``, ``shorten``) work on the user's own files, so
they need that project's Lean version, options and dependencies. This module
finds the project, asks Lake for its settings, and runs our helper program
``leantools/ProverTool.lean`` there.

Everything we write goes to ``.lake/prover/`` inside the project: Lake's own
build folder, ignored by git and writable under ``PROVER_SANDBOX``.
"""

from __future__ import annotations

import atexit
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .lean import busy, child_env, kill_group, run_group, sandbox_cmd, strict_sandbox
from .proofkit.modules import Signal, signal
from .proofkit.toolchain import layout_files, managed_bin, read_pin

TOOL = Path(__file__).resolve().parent / "leantools" / "ProverTool.lean"
_LAKEFILES = ("lakefile.toml", "lakefile.lean")
PLAIN_SETUP = {"isModule": False, "importArts": {}, "dynlibs": [], "plugins": [], "options": {}}
_lock = threading.Lock()
_projects: dict[tuple, Project] = {}
_generations: dict[Path, int] = {}


class LeanToolError(RuntimeError):
    """Lean could not be used here. The message says what to do about it."""


class LeanCrash(LeanToolError):
    """Lean died of the request."""


class LeanTimeout(LeanToolError):
    """Lean works here, but this file took too long."""


@dataclass(frozen=True, slots=True)
class Project:
    """A Lake project, ready to run its own version of Lean."""

    root: Path
    env: dict[str, str]
    lean: str
    transient: bool = False

    def run(self, args: list[str], timeout: float,
            extra_path: Path | None = None) -> tuple[int, str, str]:
        env = dict(self.env)
        if extra_path is not None:
            env["LEAN_PATH"] = os.pathsep.join(filter(None, [str(extra_path), env.get("LEAN_PATH", "")]))
        return run_group([self.lean, *args], self.root, timeout, env)

    def own_modules(self) -> list[str]:
        """How the names of the project's own modules start, such as `Demo` for `Demo.Basic`."""
        folders = [self.root, *(d for d in self._folders() if any(d.glob("*.lean")))]
        return sorted({*(f.stem for d in folders for f in d.glob("*.lean")), *(d.name for d in folders[1:])})

    def source(self, module: str) -> Path | None:
        """The file of a module of the project, of a package that it uses, or of Lean itself."""
        path = Path(*module.split(".")).with_suffix(".lean")
        others = [*sorted((self.root / ".lake" / "packages").glob("*")), Path(self.lean).parents[1] / "src" / "lean"]
        return next((f for d in (self.root, *self._folders(), *others) if (f := d / path).is_file()), None)

    def sources(self) -> dict[Path, list[str]]:
        """The Lean files of the project, with the names each one could have as a module."""
        found = {}
        for folder, inner, files in os.walk(self.root):
            inner[:] = sorted(d for d in inner if not d.startswith(".") and d not in ("lake-packages", "build", "tmp"))
            for file in sorted(files):
                if file.endswith(".lean") and file not in _LAKEFILES:
                    path = Path(folder, file)
                    parts = path.relative_to(self.root).with_suffix("").parts
                    found[path] = [".".join(parts[i:]) for i in range(len(parts))]
        return found

    def compiled(self) -> dict[str, list[Path]]:
        """The modules of the project that were built, with the files Lean made of each."""
        base = self.root / ".lake" / "build" / "lib" / "lean"
        return {".".join(f.relative_to(base).with_suffix("").parts):
                [f, *(more for part in ("server", "private") if (more := f.with_name(f"{f.name}.{part}")).exists())]
                for f in sorted(base.rglob("*.olean"))}

    def manifest(self) -> str:
        """Which revision of every package the project uses."""
        try:
            return (self.root / "lake-manifest.json").read_text(encoding="utf-8")
        except OSError:
            return ""

    def states(self, modules: Iterable[str]) -> dict[str, str]:
        """Those of the modules that can change, with the time they were compiled: the
        project's own, and those of packages in a folder nearby."""
        near: list[str] = []
        with suppress(ValueError, AttributeError):
            near = [p["dir"] for p in json.loads(self.manifest() or "{}").get("packages", []) if p.get("type") == "path"]
        found = {}
        for folder in (self.root / d / ".lake" / "build" / "lib" / "lean" for d in (".", *near)):
            with suppress(OSError):
                begin = {f.name.partition(".")[0] for f in folder.iterdir()}
                for m in modules:
                    path = m.replace("«", "").replace("»", "")
                    if path.partition(".")[0] in begin:
                        with suppress(OSError):
                            found[m] = str((folder / f"{path.replace('.', '/')}.olean").stat().st_mtime_ns)
        return found

    def _folders(self) -> list[Path]:
        try:
            return sorted(d for d in self.root.iterdir() if d.is_dir() and not d.name.startswith((".", "lake-packages", "build")))
        except OSError:
            return []

    @contextmanager
    def workdir(self) -> Iterator[Path]:
        """A scratch folder that is gone afterwards."""
        base = self.root / ".lake" / "prover"
        base.mkdir(parents=True, exist_ok=True)
        for old in base.glob("run-*"):        # left behind by a run that was killed
            try:
                if time.time() - old.stat().st_mtime > 86_400:
                    shutil.rmtree(old, ignore_errors=True)
            except OSError:
                pass
        with tempfile.TemporaryDirectory(prefix="run-", dir=base, ignore_cleanup_errors=True) as tmp:
            yield Path(tmp)


def bundled_root() -> Path:
    """The project shipped with prover, which has Mathlib."""
    from .prover_loop import _resolve_lean_dir

    return _resolve_lean_dir()


def find_root(path: Path) -> Path:
    """The Lake project a file belongs to; the bundled one for loose files."""
    for folder in path.resolve().parents:
        if any((folder / name).exists() for name in _LAKEFILES):
            return folder
    return bundled_root()


@dataclass(frozen=True)
class _ToolchainState:
    selection: tuple[str | None, ...]
    private: Path | None
    runtime: tuple[Signal, ...]


def _toolchain_state(root: Path) -> _ToolchainState:
    """In-memory observations for Lake and in-flight verification."""
    selection = tuple(os.getenv(key) for key in (
        "PATH", "HOME", "ELAN_HOME", "ELAN_TOOLCHAIN", "LEAN", "LEAN_PATH", "LEAN_SRC_PATH",
        "LEAN_SYSROOT", "LAKE", "LAKE_HOME", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "PROVER_CONFIG_DIR",
    ))
    private = None if strict_sandbox() else managed_bin(read_pin(root))
    inputs = (*layout_files(private), private.parent / "PROVER-ARCHIVE") if private else ()
    return _ToolchainState(selection, private, tuple(signal(path) for path in inputs))


def _configuration(root: Path) -> tuple[_ToolchainState, tuple]:
    state = []
    for name in (*_LAKEFILES, "lake-manifest.json", "lean-toolchain"):
        try:
            info = (root / name).stat()
            state.append((name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        except FileNotFoundError:
            pass
    return _toolchain_state(root), tuple(state)


def build_state(root: Path) -> tuple:
    """Identity of locally compiled imports, including external Lake rebuilds."""
    artifacts = hashlib.sha256()
    base = root / ".lake/build/lib/lean"
    for directory, inner, files in os.walk(base):
        inner.sort()
        for name in sorted(files):
            if name.endswith((".olean", ".olean.private", ".olean.server", ".ir")):
                path = Path(directory, name)
                stat = path.stat()
                identity = (path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                artifacts.update(str(identity).encode())
    with _lock:
        generation = _generations.get(root, 0)
    return generation, _configuration(root), artifacts.digest()


def invalidate_project(root: Path) -> None:
    """Forget workers and Lake settings for one project, even after a partial build."""
    with _changed:
        _generations[root] = _generations.get(root, 0) + 1
        for key in list(_projects):
            if key[0] == root:
                del _projects[key]
        retired = [h for h in _idle if h.key[0] == root]
        for helper in retired:
            _idle.remove(helper)
        for helper in _busy:
            if helper.key[0] == root:
                helper.retired = True
        _changed.notify_all()
    for helper in retired:
        helper.close()


_worker_setup: ContextVar[tuple[Path, Project, dict] | None] = ContextVar("worker_setup", default=None)


@contextmanager
def worker_setup(path: Path, project: Project, setup: dict):
    """Use a worker's private build for this one file across SDK and review calls."""
    token = _worker_setup.set((path, project, setup))
    try:
        yield
    finally:
        _worker_setup.reset(token)


def open_project(path: Path) -> Project:
    """Ask Lake how to run Lean for `path`. Cached until the project changes."""
    if (worker := _worker_setup.get()) and worker[0] == path.resolve():
        return worker[1]
    root = find_root(path)
    tools, files = _configuration(root)
    with _lock:
        key = (root, tools, files, strict_sandbox(), _generations.get(root, 0))
        if key in _projects:
            return _projects[key]
    if not root.is_dir():
        raise LeanToolError(f"no Lean project found for {path}")
    code, out, err = run_group(["lake", "env"], root, 180)
    env = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if code != 0 or not env.get("LEAN"):
        if "failed to launch" in err:
            raise LeanToolError("`lake` was not found: install Lean from https://lean-lang.org/install/")
        raise LeanToolError(f"Lake could not open the project in {root}:\n{err.strip()[-1500:]}")
    if _toolchain_state(root) != tools:
        raise LeanToolError("toolchain changed while opening the project, retry")
    if tools.private and Path(env["LEAN"]) != tools.private / "lean":
        raise LeanToolError("Lake selected a different compiler from the managed installation")
    project = Project(root, child_env({**os.environ, **env}), env["LEAN"])
    with _lock:
        if _generations.get(root, 0) != key[-1]:
            raise LeanToolError("project rebuilt while opening, retry")
        _projects[key] = project
    return project


def file_setup(project: Project, path: Path) -> dict:
    """The options and plugins Lake would compile `path` with.

    Also makes sure its imports are built. Slow in a project with Mathlib, so
    ask once per command. The bundled project uses no special options.
    """
    if (worker := _worker_setup.get()) and worker[1] is project and worker[0] == path.resolve():
        return worker[2]
    if project.root == bundled_root():
        return dict(PLAIN_SETUP)
    code, out, err = run_group(["lake", "setup-file", str(path.resolve()), "--no-build"], project.root, 300)
    for line in out.splitlines():
        if code == 0 and line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                break
    if "no-build" in err or "out-of-date" in err or code == 3:
        raise LeanToolError(f"the files {path.name} imports are not built yet: "
                            f"run `lake build` in {project.root} first")
    raise LeanToolError(f"Lake could not set up {path.name}:\n{(err or out).strip()[-1500:]}")


_UNBUILT_RE = re.compile(r"unknown module prefix '([^']+)'|object file '[^']+' of module (\S+) does not exist")


def _plain(text: str, root: Path) -> str:
    """Lean lists every folder it looked in when an import is missing: say what to do instead."""
    missing = _UNBUILT_RE.search(text)
    return (f"`{missing[1] or missing[2]}` is imported but not built: run `lake build` in {root}. "
            "A new library also needs an entry in the lakefile.") if missing else text


@dataclass(frozen=True, slots=True)
class Compiled:
    """The result of compiling one file: messages, and whether it succeeded."""

    ok: bool
    messages: list[dict]

    def errors(self) -> list[dict]:
        return [m for m in self.messages if m["severity"] == "error"]


def compile_file(project: Project, source: Path, setup: dict, module: str, out_dir: Path,
                 timeout: float) -> Compiled:
    """Compile `source` to ``<out_dir>/<module>.olean`` with Lean itself."""
    make_room()
    plan = {**setup, "name": module}
    plan.pop("package", None)
    setup_file = out_dir / f"{module}.setup.json"
    setup_file.write_text(json.dumps(plan), encoding="utf-8")
    code, out, err = project.run(
        ["--json", f"--root={source.parent}", f"--setup={setup_file}", "-o", str(out_dir / f"{module}.olean"), str(source)], timeout)
    messages = []
    for line in out.splitlines():
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(m, dict) and "severity" in m:
            pos = m.get("pos") or {}
            messages.append({"severity": m["severity"], "line": pos.get("line", 0),
                             "col": pos.get("column", 0), "text": _plain(m.get("data", ""), project.root)})
    if code != 0 and not any(m["severity"] == "error" for m in messages):
        messages.append({"severity": "error", "line": 0, "col": 0,
                         "text": (err or out).strip()[-1500:] or f"Lean stopped with exit code {code}"})
    return Compiled(code == 0 and not any(m["severity"] == "error" for m in messages), messages)


def _cache_dir() -> Path:
    from .paths import ProverPaths

    return ProverPaths().config_dir / "cache" / "leantool"


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Let one process at a time through."""
    if os.name == "nt":
        yield
        return
    import fcntl

    with path.open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _tool_dir(project: Project) -> Path:
    """Separate compiled helpers and resident processes when a runtime changes."""
    compiler = Path(project.lean).resolve()
    inputs = (compiler, *layout_files(compiler.parent))
    runtime = [(str(path), signal(path)) for path in dict.fromkeys(inputs)]
    identity = json.dumps([project.lean, read_pin(project.root), runtime]).encode()
    stamp = hashlib.sha256(TOOL.read_bytes() + identity).hexdigest()[:20]
    # Strict workers cannot access the user's cache or write artifacts to it.
    local = project.root / ".lake" / "prover" / stamp
    if not strict_sandbox():
        try:
            return _compile_tool(project, _cache_dir() / stamp)
        except OSError as exc:
            # Agent runners often mount HOME read-only and allow writes only in the project.
            if exc.errno not in (errno.EROFS, errno.EACCES, errno.EPERM):
                raise
    return _compile_tool(project, local)


def _compile_tool(project: Project, home: Path) -> Path:
    olean = home / "ProverTool.olean"
    if olean.exists():
        return home
    home.mkdir(parents=True, exist_ok=True)
    with file_lock(home / ".lock"):
        if olean.exists():                    # another process was faster
            return home
        (home / "Run.lean").write_text("import ProverTool\n", encoding="utf-8")
        partial = home / f"partial-{os.getpid()}.olean"
        # Legacy sandboxes cannot write to the user cache. Strict mode always
        # runs the project's compiler inside its own namespace.
        code, out, err = run_group([project.lean, f"--root={TOOL.parent}", "-o", str(partial), str(TOOL)],
                                   project.root, 600, project.env, sandbox="off")
        if code != 0:
            partial.unlink(missing_ok=True)
            raise LeanToolError(f"prover's Lean helper does not work with this Lean version "
                                f"({project.lean}):\n{(out + err).strip()[:1500]}")
        partial.replace(olean)
    return home


# ---- helpers that stay open ----
#
# Loading Mathlib takes longer than most requests. A helper keeps the imports of
# one file loaded and answers request after request. Only searching happens there:
# a finished proof is always checked again in a fresh process.

MAX_HELPERS = 3
HELPER_MEMORY = 4.5          # GB: Mathlib takes 2, the index `exact?` builds almost as much again
MAX_REQUESTS = 80            # then start afresh, before memory adds up,
MAX_MEMORY = 7               # and also after a problem that took this many GB: only the end of the process frees them
IDLE_SECONDS = 600


class _Helper:
    """One `ProverTool --serve` process."""

    def __init__(self, project: Project, home: Path) -> None:
        path = os.pathsep.join(filter(None, [str(home), project.env.get("LEAN_PATH", "")]))
        self.key = (project.root, home)
        self.retired = False
        self.requests = 0
        self.process = subprocess.Popen(
            sandbox_cmd([project.lean, "--run", str(home / "Run.lean"), "--serve"], project.root), cwd=project.root,
            env=child_env({**project.env, "LEAN_PATH": path}), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", start_new_session=True)

    def ask(self, asked: Path, answered: Path, timeout: float) -> bool:
        """Have one request answered. False when the process did not survive it."""
        self.requests += 1
        clock = threading.Timer(timeout, self.close)
        clock.daemon = True
        clock.start()
        try:
            self.process.stdin.write(f"{asked}\t{answered}\n")
            self.process.stdin.flush()
            return any(line.strip() == "answered" for line in self.process.stdout)
        except (OSError, ValueError):
            return False
        finally:
            clock.cancel()

    def close(self) -> None:
        kill_group(self.process)
        for stream in (self.process.stdin, self.process.stdout):
            with suppress(OSError, ValueError):
                stream.close()
        with suppress(subprocess.TimeoutExpired):
            self.process.wait(5)


_idle: list[_Helper] = []
_busy: set[_Helper] = set()
_changed = threading.Condition(_lock)       # a helper finished its work or was closed


def _gigabytes(file: str, field: str) -> float:
    with open(file, encoding="utf-8") as fh:
        return next(int(line.split()[1]) / 1e6 for line in fh if line.startswith(field + ":"))


def _memory_left() -> float:
    """GB for one more helper, once those already open have grown to full size."""
    opened = [*_idle, *_busy]
    try:
        free = _gigabytes("/proc/meminfo", "MemAvailable")
    except (OSError, StopIteration):        # not Linux: count on half of all memory
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2e9 - HELPER_MEMORY * len(opened)
    for helper in opened:
        with suppress(OSError, StopIteration):
            free -= max(0.0, HELPER_MEMORY - _gigabytes(f"/proc/{helper.process.pid}/status", "RssAnon"))
    return free


def _borrow(project: Project, home: Path) -> _Helper | None:
    """An idle helper for this project, a new one if there is room for it, else
    the next one that finishes its work: too many would exhaust the memory."""
    # A warm helper may already have the original module with the same name loaded.
    if project.transient or os.name == "nt" or os.environ.get("PROVER_LEAN_SERVER", "1") == "0":
        return None
    state = build_state(project.root)
    spare = None
    with _changed:
        while True:
            if _generations.get(project.root, 0) != state[0]:
                raise LeanToolError("project rebuilt while waiting for Lean, retry")
            helper = next((h for h in _idle if h.key == (project.root, home) and h.state == state), None)
            if helper is not None:
                _idle.remove(helper)
                break
            opened = len(_idle) + len(_busy)
            if opened and (opened >= MAX_HELPERS or _memory_left() < HELPER_MEMORY):
                if not _idle:
                    _changed.wait()
                    continue
                spare = _idle.pop(0)        # it serves another project
            try:
                helper = _Helper(project, home)
                helper.state = state
            except OSError:
                helper = None
            break
        if helper is not None:
            _busy.add(helper)
    if spare is not None:
        spare.close()
    return helper


def _worn(helper: _Helper) -> bool:
    """Is a fresh process better than using this one again?"""
    try:
        return helper.requests >= MAX_REQUESTS or _gigabytes(f"/proc/{helper.process.pid}/status", "RssAnon") > MAX_MEMORY
    except (OSError, StopIteration):        # not Linux, or it has just ended
        return False


def _give_back(helper: _Helper, usable: bool) -> None:
    usable = usable and not _worn(helper)
    with _changed:
        _busy.discard(helper)
        usable = usable and not getattr(helper, "retired", False)
        if usable:
            _idle.append(helper)
        _changed.notify_all()
    if not usable:
        helper.close()
        return
    asked = helper.requests

    def retire() -> None:
        with _lock:
            if helper not in _idle or helper.requests != asked:
                return
            _idle.remove(helper)
        helper.close()

    timer = threading.Timer(IDLE_SECONDS, retire)
    timer.daemon = True
    timer.start()


def make_room() -> None:
    """End the helpers that wait for work when memory is short, because Lean is
    about to load all imports once more beside them."""
    with _changed:
        spare = _idle[:] if _memory_left() < HELPER_MEMORY else []
        for helper in spare:
            _idle.remove(helper)
        _changed.notify_all()
    for helper in spare:
        helper.close()


@atexit.register
def close_helpers() -> None:
    """End all helper processes."""
    with _changed:
        helpers = [*_idle, *_busy]
        _idle.clear()
        _busy.clear()
        _changed.notify_all()
    for helper in helpers:
        helper.close()


def _ask_helper(project: Project, home: Path, asked: Path, answered: Path, timeout: float) -> bool:
    """Let an open helper answer. False when a process of its own has to do it."""
    timeout *= busy()
    for _ in range(2):
        helper = _borrow(project, home)
        if helper is None:
            return False
        survived, start = False, time.monotonic()
        try:
            survived = helper.ask(asked, answered, timeout)
        finally:
            _give_back(helper, survived and '"other imports"' not in _head(answered))
        if survived and '"other imports"' not in _head(answered):
            return True
        if time.monotonic() - start >= timeout:
            raise LeanTimeout(f"Lean did not answer within {timeout:.0f} s")
        if not survived:
            return False
    return False


def _head(path: Path) -> str:
    try:
        with path.open(encoding="utf-8") as fh:
            return fh.read(60)
    except OSError:
        return ""


def unfinished(log: str | None) -> list[tuple[int, str]]:
    """The attempts of a scan that started and did not end, the newest last."""
    try:
        lines = Path(log).read_text(encoding="utf-8").splitlines() if log else []
    except OSError:
        return []
    running = []
    for line in lines:
        with suppress(json.JSONDecodeError, ValueError):
            mark, *attempt = json.loads(line)
            running.append(tuple(attempt)) if mark == "start" else running.remove(tuple(attempt))
    return running


def call(project: Project, request: dict, workdir: Path, timeout: float,
         extra_path: Path | None = None) -> dict:
    """Send one request to the helper program and return its answer."""
    home = _tool_dir(project)
    asked, answered = workdir / "request.json", workdir / "response.json"
    asked.write_text(json.dumps(request), encoding="utf-8")
    answered.unlink(missing_ok=True)
    code, out, err = 0, "", ""
    helped = request["command"] in ("scan", "names", "signatures") and _ask_helper(project, home, asked, answered, timeout)
    if not helped and unfinished(request.get("log")):
        raise LeanCrash("Lean stopped before answering")       # it would do so again
    if not helped:
        answered.unlink(missing_ok=True)
        path = home if extra_path is None else Path(f"{home}{os.pathsep}{extra_path}")
        code, out, err = project.run(["--run", str(home / "Run.lean"), str(asked), str(answered)],
                                     timeout, extra_path=path)
    try:
        answer = json.loads(answered.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        detail = (err or out).strip()[-1500:] or f"exit code {code}"
        if late := re.search(r"timeout after (\d+)", detail):
            raise LeanTimeout(f"Lean did not answer within {late[1]} s") from None
        raise LeanCrash(f"Lean stopped before answering: {detail}") from None
    if code and request["command"] == "inspect":
        raise LeanCrash(f"Lean inspection failed with exit code {code}")
    if "error" in answer:
        raise LeanToolError(_plain(str(answer["error"]), project.root))
    for m in answer.get("messages") or []:
        m["text"] = _plain(m["text"], project.root)
    return answer
