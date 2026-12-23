"""Project context discovery — Tau context.py port, lean-adapted.

Discovers AGENTS.md (and nested AGENTS.md) files plus ``.prover.md`` for
project-specific context that gets injected into the system prompt.
Adds a ``DISCOVERY_FAILED`` diagnostic when a referenced file doesn't exist.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _read_bounded(path: Path, limit: int) -> str:
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        return fh.read(limit)


def discover_project_context(cwd: Path | None = None) -> dict:
    """Read AGENTS.md from the project root (legacy compat)."""
    p = (cwd or Path.cwd()) / "AGENTS.md"
    if not p.is_file():
        return {"agents_md": ""}
    try:
        return {"agents_md": _read_bounded(p, 4000)}
    except OSError:
        return {"agents_md": ""}


def discover_project_context_with_diagnostics(cwd: Path | None = None) -> tuple[list[dict[str, str]], list[Any]]:
    """Discover project context files, returning (context_files, diagnostics)."""
    cwd = cwd or Path.cwd()
    context_files: list[dict[str, str]] = []
    diagnostics: list[Any] = []

    agents_md = cwd / "AGENTS.md"
    if agents_md.is_file():
        try:
            context_files.append({"path": str(agents_md), "content": _read_bounded(agents_md, 4000)})
        except OSError as exc:
            diagnostics.append({"kind": "DISCOVERY_FAILED", "path": str(agents_md), "error": str(exc)})
    else:
        diagnostics.append({"kind": "DISCOVERY_FAILED", "path": str(agents_md), "error": "AGENTS.md not found"})

    prover_md = cwd / ".prover.md"
    if prover_md.is_file():
        try:
            context_files.append({"path": str(prover_md), "content": _read_bounded(prover_md, 2000)})
        except OSError as exc:
            diagnostics.append({"kind": "DISCOVERY_FAILED", "path": str(prover_md), "error": str(exc)})

    return context_files, diagnostics