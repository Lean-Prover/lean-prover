"""Exchange task questions and unverified proposals with a local workspace."""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

_MAX_SOURCE = 512 * 1024
_MAX_DOCUMENT = 4 * 1024 * 1024
_UNSAFE = "\0\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
_TURN = re.compile(r"[0-9a-f]{32}")


def add_commands(sub) -> None:
    inbox = sub.add_parser("inbox", help="read one question from a local workspace agent directory")
    inbox.add_argument("directory", type=Path)
    mode = inbox.add_mutually_exclusive_group()
    mode.add_argument("--wait", type=int, default=0, metavar="SECONDS", help="wait up to 300 seconds for a question")
    mode.add_argument("--turn", help="read an earlier question and its reply")
    inbox.set_defaults(fn=command)
    reply = sub.add_parser("reply", help="answer a workspace question without running Lean or editing source")
    reply.add_argument("directory", type=Path)
    reply.add_argument("turn", help="turn ID from prover inbox")
    reply.add_argument("--message", required=True, help="reply text of up to 4000 characters")
    reply.add_argument("--candidate", help="unapplied proposal JSON file or - for stdin")
    reply.set_defaults(fn=command)


def _read(path: Path) -> dict:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("expected a regular inbox file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected a regular inbox file")
        data = stream.read(_MAX_DOCUMENT + 1)
    if len(data) > _MAX_DOCUMENT:
        raise ValueError("inbox document exceeds 4 MiB")
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict):
        raise TypeError("expected an inbox object")
    return value


def _question(directory: Path, turn: str) -> dict:
    if not _TURN.fullmatch(turn):
        raise ValueError("invalid turn ID")
    item = _read(directory / f"question-{turn}.json")
    if (item.get("turn") != turn or item.get("schema_version") != "1"
            or not isinstance(item.get("question"), str) or not isinstance(item.get("brief"), dict)):
        raise ValueError("invalid workspace question")
    return item


def _inbox(directory: Path, turn: str | None, wait: int) -> dict:
    if not 0 <= wait <= 300:
        raise ValueError("--wait must be between 0 and 300 seconds")
    if turn:
        question = _question(directory, turn)
        path = directory / f"answer-{turn}.json"
        try:
            answer = _read(path)
        except FileNotFoundError:
            answer = None
        return {**question, "pending": answer is None, "answer": answer}
    deadline = time.monotonic() + wait
    while True:
        answers = set()
        questions = []
        for path in directory.iterdir():
            match = re.fullmatch(r"(question|answer)-([0-9a-f]{32})\.json", path.name)
            if match:
                if match[1] == "answer":
                    answers.add(match[2])
                else:
                    questions.append((path.lstat().st_mtime_ns, match[2]))
        for _, key in sorted(questions):
            if key not in answers:
                return {**_question(directory, key), "pending": True}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"pending": False}
        time.sleep(min(remaining, 0.4))


def _reply(directory: Path, turn: str, message: str, candidate: str | None) -> dict:
    from . import review

    brief = _question(directory, turn)["brief"]
    text = message.strip()
    if not 1 <= len(text) <= 4000 or any(c in text for c in _UNSAFE):
        raise ValueError("expected a reply of 1–4000 characters without directional controls or nulls")
    data = {"turn": turn, "message": text}
    if candidate:
        patch = review.load(candidate, unapplied=True)
        path = brief.get("path")
        if (not isinstance(path, str) or not brief.get("local_check") or Path(path).is_absolute()
                or ".." in Path(path).parts or patch["base_sha256"] != brief.get("base_sha256")
                or patch["path"] not in (path, str(Path.cwd() / path))):
            raise ValueError("candidate must match the brief's project-relative path and revision")
        source = patch["source"]
        if (not source.strip() or len(source.encode()) > _MAX_SOURCE or any(c in source for c in _UNSAFE)
                or source == brief.get("source")):
            raise ValueError("expected a changed source up to 512 KiB without directional controls or nulls")
        data["candidate"] = {**patch, "path": path}

    # Link a complete file without replacing another agent's response.
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8") as temp:
        json.dump(data, temp, ensure_ascii=False, allow_nan=False)
        temp.flush()
        try:
            os.link(temp.name, directory / f"answer-{turn}.json")
        except FileExistsError:
            raise ValueError("this turn already has a reply") from None
    return {"ok": True, "turn": turn, "attached": bool(candidate), "verified": False}


def command(args) -> int:
    try:
        directory = args.directory
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise ValueError("expected a workspace agent directory")
        if _read(directory / "session.json") != {"schema_version": "1", "kind": "lean-prover-inbox"}:
            raise ValueError("unknown inbox format")
        if args.cmd == "inbox":
            result = _inbox(directory, args.turn, args.wait)
        else:
            result = _reply(directory, args.turn, args.message, args.candidate)
        print(json.dumps(result, allow_nan=False))
        return 0
    except (ValueError, TypeError, OSError, RecursionError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
