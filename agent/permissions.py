"""Per-tool permission ACL — adapted from fx's permission system.

fx gates every sensitive tool through a permission system with baseline modes
(``ask``/``auto``/``yolo``) and *exact, revocable rules under stable IDs*
(``/permissions remember allow|deny <tool> <arguments-json>``).

lean-prover already has per-*project* trust (``agent/project_trust.py``). This
module adds the orthogonal, simpler slice fx models: a per-*tool* exact rule
with a stable, revocable ID. A rule binds a tool name (and optional argument
substring/pattern) to an explicit allow/deny, so you can precisely approve one
tool without granting the whole project.

Persistence: ``~/.prover/permissions.json`` — a JSON object::

    {
      "mode": "ask",                        # ask | auto | yolo
      "rules": {
        "<stable-id>": {
          "tool": "prove_theorem",
          "pattern": "",                    # empty = every call of the tool
          "allow": true,                    # or false for deny
          "note": "my favourite hammer"
        }
      }
    }

A deny pattern matches wherever it occurs in the arguments, including the real
path behind ``a/./b``, ``a//b`` or a symlink. An allow pattern is judged only by
what the call acts on: the real path of a file, or the start of a shell command
that runs nothing else (see :func:`_allows`).

The baseline mode is ``PROVER_PERMISSION_MODE``, else the one stored here, else
``permission_mode`` in the user's settings.json.

Stable IDs are deterministic hashes of (tool, pattern) so re-adding the same
rule yields the same ID (fx-style revocable, deduplicated rules).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from . import settings
from .paths import ProverPaths

VALID_MODES = ("ask", "auto", "yolo")

# Characters that let one command line run, or write to, something else.
_SHELL_META = re.compile(r"[;&|<>`$()\r\n]")


def _stable_id(tool: str, pattern: str) -> str:
    raw = f"{tool}\x00{pattern}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _valid_mode(mode: object) -> str:
    """``mode``, or the strictest one when it is not a known mode."""
    normalized = mode.strip().lower() if isinstance(mode, str) else ""
    return normalized if normalized in VALID_MODES else "ask"


def _as_json(args: dict) -> str:
    return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


def _strings(value: object) -> Iterator[str]:
    """Every string inside a call's arguments, unescaped."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _real_path(path: str, cwd: Path) -> tuple[str, str]:
    """The file ``path`` really names: (absolute, relative to ``cwd``).

    Only absolute patterns may be compared with the first one: it also holds
    the names of the directories above the project.
    """
    root = os.path.realpath(cwd)
    real = os.path.realpath(os.path.join(root, path))
    return real, os.path.relpath(real, root)


def _denies(pattern: str, args: str | dict, cwd: Path) -> bool:
    """Whether a deny pattern occurs in any spelling of the arguments."""
    if isinstance(args, str):
        return pattern in args
    expanded = os.path.expanduser(pattern)
    spellings = [args]
    path = args.get("path")
    if isinstance(path, str):
        real, relative = _real_path(path, cwd)
        if real.startswith(expanded):
            return True
        spellings += [{**args, "path": p} for p in (os.path.normpath(path), relative)]
    texts = [text for a in spellings for text in (_as_json(a), *_strings(a))]
    texts += [re.sub(r"\s+", " ", text) for text in texts]
    return any(form in text for form in (pattern, expanded) for text in texts)


def _allows(pattern: str, args: str | dict, cwd: Path) -> bool:
    """Whether an allow pattern covers the call.

    The model writes the arguments, so text it can add freely (a comment, the
    content of a file) must not unlock anything.
    """
    if isinstance(args, str):
        return pattern in args
    command, path = args.get("command"), args.get("path")
    if isinstance(command, str):
        command = command.strip()
        rest = command[len(pattern):]
        # The word a pattern ends with must end there: "ls" is not "lsof" or "ls/x".
        more = r"[\w-]" if " " in pattern else r"\S"
        same_word = re.search(r"[\w-]$", pattern) and re.match(more, rest)
        return command.startswith(pattern) and not same_word and not _SHELL_META.search(rest)
    if isinstance(path, str):
        real, relative = _real_path(path, cwd)
        return real.startswith(os.path.expanduser(pattern)) or (
            not relative.startswith("..")
            and (pattern in relative or pattern in _as_json({"path": relative})))
    return any(pattern in text for text in (_as_json(args), *_strings(args)))


class PermissionStore:
    """Load/save the ACL. Thread-safe via a module-local lock."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or ProverPaths().config_dir / "permissions.json"
        self._damaged = False
        self._data: dict[str, Any] = {}
        self._loaded_mtime: int | None = self._stat_mtime()
        self._read()

    @property
    def enforced(self) -> bool:
        """Whether the user opted into the ACL: a permissions.json exists, or a
        mode is set by env or user settings. Otherwise the gate stays open and
        only explicit deny rules block."""
        return self.path.exists() or settings.configured("permission_mode") is not None

    def _stat_mtime(self) -> int | None:
        try:
            return self.path.stat().st_mtime_ns if self.path.exists() else None
        except OSError:
            return None

    # ---- persistence ----------------------------------------------------
    def _read(self) -> None:
        fresh: Any = {}
        if self.path.exists():
            try:
                fresh = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, RecursionError, OSError):
                fresh = None
        self._damaged = not (isinstance(fresh, dict) and isinstance(fresh.get("rules", {}), dict))
        self._data = {"rules": {}, **({} if self._damaged else fresh)}

    def save(self) -> None:
        """Persist the store. Raises ValueError instead of replacing a file
        that could not be read: its deny rules would silently disappear."""
        with _LOCK:
            if self._damaged and self.path.exists():
                raise ValueError(f"{self.path} is damaged; repair or delete it first")
            self._write()
            self._damaged = False
            self._loaded_mtime = self._stat_mtime()

    def _write(self) -> None:
        import tempfile

        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, indent=2, ensure_ascii=False) + "\n"
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".permissions-", suffix=".tmp")
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ---- accessors ------------------------------------------------------
    @property
    def mode(self) -> str:
        """The baseline mode in force (the environment wins over the store)."""
        if self._damaged:
            return "ask"  # its deny rules are unknown, so allow nothing
        with _LOCK:
            stored = self._data.get("mode")
        # configured() reads the environment first, but it ranks below the store.
        return _valid_mode(os.environ.get("PROVER_PERMISSION_MODE") or stored
                           or settings.configured("permission_mode"))

    @mode.setter
    def mode(self, value: str) -> None:
        if value not in VALID_MODES:
            raise ValueError(f"invalid permission mode: {value}")
        with _LOCK:
            self._data["mode"] = value

    def rules(self) -> dict[str, dict[str, Any]]:
        with _LOCK:
            return dict(self._data.get("rules", {}))

    def add_rule(self, tool: str, pattern: str, allow: bool, note: str = "") -> str:
        """Add (or overwrite) an exact rule, returning its stable ID."""
        tool = tool.strip()
        if not tool:
            raise ValueError("tool name required")
        rid = _stable_id(tool, pattern)
        with _LOCK:
            self._data.setdefault("rules", {})[rid] = {
                "tool": tool,
                "pattern": pattern,
                "allow": bool(allow),
                "note": note,
            }
        return rid

    def remove_rule(self, rid: str) -> bool:
        with _LOCK:
            rules = self._data.setdefault("rules", {})
            return rules.pop(rid, None) is not None

    def get_rule(self, rid: str) -> dict[str, Any] | None:
        with _LOCK:
            return self._data.get("rules", {}).get(rid)

    def lookup(self, tool: str, args: str | dict = "", cwd: Path | None = None) -> str | None:
        """Resolve the decision for (tool, args): 'allow' | 'deny' | None.

        A matching deny pattern always wins. A matching allow pattern comes
        next, so it can carve an exception out of a deny for the whole tool;
        then the rules without a pattern, deny first.

        ``args`` are the call's arguments. A plain string is matched as is.
        """
        cwd = cwd or Path.cwd()
        with _LOCK:
            rules = list(self._data.get("rules", {}).values())
        found = set()
        for r in rules:
            if not isinstance(r, dict) or r.get("tool") != tool:
                continue
            # Only a literal true allows, and a deny whose pattern is not text
            # covers every call: a typo must not open anything.
            allow = r.get("allow") is True
            pattern = r.get("pattern", "")
            if not isinstance(pattern, str):
                if allow:
                    continue
                pattern = ""
            if not pattern or (_allows if allow else _denies)(pattern, args, cwd):
                found.add((allow, bool(pattern)))
        for allow, specific in ((False, True), (True, True), (False, False), (True, False)):
            if (allow, specific) in found:
                return "allow" if allow else "deny"
        return None

    def check(self, tool: str, args: str | dict = "", cwd: Path | None = None) -> str:
        """Full decision: rule override, else baseline mode.

        Returns 'allow' | 'deny'. yolo always allows; ask defaults to deny
        (an explicit rule can still allow); auto defaults to allow.

        When the store was never persisted (no permissions.json) and no mode is
        configured the user has not opted in: only explicit deny rules block,
        so the gate never breaks tooling by default.
        """
        decision = self.lookup(tool, args, cwd)
        if decision is not None:
            return decision
        if not self.enforced:
            # No permissions.json: the user never opted into the ACL. Keep the
            # gate open (so tooling keeps working) but never let that be silent.
            if not _warned_no_acl:
                _warned_no_acl.add(True)
                import sys

                print("[permissions warn] no permissions.json — the tool ACL is "
                      "inactive; every tool runs ungated. Run /permissions or "
                      "create ~/.prover/permissions.json to enforce modes.",
                      file=sys.stderr)
            return "allow"
        mode = self.mode
        if mode in ("yolo", "auto"):
            return "allow"
        return "deny"

    def reload(self) -> None:
        """Re-read the store from disk (another instance may have saved)."""
        with _LOCK:
            self._loaded_mtime = self._stat_mtime()
            self._read()


def _changes(tool: str, args: dict) -> bool:
    """Whether a call can change something: files, or with a command anything."""
    return tool in ("bash", "edit", "write") or (tool == "fill_gaps" and bool(args.get("write")))


def acl_before_tool_call(store: PermissionStore | None = None, cwd: Path | None = None,
                         ask: Callable[[Any], bool] | None = None):
    """Return an async ``before_tool_call`` hook for the agent loop (step C).

    ``loop.run_agent_loop`` accepts a ``before_tool_call(call) -> (blocked,
    reason)`` callback invoked before each tool runs. The gate re-reads the
    store on every call so rules saved mid-session (e.g. via the TUI's
    ``/permissions remember deny``) apply immediately.

    Semantics follow :meth:`PermissionStore.check`: an explicit rule decides;
    otherwise baseline modes apply when the user has opted in. ``cwd`` is the
    directory the tools resolve relative paths against.

    ``ask(call)`` puts a call to somebody who is there to answer: one that runs a
    command or changes a file, where no rule decides and the mode is ``ask``.
    """
    if store is None:
        store = PermissionStore()

    async def gate(call):
        # Another instance (TUI /permissions, CLI) may have written rules
        # since this gate was built — pick them up live. The read is a cheap
        # JSON parse of a small file, once per tool call.
        mtime = store._stat_mtime()
        if mtime != getattr(store, "_loaded_mtime", None):
            store.reload()
        try:
            if ask is None or store._damaged:
                decision = store.check(call.name, call.arguments, cwd)
            else:
                decision = store.lookup(call.name, call.arguments, cwd)
                if (decision is None and _changes(call.name, call.arguments)
                        and not (store.enforced and store.mode != "ask") and not ask(call)):
                    return True, "the user did not allow this call"
        except Exception as exc:  # noqa: BLE001 — a failed check must not let the call through
            return True, f"permission check for tool {call.name!r} failed: {exc}"
        if decision == "deny":
            return True, f"permission denied for tool {call.name!r} by ACL"
        return False, None

    return gate


_LOCK = threading.Lock()
_warned_no_acl: set[bool] = set()
