"""The conversations of `prover chat`, kept so that they can go on later.

One file each, with one JSON object per line: first where the chat takes place, then
every message as it comes. When older messages have been folded into a summary, those
still in use follow it once more, and what stands above it no longer counts.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from .folding import without_thinking
from .messages import AgentMessage
from .paths import ProverPaths

_MESSAGE: TypeAdapter[AgentMessage] = TypeAdapter(AgentMessage)
_NAME = re.compile(r"[\w-][\w.-]{0,99}")


class Chat:
    """An open conversation: no other process has it open at the same time.

    Its file is made with the first message. The model's thinking is not kept, because
    it is of no use behind a system prompt or tools that have changed since."""

    def __init__(self, name: str | None, cwd: Path) -> None:
        self.name = name or f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:4]}"
        if not _NAME.fullmatch(self.name):
            raise ValueError(f"not a name for a chat: {self.name!r} (letters, digits, '-', '_' and '.')")
        self.path = _folder() / f"{self.name}.jsonl"
        self.cwd = cwd
        self.messages: list[AgentMessage] = []
        self._file = None
        if self.path.exists():
            self._open()
            self._file.seek(0)
            self.messages = _read(self._file)

    def add(self, *messages: AgentMessage) -> None:
        """Write messages down. A summary has to come with all that is still in use after it."""
        if self._file is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._open()
            self._write(json.dumps({"cwd": str(self.cwd), "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}, ensure_ascii=False))
        for message in messages:
            self._write(without_thinking(message).model_dump_json(exclude_none=True, exclude={"details"}))
        self._file.flush()

    def _write(self, line: str) -> None:
        self._file.write(line + "\n")

    def _open(self) -> None:
        self._file = os.fdopen(os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600), "a+", encoding="utf-8")
        if os.name != "nt":
            import fcntl

            try:
                fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError(f"the chat {self.name} is open in another terminal") from None


def last(cwd: Path) -> str | None:
    """The name of the chat that somebody used last in this folder."""
    used = []
    for path in _folder().glob("*.jsonl"):
        with suppress(OSError):
            used.append((path.stat().st_mtime, path))
    for _, path in sorted(used, reverse=True):
        with suppress(OSError, ValueError, AttributeError), path.open(encoding="utf-8") as fh:
            if json.loads(fh.readline()).get("cwd") == str(cwd):
                return path.stem
    return None


def _folder() -> Path:
    return ProverPaths().config_dir / "chats"


def _read(lines: Iterable[str]) -> list[AgentMessage]:
    found: list[AgentMessage] = []
    calls: set[str] = set()
    for line in lines:
        try:
            message = _MESSAGE.validate_json(line)
        except ValueError:                       # the first line, or one that was cut off when the process was killed
            continue
        if message.role == "compactionSummary":
            found, calls = [], set()
        elif message.role == "assistant":
            calls.update(call.id for call in message.tool_calls)
        elif message.role == "toolResult" and message.tool_call_id not in calls:
            continue                             # providers reject a result without its call
        found.append(message)
    return found
