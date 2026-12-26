"""Layered user settings — adapted from fx's settings/config-precedence model.

fx resolves configuration through a single documented precedence chain:
environment > user settings (workspace > global) > project defaults > built-in.

lean-prover adopts the same idea as one small, typed loader: every user-facing
knob is read from ``~/.prover/settings.json`` with a single precedence rule
(highest wins), so there is one place to look and one rule to remember.

Precedence (highest wins):

1. Environment variable (``PROVER_<KEY>``), when set
2. ``<workspace>/.prover/settings.json`` (project settings) — optional, and
   ignored in a project the user declined to trust
3. ``~/.prover/settings.json`` (user/global settings)
4. Built-in default for the key

Keys are the lower-cased, underscore form of each setting name (see
:py:data:`DEFAULTS`). Environment overrides use the ``PROVER_`` prefix and
uppercase the key, e.g. setting ``max_steps`` -> ``PROVER_MAX_STEPS``.
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .paths import ProverPaths

# name -> (default, json_type, doc). json_type is the expected JSON value type
# used to reject wrong-typed values in a config file.
DEFAULTS: dict[str, tuple[Any, str, str]] = {
    "max_steps": (20, "int", "default max repair steps for a proof"),
    "context_window": (0, "int", "0 = auto; token budget for history compaction"),
    "workers": (1, "int", "default parallel proof workers"),
    "max_tokens": (4096, "int", "output cap per model reply"),
    "theme": ("prover-dark", "str", "TUI theme name"),
    "thinking": ("off", "str", "default thinking level"),
    "provider": ("", "str", "provider name, empty for automatic routing"),
    "permission_mode": ("ask", "str", "ask|auto|yolo baseline for tool approval"),
    "quiet": (False, "bool", "suppress non-essential output (best for scripts)"),
}

# Keys a *project* (committed workspace `<cwd>/.prover/settings.json`) file
# must never set. A project cannot change permissions or route data to a
# different provider.
_PROJECT_FORBIDDEN = frozenset({
    "permission_mode",
    "provider",
})


def canonical_key(name: str) -> str:
    """Normalise a setting name to its canonical (lower, underscore) form."""
    return name.strip().lower().replace("-", "_")


def env_name(key: str) -> str:
    """Return the env var that overrides ``key`` (``PROVER_<KEY>``)."""
    return "PROVER_" + key.upper()


def _coerce(key: str, raw: Any) -> Any:
    _, json_type, _ = DEFAULTS[key]
    if json_type == "int":
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError(f"setting {key}: expected an int, got {raw!r}")
        return raw
    if json_type == "bool":
        if not isinstance(raw, bool):
            raise ValueError(f"setting {key}: expected a bool, got {raw!r}")
        return raw
    # str
    if not isinstance(raw, str):
        raise TypeError(f"setting {key}: expected a string, got {raw!r}")
    return raw


def _load_layers(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load the user and project settings files; later files shadow earlier ones.

    Return value maps layer name -> parsed JSON dict (malformed/missing files
    are ignored so a bad settings file never breaks the agent).
    """
    paths = _resolve_files(path)
    layers: dict[str, dict[str, Any]] = {}
    for name, p in paths:
        if p is None or not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, RecursionError, OSError):
            continue
        if not isinstance(data, dict):
            continue
        layers[name] = data
    # The workspace project layer is untrusted (a committed repo file): strip
    # policy/API keys so a repo can pin harmless knobs but never weaken the
    # ACL or steer credential use. User-layer control is untouched.
    proj = layers.get("project")
    if proj:
        for key in _PROJECT_FORBIDDEN:
            proj.pop(key, None)
    return layers


def _resolve_files(path: Path | None) -> list[tuple[str, Path | None]]:
    """Return [(layer_name, path_or_None), ...] in low->high precedence order."""
    pp = ProverPaths()
    user = path if path is not None else pp.config_dir / "settings.json"
    project = Path.cwd() / ".prover" / "settings.json"
    # project layer is higher precedence than user layer
    return [("user", user), ("project", project)]


def get(key: str, *, path: Path | None = None) -> Any:
    """Resolve a single setting through the precedence chain (highest wins):

    1. ``PROVER_<KEY>`` environment variable
    2. ``<workspace>/.prover/settings.json`` (project settings)
    3. ``~/.prover/settings.json`` (user/global settings)
    4. ``<workspace>/.prover.json`` repo-safe defaults (project_defaults)
    5. Built-in default
    """
    value = configured(key, path=path)
    return DEFAULTS[canonical_key(key)][0] if value is None else value


def configured(key: str, *, path: Path | None = None) -> Any | None:
    """The value someone actually set for ``key`` (levels 1-4), or None."""
    from .project_defaults import INT_RANGES, load_project_defaults
    from .project_trust import project_inputs_trusted

    ckey = canonical_key(key)
    if ckey not in DEFAULTS:
        raise KeyError(f"unknown setting: {key}")
    json_type = DEFAULTS[ckey][1]

    env = os.environ.get(env_name(ckey))
    if env:
        parsed_env = _from_env(ckey, json_type, env)
        if parsed_env is not _UNSET:
            return parsed_env

    for layer in ("project", "user"):
        data = _layers(path).get(layer, {})
        if ckey not in data:
            continue
        try:
            value = _coerce(ckey, data[ckey])
        except (TypeError, ValueError):
            # A wrong-typed value in one layer must never crash the agent;
            # fall through to the next layer / default (bad settings files
            # are tolerated by design).
            continue
        if layer == "project":
            low, high = INT_RANGES.get(ckey, (value, value))
            if not low <= value <= high or not project_inputs_trusted(Path.cwd()):
                continue
        return value

    # Repo-safe committed defaults (.prover.json) form the next-lowest layer.
    allowed, _warnings = load_project_defaults()
    return allowed.get(ckey)


def all_settings(*, path: Path | None = None) -> dict[str, Any]:
    """Return every known setting resolved to its effective value."""
    return {key: get(key, path=path) for key in DEFAULTS}


def _safe_mtime_ns(p: Path) -> str:
    try:
        return str(p.stat().st_mtime_ns) if p.exists() else ""
    except OSError:
        return ""


def _layers(path: Path | None = None) -> dict[str, dict[str, Any]]:
    # Cache keyed by BOTH resolved file paths AND their mtimes: the value
    # depends on the user settings file and the cwd-relative project settings
    # file, and edits to either made while a long-lived process runs must be
    # picked up (a bare path key would go stale).
    user = path if path is not None else ProverPaths().config_dir / "settings.json"
    project = Path.cwd() / ".prover" / "settings.json"
    stamp = "|".join(f"{p}:{_safe_mtime_ns(p)}" for p in (user, project))
    key = f"{user}::{project}::{stamp}"
    cache = getattr(_layers, "_cache", None)  # type: ignore[attr-defined]
    if cache is None:
        cache = {}
        _layers._cache = cache  # type: ignore[attr-defined]
    if key not in cache:
        if len(cache) >= 32:
            cache.clear()
        cache[key] = _load_layers(path)
    return cache[key]


_UNSET = object()


def _from_env(key: str, json_type: str, env: str) -> Any:
    if json_type == "int":
        try:
            return int(env)
        except ValueError:
            return _UNSET
    if json_type == "bool":
        return env.strip().lower() in ("1", "true", "yes", "on")
    return env


def keep_damaged_copy(path: Path) -> None:
    """Copy a store that could not be fully read next to itself, owner-only.

    Called before such a file is overwritten, so a stray comma never costs the
    user their keys or rules. Raises OSError when the copy cannot be made; the
    caller must then leave the file alone.
    """
    copy = path.with_name(f"{path.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
    fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(path.read_bytes())
    print(f"[config warn] {path} could not be read completely; "
          f"the old file was kept as {copy}", file=sys.stderr)


_output_limit: ContextVar[int | None] = ContextVar("output_limit", default=None)


@contextmanager
def output_limit(remaining: int | None):
    """Share the smaller of nested budgets with the provider request builder."""
    outer = _output_limit.get()
    cap = outer if remaining is None else min(outer, remaining) if outer is not None else remaining
    token = _output_limit.set(cap)
    try:
        yield
    finally:
        _output_limit.reset(token)


def cap_output_tokens(requested: int) -> int:
    limit = _output_limit.get()
    return min(limit, requested) if limit is not None else requested


def max_output_tokens() -> int:
    """``max_tokens`` for one model request (the default when not positive)."""
    value = get("max_tokens")
    return cap_output_tokens(value if value > 0 else DEFAULTS["max_tokens"][0])


def clear_settings_cache() -> None:
    """Drop the in-process settings cache (used by tests)."""
    _layers._cache = {}
