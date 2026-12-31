"""Durable proof sessions — JSONL log per run under ~/.prover/sessions/.

A session records the full event stream of one `prove()` call plus the final
Result summary. Sessions let you inspect, resume-ish, and diff proof attempts
after the process exits.

Override the dir with PROVER_SESSIONS_DIR (handy for tests and CI).
Set PROVER_NO_SESSIONS=1 to disable recording entirely.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Self


def recording_disabled() -> bool:
    return os.getenv("PROVER_NO_SESSIONS", "").strip().lower() in {"1", "true", "yes", "on"}


def _default_dir() -> Path:
    from ..paths import ProverPaths

    return ProverPaths().sessions_dir


def sessions_dir() -> Path:
    return _default_dir()


def _sanitize(text: str, fallback: str = "proof") -> str:
    slug = re.sub(r"\W+", "_", text)[:40].strip("_")
    return slug or fallback


def _lock_live(fh) -> bool:
    """Mark/test a transcript as being written: False when another live run holds it."""
    if os.name == "nt":
        return True
    import fcntl

    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


class Session:
    """One JSONL file for one proof attempt."""

    def __init__(self, problem_id: str | None = None, enabled: bool = True) -> None:
        self._enabled = bool(enabled)
        self._fh = None
        self.path: Path | None = None
        self.id = self._new_id(problem_id)

    @staticmethod
    def _new_id(problem_id: str | None) -> str:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        nonce = secrets.token_hex(3)
        suffix = _sanitize(problem_id or "")
        return f"{stamp}-{nonce}-{suffix}" if suffix else f"{stamp}-{nonce}"

    def open(self) -> bool:
        """Prepare the session file. Returns False if recording is off."""
        if not self._enabled or recording_disabled():
            return False
        if self._fh is not None:
            self.close()
        d = sessions_dir()
        d.mkdir(parents=True, exist_ok=True)
        for _ in range(8):
            candidate = d / f"{self.id}.jsonl"
            try:
                self._fh = candidate.open("x", encoding="utf-8")
                self.path = candidate
                _lock_live(self._fh)
                return True
            except FileExistsError:
                self.id = f"{self.id}-{secrets.token_hex(2)}"
        self.path = d / f"{self.id}.jsonl"
        self._fh = self.path.open("w", encoding="utf-8")
        return True

    def write(self, rec: dict) -> None:
        if self._fh is None:
            return
        try:
            line = json.dumps(rec, ensure_ascii=False, default=str)
            # Escape Unicode line separators so splitlines()/JSONL readers
            # never split a single record into broken fragments.
            line = line.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029").replace("\u0085", "\\u0085")
            self._fh.write(line + "\n")
            self._fh.flush()
        except (OSError, TypeError):
            pass

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.flush()
                os.fsync(self._fh.fileno())
            except (OSError, ValueError):
                pass
            finally:
                try:
                    self._fh.close()
                finally:
                    self._fh = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def read_session(path: Path) -> list[dict]:
    """Read back all dict records from a session file."""
    records: list[dict] = []
    with path.open("r", encoding="utf-8", errors="replace", newline="\n") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
    return records


def list_sessions() -> list[Path]:
    d = sessions_dir()
    if not d.exists():
        return []
    return sorted((p for p in d.glob("*.jsonl") if p.name != "index.jsonl" and not p.name.endswith(".export.jsonl")), reverse=True)
