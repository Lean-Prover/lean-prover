"""Guard a live workspace check against edits in local imports.

The native checker is authoritative for elaboration, declared imports and
dependency resolution. This additional change detector watches ordinary local
source trees, never evaluates a Lake file, and never downloads dependencies.
"""

from __future__ import annotations

import json
import re
import stat
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .markers import masked_lines
from .report import digest

TOKEN = re.compile(r"\S+")
# Local path components only. Quoted keywords and spaces are valid in Lean.
# Never turn a quoted slash, dot component or absolute path into a file read.
_COMPONENT = r"(?:[\w']+|«[^/\\\x00.:\r\n»]+»)"
MODULE = re.compile(rf"{_COMPONENT}(?:\.{_COMPONENT})*")
CONFIG_FILES = ("lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json")
PROJECT_FILES = (*CONFIG_FILES, ".prover.json", ".prover/settings.json")
Signal = tuple[int, int, int, int, int] | None
Snapshot = dict[str, Signal]


def signal(path: Path) -> Signal:
    """File identity plus change times. Missing files can become local modules."""
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(info.st_mode) or path.resolve() != path:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class FileRevision:
    """Exact bytes and process-local identity while a client request is in flight."""

    path: Path
    real: Path
    marker: tuple[int, int, int, int, int]
    data: bytes

    @classmethod
    def capture(cls, path: Path) -> FileRevision:
        path = path.absolute()
        real = path.resolve(strict=True)
        marker = signal(real)
        if marker is None:
            raise ValueError("expected a regular file")
        revision = cls(path, real, marker, real.read_bytes())
        if not revision.current(reread=False):
            raise ValueError("source changed while it was being read")
        return revision

    def current(self, *, reread: bool = True) -> bool:
        try:
            return (self.path.resolve(strict=True) == self.real and signal(self.real) == self.marker
                    and (not reread or (self.real.read_bytes() == self.data and signal(self.real) == self.marker)))
        except (OSError, RuntimeError):
            return False

    def require_separate(self, other: FileRevision) -> None:
        if self.real == other.real or self.marker[:2] == other.marker[:2]:
            raise ValueError("use a separate trusted specification")


def current(root: Path, snapshot: Snapshot) -> bool:
    return all(signal(root / name) == old for name, old in snapshot.items())


def imports(text: str):
    """Watch the source header, without parsing or executing any declarations.

    The module header accepts `public? meta? import all? ident`. Comments
    and newlines can separate tokens. Keep the raw spelling only for the
    module name, including any escaped components hidden by the lexer.
    """
    pending = False
    for raw, code, _ in masked_lines(text.removeprefix("\ufeff")):
        # Also accept the existing project planner's same-line list form.
        same_line = False
        for token in TOKEN.finditer(code):
            word = token[0]
            if word == "import":
                pending = True
            elif pending or same_line:
                if pending and word == "all":
                    continue
                name = raw[token.start():token.end()]
                if MODULE.fullmatch(name):
                    yield ".".join(part[1:-1] if part.startswith("«") else part for part in name.split("."))
                pending, same_line = False, True
            elif word not in {"module", "prelude", "public", "private", "meta"}:
                return


def source_dirs(root: Path):
    """Common source roots plus relative srcDir declarations in Lake TOML."""
    yield root
    lake = root / "lakefile.toml"
    if not lake.is_file() or lake.is_symlink() or lake.stat().st_size > 1024 * 1024:
        return
    try:
        data = tomllib.loads(lake.read_text(encoding="utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        return
    prefix = data.get("srcDir", ".")
    if not isinstance(prefix, str):
        return
    names = [Path(prefix)]
    for kind in ("lean_lib", "lean_exe"):
        for unit in data.get(kind, []) if isinstance(data.get(kind), list) else []:
            if isinstance(unit, dict) and isinstance(unit.get("srcDir"), str):
                names.append(Path(prefix) / unit["srcDir"])
    for name in dict.fromkeys(names):
        if (
            name.parts
            and not name.is_absolute()
            and "\0" not in str(name)
            and not any(part.startswith(".") for part in name.parts)
        ):
            yield root / name


def observe_project(root: Path, candidate: str, reference: str) -> Snapshot:
    """Watch local configuration and imports from before Lake setup through replay."""
    watched = {name: signal(root / name) for name in CONFIG_FILES}
    local_inputs(root, candidate, reference, lambda: None, observe=watched)
    return watched


def local_inputs(
    root: Path,
    source: str,
    spec: str,
    check: Callable[[], None],
    *,
    observe: Snapshot | None = None,
) -> tuple[str, dict]:
    """Return a portable source digest and process-local build observations.

    Compare both before and after the operation. A source digest is useful
    for provenance. Artifact stat observations are only change signals, and
    must never stand in for the kernel or the native certificate.
    """
    todo = list(set(imports(source)) | set(imports(spec)))
    if not todo:
        return digest("{}"), {}
    dirs = tuple(source_dirs(root))
    inputs, artifacts = {}, {}
    seen = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        check()
        seen.add(name)
        module = Path(*name.split("."))
        for folder in dirs:
            file = (folder / module).with_suffix(".lean")
            key = file.relative_to(root).as_posix()
            observed = signal(file)
            if observe is not None:
                observe[key] = observed
            if observed:
                blob = file.read_bytes()
                inputs[key] = digest(blob)
                todo.extend(imports(blob.decode("utf-8", errors="replace")))
        for suffix in (".olean", ".olean.private", ".olean.server", ".ir"):
            binary = root / ".lake/build/lib/lean" / module.with_suffix(suffix)
            observed = signal(binary)
            key = binary.relative_to(root).as_posix()
            if observe is not None:
                observe[key] = observed
            if observed:
                artifacts[key] = observed
    return digest(json.dumps(inputs, sort_keys=True)), artifacts
