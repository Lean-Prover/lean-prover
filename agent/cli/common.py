"""Shared helpers for the prover CLI command modules."""

from __future__ import annotations

import os
import sys


class _LazyMain:
    """Lazy handle to ``agent.main``, resolved on first attribute access.

    The command modules read their dependencies through ``agent.main`` (so the
    test suite's ``agent.main`` monkeypatch contract holds). Importing main
    eagerly at module top creates a cycle ``agent.main -> agent.cli ->
    <cmd module> -> agent.main`` that breaks ``python -m agent.main`` (which
    loads main as ``__main__``). Resolving lazily defers the import until a
    command actually runs, by which point ``agent.main`` is fully loaded.
    """

    def __getattr__(self, name: str):
        from agent import main as _m

        return getattr(_m, name)


def _lazy_main() -> _LazyMain:
    return _LazyMain()


def _warn_model_mismatch() -> None:
    """Fast endpoint sanity check: warn when no key is set or PROVER_MODEL isn't
    served, so that this shows in seconds. Lean's automation runs without a model."""
    from .. import llm
    from ..provider_config import models_disabled

    if models_disabled():
        return
    if problem := llm.missing_key():
        print(f"[model warn] {problem}. Until then only Lean's own automation is used.", file=sys.stderr)
    elif hint := llm.validate_model():
        print(f"[model warn] {hint}", file=sys.stderr)
        print("set PROVER_MODEL to one of the served models.", file=sys.stderr)


def user_notes(args) -> str:
    """What the user wants the model to know: ``--hint`` and ``--context`` files."""
    from pathlib import Path

    parts = [args.hint] if getattr(args, "hint", "") else []
    for name in getattr(args, "context", None) or []:
        parts.append(f"{name}:\n{Path(name).read_text(encoding='utf-8')[:20_000]}")
    return "\n\n".join(parts)


def editor_link(text: str) -> str:
    """A link that opens Lean code in the official web editor."""
    from urllib.parse import quote

    return f"https://live.lean-lang.org/#code={quote(text, safe='')}"


def _preload_extensions(extra_paths: list[str]):
    """Load extension paths ahead of the TUI session (Tau --extensions parity)."""
    from pathlib import Path

    from ..extensions import ExtensionRuntime

    rt = ExtensionRuntime.load(
        paths=[Path(p) for p in extra_paths if Path(p).is_dir()],
        extra_paths=[Path(p) for p in extra_paths if Path(p).is_file()],
    )
    names = [e.name for e in rt.extensions]
    if names and os.environ.get("PROVER_EXTENSIONS_LOADED") is None:
        print(f"extensions loaded: {', '.join(names)}")
    os.environ["PROVER_EXTENSIONS_LOADED"] = "1"
    return rt
