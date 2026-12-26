"""Pass verified Lean modules between file workers in one project invocation."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from . import impact, leantool, mcp, queue_review
from .operations import digest


class ProjectStage:
    """Lake artifacts are available only after the scheduler accepts their producer."""

    def __init__(self, tasks, stop):
        root = Path.cwd()
        paths = {task["id"]: queue_review._path(task["path"], root) for task in tasks}
        if len(set(paths.values())) != len(paths) or any("against" in task for task in tasks):
            raise ValueError("combined review requires distinct files with their original specifications")
        first = next(iter(paths.values()))
        base = leantool.find_root(first)
        if not base.is_relative_to(root) or any(leantool.find_root(p) != base for p in paths.values()):
            raise ValueError("combined review requires one Lake project within the workspace")
        if mcp._acl_denies("project_status", {"path": str(base)}, root):
            raise ValueError("permission denied for project dependency discovery")
        try:
            self.project = leantool.open_project(first)
            graph = impact.load(self.project, set(), stop)
        except leantool.LeanToolError as exc:
            raise ValueError(str(exc)) from exc
        self.revision = graph.revision
        self.paths = paths
        selected = {path: key for key, path in paths.items()}
        self.names = {name: selected[path] for name, path in graph.files.items() if path in selected}
        if len(self.names) != len(tasks):
            raise ValueError("build all selected modules with Lake before combined review")
        if any(not all(part.isidentifier() for part in name.split(".")) for name in self.names):
            raise ValueError("expected simple Lake module names")
        self.setups = {key: graph.setups[name] for name, key in self.names.items()}
        self.imports = {key: sorted(set(s["importArts"]) & self.names.keys()) for key, s in self.setups.items()}
        self.producers = {name for names in self.imports.values() for name in names}
        self.order(tasks)

    def order(self, tasks):
        """Augment user dependencies with the actual build graph and pin the effective DAG."""
        by_id = {t["id"]: t for t in tasks}
        deps = {key: sorted(set(t["depends_on"]) | {self.names[n] for n in self.imports[key]})
                for key, t in by_id.items()}
        try:
            ordered = list(TopologicalSorter(deps).static_order())
        except CycleError as exc:
            raise ValueError("project dependencies conflict with Lake imports") from exc
        for key in ordered:
            by_id[key]["depends_on"] = deps[key]
        tasks[:] = [by_id[k] for k in ordered]

    def current(self):
        if self.revision != impact.fingerprint(self.project):
            raise ValueError("project changed during staged proof generation, rebuild and retry")

    def run(self, folder, task, by_id, execute, stop, progress):
        key = task["id"]
        path, initial = self.paths[key], self.setups[key]
        name, imports = initial["name"], self.imports[key]
        overlay = folder / "lib"
        setup = queue_review.staged_setup(self.project, initial, imports, overlay)
        project = queue_review.with_overlay(self.project, overlay) if imports else self.project
        shared = {}
        for dep in imports:
            producer = by_id[self.names[dep]]
            if producer["status"] != "verified" or not producer.get("module_source_sha256"):
                raise ValueError(f"missing verified result for {dep}")
            shared[dep] = producer["module_source_sha256"]
        if shared:
            progress("Using verified modules " + ", ".join(shared))
        with leantool.worker_setup(path, project, setup):
            result = execute()
        result["staged_imports"] = shared
        if result["status"] != "verified" or stop():
            return result
        if not result.get("check", {}).get("replayed"):
            raise ValueError(f"kernel replay required for {name}")
        if name in self.producers:
            original = path.read_bytes().decode()
            if digest(original) != task["path_sha256"]:
                raise ValueError(f"{name} changed before export")
            source = result.get("candidate", {}).get("source", original)
            progress(f"Staging verified module {name}")
            with project.workdir() as temp:
                candidate = temp / "Candidate.lean"
                candidate.write_bytes(source.encode())
                queue_review.export_module(project, setup, candidate, overlay)
            result["module_source_sha256"] = digest(source)
        return result
