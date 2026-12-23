"""JSONL codec for session entries — Tau session/jsonl.py port.

Uses ``splitlines()`` (handles U+2028/2029 as Tau documents) and round-trips
via ``json.dumps`` with ``ensure_ascii=False``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from .entries import SessionEntry


def entry_to_json_line(entry: SessionEntry) -> str:
    """Serialize one entry as a single JSONL line."""
    line = json.dumps(entry.to_dict(), ensure_ascii=False, default=str)
    return line.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029").replace("\u0085", "\\u0085")


def entries_from_json_lines(lines: Iterable[str]) -> list[SessionEntry]:
    """Parse JSONL text lines into typed entries (skips blank/corrupt lines)."""
    entries: list[SessionEntry] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            if isinstance(data, dict):
                entries.append(SessionEntry.from_dict(data))
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
    return entries
