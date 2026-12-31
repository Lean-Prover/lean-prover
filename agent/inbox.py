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
    from .tactic_search import MODES

    reply = sub.add_parser("reply", help="answer a workspace question with text or a proposed proof")
    reply.add_argument("directory", type=Path)
    reply.add_argument("turn", help="turn ID from prover inbox")
    reply.add_argument("--message", help="reply text of up to 4000 characters, optional with --search")
    attachment = reply.add_mutually_exclusive_group()
    attachment.add_argument("--candidate", help="unapplied proposal JSON file or - for stdin")
    attachment.add_argument("--search", choices=MODES, help="search in a trusted project and attach only after Lean replay")
    reply.add_argument("--attempts", type=int, help="1–24 Lean attempts with --search (default 8)")
    reply.add_argument("--seed", action="append", help="opening tactic for --search, repeatable")
    reply.set_defaults(fn=command, ai_options=True, no_model=True, offline=True)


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


def _search(brief, mode, attempts, seeds, answered):
    """Only explicit CLI options can supply tactics. The brief identifies the saved gap."""
    from . import sdk
    from .check import verified_reply
    from .proofkit import digest

    path, base, line = (brief.get(k) for k in ("path", "base_sha256", "line"))
    if (not isinstance(path, str) or not path.endswith(".lean") or Path(path).is_absolute()
            or ".." in Path(path).parts or not isinstance(base, str) or not re.fullmatch("[a-f0-9]{64}", base)
            or type(line) is not int or line < 1 or not brief.get("local_check")):
        raise ValueError("search needs a file brief with a line and revision")
    root = Path.cwd()
    target = root / path
    if target.resolve(strict=True) != target or not target.is_file():
        raise ValueError("search requires a regular project path without symlinks")

    def call(name, args):
        reply = sdk.call(name, args, workspace=root, cancelled=answered)
        if not reply["ok"]:
            raise ValueError(reply["error"])
        return reply["result"]

    args = {"path": path, "base_sha256": base, "line": line, "search": mode, "attempts": attempts}
    if seeds:
        args["proofs"] = seeds
    trial = call("try_proofs", args)
    outcome = {"search": mode, "attempts_used": trial["attempts_used"], "termination": trial["termination"]}
    if (trial["termination"] != "closed" or trial.get("base_sha256") != base
            or trial.get("written") is not False or not trial.get("source")):
        return None, {**outcome, "error": "search left the gap open", "results": trial["results"]}
    patch = {"path": path, "base_sha256": base, "source": trial["source"]}
    review = call("review_patch", patch)
    check = review["check"]
    proposal_hash = digest(patch["source"])
    if (review.get("ok") is not True or not verified_reply(check, proposal_hash, base)
            or review.get("sha256") != proposal_hash
            or review.get("written") is not False or review.get("base_sha256") != base
            or review.get("source") != patch["source"]):
        return None, {**outcome, "error": "file did not pass review with kernel replay", "check": check}
    return patch, {**outcome, "sha256": review["sha256"], "check": check}


def _reply(directory: Path, turn: str, message: str | None, candidate: str | None, *,
           search=None, attempts=None, seeds=None) -> dict:
    from . import review

    item = _question(directory, turn)
    brief = item["brief"]
    destination = directory / f"answer-{turn}.json"
    if destination.exists():
        raise ValueError("this turn already has a reply")
    if not search and (attempts is not None or seeds):
        raise ValueError("--attempts and --seed require --search")
    text = message.strip() if message is not None else ""
    if (not text and not search) or len(text) > 4000 or any(c in text for c in _UNSAFE):
        raise ValueError("expected a reply of 1–4000 characters without directional controls or nulls")
    evidence = {}
    patch = None
    if search:
        patch, evidence = _search(brief, search, 8 if attempts is None else attempts, seeds, destination.exists)
        if patch is None:
            return {"ok": False, "turn": turn, "attached": False, "verified": False, **evidence}
        if not text:
            count = evidence["attempts_used"]
            unit = "attempt" if count == 1 else "attempts"
            text = f"Lean replayed the proposed file after {count} search {unit}. Please review it."
    elif candidate:
        patch = review.load(candidate, unapplied=True)
    data = {"turn": turn, "message": text}
    if patch:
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

    if _question(directory, turn) != item:
        raise ValueError("question changed while preparing the reply")
    # Link a complete file without replacing another agent's response.
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8") as temp:
        json.dump(data, temp, ensure_ascii=False, allow_nan=False)
        temp.flush()
        try:
            os.link(temp.name, destination)
        except FileExistsError:
            raise ValueError("this turn already has a reply") from None
    return {"ok": True, "turn": turn, "attached": bool(patch), "verified": bool(search), **evidence}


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
            result = _reply(directory, args.turn, args.message, args.candidate,
                            search=args.search, attempts=args.attempts, seeds=args.seed)
        print(json.dumps(result, allow_nan=False))
        return 1 if result.get("ok") is False else 0
    except (ValueError, TypeError, OSError, RecursionError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
