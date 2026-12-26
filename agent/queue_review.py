"""Rebuild a checkpoint's Lean files together before a human approves a batch."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from graphlib import TopologicalSorter
from pathlib import Path

from . import check, fill, impact, leantool, mcp, mcp_files, sdk
from .operations import digest
from .permissions import PermissionStore


def load(path: Path) -> dict:
    if path.suffix != ".json" or not path.is_file() or path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("expected a project checkpoint (.json, up to 64 MiB)")
    data = json.loads(path.read_text(encoding="utf8"))
    if not isinstance(data, dict) or data.get("schema_version") != sdk.VERSION:
        raise ValueError("unsupported project checkpoint")
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 10000:
        raise ValueError("expected a nonempty task list")
    ids = set()
    for task in tasks:
        if not isinstance(task, dict) or not isinstance(key := task.get("id"), str) or not key or key in ids:
            raise ValueError("missing or duplicate task ID")
        ids.add(key)
        deps = task.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(k, str) for k in deps):
            raise ValueError("invalid project dependencies")
    return data


def ensure_current(path: Path, reviewed: dict) -> None:
    if load(path) != reviewed:
        raise ValueError("checkpoint changed during review, check it again")


@dataclass(frozen=True)
class Entry:
    path: Path
    original: str
    source: str
    repair_declaration: str | None = None

    @property
    def changed(self):
        return self.original != self.source

    def allowed(self):
        path = str(self.path)
        opts = {"path": path, "write": True}
        if not mcp_files._may_write(self.path) or PermissionStore().lookup("fill_gaps", opts) == "deny":
            raise ValueError(f"write denied for {path}")


def _path(name, workspace):
    if not isinstance(name, (str, Path)) or not name:
        raise ValueError("expected a Lean file path")
    path = (workspace / name).resolve(strict=True)
    if not path.is_relative_to(workspace) or path.suffix != ".lean" or not path.is_file():
        raise ValueError("expected a Lean file within the workspace")
    if mcp._read_denied({"path": str(path)}, workspace):
        raise ValueError(f"reading {path} was denied")
    return path


def _entries(data: dict, workspace: Path | None = None, *, allow_unchanged=False) -> list[Entry]:
    workspace = workspace or Path.cwd()
    entries = {}
    for task in data["tasks"]:
        if task.get("status") in ("running", "cancelled", "paused", "ready", "blocked"):
            raise ValueError("finish or resume all tasks before batch review")
        if not isinstance(task.get("path"), str) or task.get("against"):
            raise ValueError("batch review needs file tasks with their original source as specification")
        path = _path(task["path"], workspace)
        if path in entries or path.name == "lakefile.lean":
            raise ValueError(f"duplicate or invalid project file {path}")
        candidate = task.get("candidate", {})
        if not isinstance(candidate, dict) or "source" in candidate and not candidate["source"]:
            raise ValueError("invalid candidate")
        args = {"path": str(path)}
        if "source" in candidate:
            if (candidate.get("base_sha256") != task.get("path_sha256")
                    or _path(candidate.get("path", str(path)), workspace) != path):
                raise ValueError(f"candidate does not match {path}")
            args["source"] = candidate["source"]
            if "repair_declaration" in candidate:
                args["repair_declaration"] = candidate["repair_declaration"]
        name = "review_patch" if "source" in candidate else "check_file"
        if issue := mcp._validate_args(name, args):
            raise ValueError(issue)
        if mcp._acl_denies(name, args, workspace):
            raise ValueError(f"permission denied for {name} on {path}")
        text = path.read_bytes().decode()
        if digest(text) != task.get("path_sha256"):
            raise ValueError(f"{path} changed since the checkpoint")
        entries[path] = Entry(path, text, args.get("source", text), args.get("repair_declaration"))
    if not entries or (not allow_unchanged and not any(e.changed for e in entries.values())):
        raise ValueError("no proposed changes to review")
    return list(entries.values())


def _local_imports(project, setups, modules, workspace=None):
    """Pin sources of unmodified transitive imports from this Lake project."""
    workspace = workspace or Path.cwd()

    old = project.root / ".lake/build/lib/lean"
    paths = set()
    for setup in setups.values():
        for name, arts in setup["importArts"].items():
            if name in modules or str(old) not in json.dumps(arts):
                continue
            source = project.source(name)
            if not source or not source.is_relative_to(project.root):
                raise ValueError(f"cannot locate local import {name}, include it in the batch")
            paths.add(_path(source, workspace))
    return tuple(sorted(paths))


def _state(project, entries, imports=()):
    config = [project.root / n for n in ("lakefile.lean", "lakefile.toml", "lean-toolchain", "lake-manifest.json")]
    paths = [e.path for e in entries] + list(imports) + [f for f in config if f.is_file()]
    if any(f.resolve(strict=True) != f for f in paths):
        raise ValueError("project path changed during review")
    return check.receipt(project, *paths)


def _stage(original, project, entry, initial_setup, setup, folder, overlay, rename=None):
    """Audit under the original spec, then export a real module for later imports."""
    # The original declaration must retain its meaning even if a preceding
    # proposal changes notation or instances in an imported module.
    reference = entry.path
    if entry.repair_declaration:
        from .refactor import repair_spec

        stub = repair_spec(original, entry.path, initial_setup, folder, entry.original, entry.repair_declaration)
        reference = folder / "RepairSpec.lean"
        reference.write_bytes(stub.encode())
    spec = check.compile_spec(original, reference, initial_setup, folder, 300)
    if rename:
        rename.adjust_spec(setup["name"], spec)
    if entry.changed and not spec.written():
        raise ValueError(f"no named declarations in {entry.path}")
    source = folder / "Candidate.lean"
    source.write_bytes(entry.source.encode())
    report = check.verify(project, source, setup, folder, spec=spec if entry.changed or spec.written() else None)
    report.file = str(entry.path)
    if not report.ok:
        raise Rejected(entry.path, report.as_dict())
    index = export_module(project, setup, source, overlay, references=bool(rename))
    if rename:
        if report.replayed is not True:
            raise ValueError(f"kernel replay unavailable for {setup['name']}")
        rename.validate(entry, setup["name"], index)
    return report.as_dict()


def export_module(project, setup, source, overlay, *, references=False):
    """Publish a checked source in scratch space under its actual Lake module name."""
    folder = source.parent
    module = setup["name"]
    out = overlay.joinpath(*module.split(".")).with_suffix(".olean")
    out.parent.mkdir(parents=True, exist_ok=True)
    plan = folder / "module.setup.json"
    plan.write_text(json.dumps(setup), encoding="utf-8")
    index = folder / "Candidate.ilean"
    flags = ["-i", str(index)] if references else []
    code, stdout, stderr = project.run(
        [f"--root={folder}", f"--setup={plan}", "-o", str(out), *flags, str(source)], 300)
    if code or not out.is_file():
        raise ValueError(f"could not rebuild {module}: {(stderr or stdout)[-2000:]}")
    return index


def with_overlay(project, overlay):
    env = {**project.env, "LEAN_PATH": str(overlay) + os.pathsep + project.env.get("LEAN_PATH", "")}
    return replace(project, env=env, transient=True)


def staged_setup(project, initial, deps, overlay):
    old = project.root / ".lake/build/lib/lean"
    setup = {**initial, "importArts": dict(initial["importArts"])}
    for dep in deps:
        arts = setup["importArts"][dep]
        if str(old) not in json.dumps(arts):
            raise ValueError(f"unsupported import layout for {dep}")
        setup["importArts"][dep] = _redirect(arts, old, overlay)
    return setup


class Rejected(ValueError):
    """A checked proposal failed, as distinct from a failed tool invocation."""

    def __init__(self, path, report):
        self.path, self.report = path, report
        super().__init__(f"{path} failed review: {report['findings'][0]['text']}")

    def result(self):
        return {"ok": False, "written": False, "error": str(self), "failed_path": str(self.path), "check": self.report}


def _redirect(value, old, new):
    if isinstance(value, list):
        return [_redirect(v, old, new) for v in value]
    if isinstance(value, str) and Path(value).is_relative_to(old):
        path = new / Path(value).relative_to(old)
        if not path.is_file():
            raise ValueError(f"missing staged import {path.name}")
        return str(path)
    return value


@dataclass
class Review:
    entries: list[Entry]
    project: leantool.Project
    result: dict
    imports: tuple[Path, ...] = ()
    build_revision: str | None = None

    def apply(self) -> None:
        changes = [e for e in self.entries if e.changed]
        for entry in changes:
            entry.allowed()
        if self.build_revision and self.build_revision != impact.fingerprint(self.project):
            raise ValueError("project or build changed since dependent review")
        if self.result["receipt"] != _state(self.project, self.entries, self.imports):
            raise ValueError("project changed since review")
        written = []
        try:
            for entry in changes:
                if entry.path.resolve(strict=True) != entry.path or entry.path.read_bytes() != entry.original.encode():
                    raise ValueError(f"file changed since review: {entry.path}")
                fill.write_file(entry.path, entry.source)
                written.append(entry)
        except BaseException as exc:
            failures = []
            for entry in reversed(written):
                try:
                    if entry.path.resolve(strict=True) != entry.path or entry.path.read_bytes() != entry.source.encode():
                        raise ValueError("file changed")
                    fill.write_file(entry.path, entry.original)
                except (OSError, ValueError):
                    failures.append(str(entry.path))
            if failures:
                raise ValueError(f"could not restore {failures} after failed apply: {exc}") from exc
            raise
        self.result["written"] = True


def verify(data: dict, *, workspace=None, dependents=False, allow_unchanged=False, stop=lambda: False,
           progress=lambda _: None, rename=None) -> Review:
    """No checkpoint verdict, receipt, diff or module graph is trusted."""
    workspace = workspace or Path.cwd()
    entries = _entries(data, workspace, allow_unchanged=allow_unchanged)
    selected = {entry.path for entry in entries}
    root = leantool.find_root(entries[0].path)
    if not root.is_relative_to(workspace) or any(leantool.find_root(e.path) != root for e in entries):
        raise ValueError("select files in one Lake project inside the workspace")
    try:
        if dependents and mcp._acl_denies("project_status", {"path": str(root)}, workspace):
            raise ValueError("permission denied for project dependency discovery")
        project = leantool.open_project(entries[0].path)
        graph = None
        saved_setups = {}
        if dependents:
            progress("Discovering compiled importers")
            graph = impact.load(project, {e.path for e in entries if e.changed}, stop)
            saved_setups = graph.affected(selected)
            for path in saved_setups:
                if path in selected:
                    continue
                if _path(path, workspace) != path or mcp._acl_denies("check_file", {"path": str(path)}, workspace):
                    raise ValueError("permission denied for dependent file")
                text = path.read_bytes().decode()
                entries.append(Entry(path, text, text))
        if rename:
            if len(selected) != 1 or not graph or any(e.changed or e.repair_declaration for e in entries):
                raise ValueError("rename requires a single unedited file and dependent discovery")
            rename = replace(rename, owner=saved_setups[entries[0].path]["name"])
        receipt = _state(project, entries)
        if any(receipt["sha256"][str(e.path)] != digest(e.original) for e in entries):
            raise ValueError("source changed during setup")
        setups = {}
        modules = {}
        for entry in entries:
            if stop():
                raise ValueError("cancelled")
            # Lake refuses setup-file for an importer of a broken file.
            # Use the recorded build options for unedited dependent modules.
            setup = (saved_setups[entry.path] if graph and not entry.changed
                     else leantool.file_setup(project, entry.path))
            if graph and setup["name"] != saved_setups[entry.path]["name"]:
                raise ValueError("Lake module changed since the last build")
            name = setup.get("name")
            if not name or not all(s.isidentifier() for s in name.split(".")) or name in modules:
                raise ValueError(f"expected a unique Lake module for {entry.path}")
            setups[name], modules[name] = setup, entry
        imports = _local_imports(project, setups, modules, workspace)
        if receipt != _state(project, entries):
            raise ValueError("project changed during setup")
        receipt = _state(project, entries, imports)
        deps = {k: set(s["importArts"]) & modules.keys() for k, s in setups.items()}
        files = []
        reviewed = []
        with project.workdir() as folder:
            overlay = folder / "lib"
            overlay.mkdir()
            staged = with_overlay(project, overlay)
            for index, module in enumerate(TopologicalSorter(deps).static_order()):
                if stop():
                    raise ValueError("cancelled")
                progress(f"Checking {module} ({index + 1}/{len(modules)})")
                entry = modules[module]
                initial = setups[module]
                setup = staged_setup(project, initial, deps[module], overlay)
                temp = folder / str(index)
                temp.mkdir()
                if rename:
                    entry = rename.propose(project, entry, initial, temp, workspace)
                reviewed.append(entry)
                report = _stage(project, staged, entry, initial, setup, temp, overlay, rename)
                relative = str(entry.path.relative_to(workspace))
                files.append({"path": relative, "module": module, "check": report, "dependent": entry.path not in selected,
                              "sha256": digest(entry.source), "diff": fill.diff(relative, entry.original, entry.source)})
        if stop():
            raise ValueError("cancelled")
        if receipt != _state(project, entries, imports):
            raise ValueError("project changed during review")
        if graph and graph.revision != impact.fingerprint(project):
            raise ValueError("project or build changed during dependent review")
        verdict = {"ok": True, "receipt": receipt, "files": files, "written": False,
                   "scope": "built_dependents" if graph else "selected"}
        return Review(reviewed if rename else entries, project, verdict, imports, graph.revision if graph else None)
    except leantool.LeanToolError as exc:
        raise ValueError(str(exc)) from exc


def candidate_tasks(candidate):
    return {"tasks": [{"path": candidate["path"], "path_sha256": candidate["base_sha256"], "candidate": candidate}]}


def review_with_dependents(args, workspace, progress, stop):
    """Read-only agent operation. Never grant write permissions through MCP."""
    path = _path(args["path"], workspace)
    base = args.get("base_sha256", digest(path.read_bytes().decode()))
    candidate = {**args, "path": str(path), "base_sha256": base}
    try:
        batch = verify(candidate_tasks(candidate), workspace=workspace, dependents=True, stop=stop, progress=progress)
    except Rejected as exc:
        return {**candidate, **exc.result(), "sha256": digest(candidate["source"])}
    selected = next(f for f in batch.result["files"] if not f["dependent"])
    return {**candidate, **batch.result, "sha256": selected["sha256"], "diff": selected["diff"],
            "check": {**selected["check"], "receipt": batch.result["receipt"]}}


def render(result: dict) -> str:
    rows = []
    for item in result["files"]:
        audit = item["check"]
        replay = "replayed" if audit.get("replayed") else "replay unavailable"
        label = "  ·  dependent" if item.get("dependent") else ""
        rows.append(f"{item['path']}{label}  ·  {len(audit['theorems'])} theorem(s)  ·  {replay}")
        if item["diff"]:
            rows.append(item["diff"])
    return "\n".join(rows)


def command(args, *, candidate=None):
    try:
        from . import review

        path = Path(args.patch)
        data = load(path) if args.project else candidate_tasks(candidate or review.load(args.patch))
        batch = verify(data, dependents=args.dependents or bool(candidate and candidate.get("dependents")))
        if args.project:
            ensure_current(path, data)
        elif args.patch != "-" and candidate_tasks(review.load(args.patch)) != data:
            raise ValueError("candidate changed during review")
        if args.apply:
            batch.apply()
    except (ValueError, OSError) as exc:
        if not args.json:
            raise
        print(json.dumps(exc.result() if isinstance(exc, Rejected) else {"ok": False, "written": False, "error": str(exc)}))
        return 1
    if args.json:
        print(json.dumps(batch.result))
    else:
        print(render(batch.result))
        print("Applied" if args.apply else "Checked, no changes made")
    return 0
