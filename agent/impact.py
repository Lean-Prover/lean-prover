"""The local module graph from a successful Lake build, independent of the requested edit."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

from . import leantool


def _stamp(path: Path) -> tuple[int, int, int]:
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("expected regular project files without symlinks")
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns


def _setup_path(project: leantool.Project, name: str) -> Path:
    return (project.root / ".lake/build/ir").joinpath(*name.split(".")).with_suffix(".setup.json")


def _configuration(project: leantool.Project):
    for name in ("lakefile.toml", "lakefile.lean", "lean-toolchain", "lake-manifest.json"):
        path = project.root / name
        if path.exists():
            yield path, _stamp(path)


def fingerprint(project: leantool.Project) -> str:
    """Invalidate approvals after a rebuild, an edited source or a new local module."""
    state = hashlib.sha256()
    for path, stamp in _configuration(project):
        state.update(str((path.name, stamp)).encode())
    for module, parts in sorted(project.compiled().items()):
        setup = _setup_path(project, module)
        for artifact in [setup, *parts]:
            state.update(str((artifact.relative_to(project.root), _stamp(artifact))).encode())
    for path in sorted(project.sources()):
        state.update(str((path.relative_to(project.root), _stamp(path))).encode())
    return state.hexdigest()


@dataclass(frozen=True)
class Graph:
    files: dict[str, Path]
    setups: dict[str, dict]
    revision: str

    def affected(self, paths: set[Path]) -> dict[Path, dict]:
        """Follow reverse imports transitively. A setup can also list indirect imports."""
        selected = {name for name, file in self.files.items() if file in paths}
        if len(selected) != len(paths):
            raise ValueError("dependent review needs each selected file in the last successful Lake build")
        users = defaultdict(set)
        for module, setup in self.setups.items():
            for dep in setup["importArts"].keys() & self.files.keys():
                users[dep].add(module)
        todo = deque(selected)
        while todo:
            for user in users[todo.popleft()] - selected:
                selected.add(user)
                todo.append(user)
        return {self.files[name]: self.setups[name] for name in sorted(selected)}


def load(project: leantool.Project, changed: set[Path], stop=lambda: False) -> Graph:
    """Trust the same Lake metadata as the build. Never trigger a rebuild of broken sources."""
    built = project.compiled()
    if not built:
        raise ValueError("no compiled modules, run lake build before using --dependents")
    sources = project.sources()
    index = defaultdict(list)
    for source, aliases in sources.items():
        for alias in aliases:
            if alias in built:
                index[alias].append(source)
    files, setups = {}, {}
    try:
        revision = fingerprint(project)
        configured = max((stamp[2] for _, stamp in _configuration(project)), default=0)
        for name, parts in built.items():
            if stop():
                raise ValueError("cancelled")
            matches = index[name]
            if len(matches) != 1:
                raise ValueError(f"ambiguous or missing source for {name}, clean and rebuild this project")
            source = matches[0]
            compiled = parts[0].stat().st_mtime_ns
            if configured > compiled:
                raise ValueError("Lake configuration changed since compilation, clean and rebuild before review")
            if source not in changed and source.stat().st_mtime_ns > compiled:
                raise ValueError(f"{name} changed after the last build, rebuild before checking dependents")
            path = _setup_path(project, name)
            data = json.loads(path.read_bytes())
            if not isinstance(data, dict) or data.get("name") != name or not isinstance(data.get("importArts"), dict):
                raise ValueError(f"invalid Lake setup metadata for {name}")
            for imported, artifacts in data["importArts"].items():
                if imported in built and str(built[imported][0]) not in json.dumps(artifacts):
                    raise ValueError(f"mismatched build location for {imported}, clean and rebuild the project")
            files[name] = source
            setups[name] = data
        if len(set(files.values())) != len(files) or fingerprint(project) != revision:
            raise ValueError("ambiguous sources or project changed during dependency discovery")
    except FileNotFoundError as exc:
        raise ValueError("incomplete Lake build metadata, run lake build with the standard build layout") from exc
    return Graph(files, setups, revision)
