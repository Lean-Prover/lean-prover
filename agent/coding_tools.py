"""File-editing tools — Tau tau_coding/tools.py port (Tau 37a9e43 src/tau_coding/tools.py), lean-adapted.

Ports the subset of Tau's coding tools the session needs: read (head/tail
truncation), edit (exact match, overlap + duplicate checks, unified patch),
line-ending detection, and size formatting.  The ``bash`` tool already lives
in ``agent/prover_loop.py`` semantics via lake; images are shimmed through
``agent/image_processing.py`` (Pillow optional).
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import os
import secrets
import signal
import stat
from dataclasses import dataclass
from pathlib import Path

MAX_READ_BYTES = 50 * 1024
MAX_READ_LINES = 2000
HEAD_HISTORY_LINES = 8
_OUTPUT_TAIL_BYTES = 8 * 1024


@dataclass(frozen=True, slots=True)
class ImageSupportState:
    """Whether the active model supports inline images (tau ImageSupportState)."""

    supported: bool = False


def normalize_path(path: str | Path, cwd: Path | None = None) -> Path:
    """Resolve a tool path against the session working directory."""
    p = Path(path)
    if p.is_absolute():
        return p
    return (cwd or Path.cwd()) / p


def format_size(num_bytes: int) -> str:
    """Human-readable size (tau format_size)."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{num_bytes} B"


def detect_line_ending(text: str) -> str:
    """Detect the dominant line ending of file content (tau detect_line_ending)."""
    crlf = text.count("\r\n")
    cr = text.count("\r") - crlf
    lf = text.count("\n") - crlf
    if crlf >= max(cr, lf) and crlf > 0:
        return "\r\n"
    if cr > lf and cr > 0:
        return "\r"
    return "\n"


def truncate_for_read(content: str, *, max_bytes: int = MAX_READ_BYTES, max_lines: int = MAX_READ_LINES) -> tuple[str, bool]:
    """Truncate content for tool display, head-first (tau read truncation).

    Returns the (possibly truncated) text plus a truncated flag. A cut text
    holds the first lines, a marker saying what is missing, and the last lines.
    """
    lines = content.splitlines(keepends=True)
    data = content.encode("utf-8", errors="replace")
    if len(data) <= max_bytes and len(lines) <= max_lines:
        return content, False
    tail_count = min(HEAD_HISTORY_LINES, max(1, max_lines // 4)) if max_lines > 1 else 0
    tail = "".join(lines[-tail_count:]) if tail_count else ""
    if len(tail.encode("utf-8", errors="replace")) > max_bytes // 4:
        tail, tail_count = "", 0
    room = max_bytes - len(tail.encode("utf-8", errors="replace"))
    head_count = 0
    head_bytes = 0
    for line in lines[:max_lines - tail_count]:
        size = len(line.encode("utf-8", errors="replace"))
        if head_bytes + size > room:
            break
        head_count += 1
        head_bytes += size
    if head_count:
        omitted = f"{len(lines) - head_count - tail_count} more lines truncated after the first {head_count}"
    else:  # a single line is longer than the limit
        head_bytes = room
        omitted = f"{format_size(len(data) - max_bytes)} truncated inside the first line"
    head = data[:head_bytes].decode("utf-8", errors="ignore")
    return f"{head}\n[... {omitted}]\n{tail}", True


def generate_unified_patch(old: str, new: str, *, path: str = "") -> str:
    """Unified diff of an edit, mirroring path + broad context (tau parity)."""
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    diff = difflib.unified_diff(
        old_lines, new_lines, fromfile=f"a/{path}", tofile=f"b/{path}", n=3
    )
    patch = "".join(diff)
    if patch and not patch.endswith("\n"):
        patch += "\n"
    return patch or "(no changes)"


def _check_overlapping_spans(spans: list[tuple[int, int]]) -> int | None:
    """Return the index of the first overlapping edit span, or None."""
    import itertools

    ordered = sorted(range(len(spans)), key=lambda i: spans[i][0])
    for prev, cur in itertools.pairwise(ordered):
        if spans[cur][0] < spans[prev][1]:
            return cur
    return None


def apply_edits_to_normalized_content(
    content: str,
    edits: list[dict],
    *,
    line_ending: str = "\n",
    path: str = "",
) -> tuple[str, str, str | None]:
    """Apply a batch of exact-match edits to file content.

    Mirrors tau's ``apply_edits_to_normalized_content``: each edit is an
    exact string match; duplicate matches and overlapping ranges are errors.
    Returns (new_content, unified_patch, error_or_None).

    Input may arrive unnormalized: when ``line_ending`` is not ``\n`` the
    content is first stripped to LF, edits are applied on LF, and the result
    is restored to ``line_ending``.
    """
    if line_ending != "\n":
        content = content.replace(line_ending, "\n")
    spans: list[tuple[int, int, str]] = []
    for index, edit in enumerate(edits):
        old = str(edit.get("old_string", ""))
        new = str(edit.get("new_string", ""))
        if not old:
            return content, "", f"edit {index}: old_string is empty"
        start = content.find(old)
        if start == -1:
            return content, "", f"edit {index}: old_string not found in content"
        if content.find(old, start + 1) != -1:
            return content, "", (
                f"edit {index}: old_string found multiple times in content"
            )
        spans.append((start, start + len(old), new))
    overlap = _check_overlapping_spans([(s, e) for s, e, _ in spans])
    if overlap is not None:
        return content, "", f"edit {overlap}: overlaps an earlier edit"
    result = []
    cursor = 0
    for start, end, replacement in sorted(spans):
        result.append(content[cursor:start])
        result.append(replacement)
        cursor = end
    result.append(content[cursor:])
    normalized_new = "".join(result)
    patch = generate_unified_patch(content, normalized_new, path=path)
    if line_ending != "\n":
        normalized_new = normalized_new.replace("\n", line_ending)
    return normalized_new, patch, None


_FILE_LOCKS: dict[str, asyncio.Lock] = {}
_FILE_LOCKS_MAX = 512


def file_lock(path: str | Path) -> asyncio.Lock:
    """Per-path asyncio lock (tau's _file_lock registry) to serialize edits.

    Bounded LRU: long-lived sessions that touch many distinct files must not
    leak one lock per path forever, so the oldest unlocked entry is evicted past the cap.
    """
    try:
        key = str(normalize_path(path).resolve())
    except OSError:
        key = str(normalize_path(path))
    lock = _FILE_LOCKS.get(key)
    if lock is None:
        if len(_FILE_LOCKS) >= _FILE_LOCKS_MAX:
            for oldest_key, oldest_lock in list(_FILE_LOCKS.items()):
                if not oldest_lock.locked():
                    _FILE_LOCKS.pop(oldest_key, None)
                    break
        lock = asyncio.Lock()
        _FILE_LOCKS[key] = lock
    else:
        # Refresh recency so the cap evicts the least-recently-used path.
        _FILE_LOCKS.pop(key)
        _FILE_LOCKS[key] = lock
    return lock


_MAX_RAW_READ_BYTES = 50 * 1024 * 1024  # 50 MiB safety cap for read/edit


def _resolve_workspace_path(raw_path: str | Path, cwd: Path | None) -> tuple[Path | None, str | None]:
    """Resolve raw_path and ensure it stays within the session workspace root."""
    root = (cwd or Path.cwd()).resolve()
    candidate = normalize_path(raw_path, root)
    try:
        resolved = candidate.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        return None, f"invalid path: {exc}"
    if not resolved.is_relative_to(root):
        return None, f"path escapes workspace root: {raw_path}"
    parts = resolved.relative_to(root).parts
    if ({".git", ".ssh", ".aws", ".prover", ".gnupg"} & set(parts)
            or resolved.name == ".env" or resolved.name.startswith(".env.")):
        return None, f"private configuration path: {raw_path}"
    return resolved, None


def _atomic_write_text(path: Path, content: str) -> None:
    """Replace the file in one step; keep its permission bits, write line endings as given."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    # 0o666 leaves the mode of a new file to the umask, as any other program does.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            if path.exists():
                os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class _CommandOutput(asyncio.Protocol):
    """The start and the end of what a command printed; the middle of a flood is dropped."""

    def __init__(self) -> None:
        self._head = bytearray()
        self._tail = bytearray()
        self._dropped = 0
        self.closed = asyncio.Event()

    def data_received(self, data: bytes) -> None:
        room = MAX_READ_BYTES - _OUTPUT_TAIL_BYTES - len(self._head)
        self._head += data[:room]
        self._tail += data[room:]
        extra = len(self._tail) - _OUTPUT_TAIL_BYTES
        if extra > 0:
            del self._tail[:extra]
            self._dropped += extra

    def connection_lost(self, exc: Exception | None) -> None:
        self.closed.set()

    def text(self) -> tuple[str, bool]:
        """The output for the model, and whether part of it is missing."""
        if not self._dropped:
            return truncate_for_read((self._head + self._tail).decode("utf-8", errors="replace"))
        head = self._head.decode("utf-8", errors="ignore")
        tail = self._tail.decode("utf-8", errors="ignore")
        return f"{head}\n[... {format_size(self._dropped)} truncated]\n{tail}", True


async def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the shell and everything it started, also when the shell is already gone."""
    # start_new_session made the shell the leader of a group named after its pid.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=5)


def create_coding_tools(cwd: Path | None = None, image_support: ImageSupportState | None = None) -> list[dict]:
    """The full coding tool set (tau create_coding_tools, lean-adapted).

    Lean notes: ``bash`` delegates to a lake-safe shell; ``edit`` applies
    ``apply_edits_to_normalized_content``; image content in reads is noted as
    omitted when the provider cannot accept images (and Pillow is optional).
    """
    image_support = image_support or ImageSupportState()

    async def read_execute(args: dict) -> dict:
        path, path_err = _resolve_workspace_path(args.get("path", ""), cwd)
        if path_err or path is None:
            return {"is_error": True, "content": f"read failed: {path_err}"}
        try:
            st = path.stat()
            if not path.is_file():
                return {"is_error": True, "content": f"read failed: not a regular file: {path}"}
            if st.st_size > _MAX_RAW_READ_BYTES:
                return {"is_error": True, "content": f"read failed: file too large ({format_size(st.st_size)})"}
            raw = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            return {"is_error": True, "content": f"read failed: {exc}"}
        from .image_processing import (
            ImageProcessingFailure,
            detect_image_kind,
            process_image,
        )

        kind = detect_image_kind(raw)
        if kind is not None:
            if not image_support.supported:
                return {"content": f"(image file {kind}, {format_size(len(raw))}; inline images not supported by the active model — image content omitted)"}
            processed = process_image(raw)
            if isinstance(processed, ImageProcessingFailure):
                return {"content": f"(image file {format_size(len(raw))}; could not inline: {processed.reason})"}
            import base64

            return {"content": "", "image": {"data": base64.b64encode(processed.data).decode("ascii"), "mime": f"image/{processed.kind}"}}
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {"content": f"(binary file, {format_size(len(raw))})"}
        try:
            offset = int(args.get("offset", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            return {"is_error": True, "content": "read failed: offset must be an integer"}
        offset = max(offset, 0)
        if offset:
            content = "".join(content.splitlines(keepends=True)[offset:])
        text, truncated = truncate_for_read(content)
        result: dict = {"content": text}
        if truncated:
            result["truncated"] = True
        return result

    async def edit_execute(args: dict) -> dict:
        path, path_err = _resolve_workspace_path(args.get("path", ""), cwd)
        if path_err or path is None:
            return {"is_error": True, "content": f"edit failed: {path_err}"}
        edits_raw = args.get("edits") or ([args] if args.get("old_string") is not None else [])
        if not edits_raw or not isinstance(edits_raw, list):
            return {"is_error": True, "content": "edit requires edits list or old_string"}
        for e in edits_raw:
            if not isinstance(e, dict):
                return {"is_error": True, "content": "each edit must be an object"}
            if not isinstance(e.get("old_string"), str) or not isinstance(e.get("new_string"), str):
                return {"is_error": True, "content": "edit failed: old_string and new_string must be strings "
                                                     "(an empty new_string deletes the text)"}
        async with file_lock(path):
            try:
                if not path.is_file():
                    return {"is_error": True, "content": f"read failed: not a regular file: {path}"}
                if path.stat().st_size > _MAX_RAW_READ_BYTES:
                    return {"is_error": True, "content": "read failed: file too large"}
                # Not read_text: it turns every line ending into LF.
                original = (await asyncio.to_thread(path.read_bytes)).decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return {"is_error": True, "content": f"read failed: {exc}"}
            line_ending = detect_line_ending(original)
            if original.replace(line_ending, "\n").replace("\n", line_ending) != original:
                # Mixed endings: restoring a single one would change untouched lines.
                line_ending = "\n"
            # apply_edits_to_normalized_content normalizes content to LF and
            # restores line_ending itself, so pass the original content and
            # only normalize the edit strings (which must match LF content).
            edits = []
            for e in edits_raw:
                old_s, new_s = e["old_string"], e["new_string"]
                if line_ending != "\n":
                    old_s = old_s.replace(line_ending, "\n")
                    new_s = new_s.replace(line_ending, "\n")
                edits.append({"old_string": old_s, "new_string": new_s})
            new_content, patch, error = apply_edits_to_normalized_content(original, edits, line_ending=line_ending, path=str(path))
            if error:
                return {"is_error": True, "content": error}
            try:
                await asyncio.to_thread(_atomic_write_text, path, new_content)
            except OSError as exc:
                return {"is_error": True, "content": f"write failed: {exc}"}
            return {"content": patch}

    async def write_execute(args: dict) -> dict:
        path, path_err = _resolve_workspace_path(args.get("path", ""), cwd)
        if path_err or path is None:
            return {"is_error": True, "content": f"write failed: {path_err}"}
        content = args.get("content")
        if not isinstance(content, str):
            return {"is_error": True, "content": "write failed: content must be a string"}
        async with file_lock(path):
            try:
                await asyncio.to_thread(_atomic_write_text, path, content)
            except OSError as exc:
                return {"is_error": True, "content": f"write failed: {exc}"}
            return {"content": f"wrote {format_size(len(content.encode('utf-8')))} to {path}"}

    async def bash_execute(args: dict) -> dict:
        from .lean import child_env, sandbox_cmd, strict_sandbox

        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return {"is_error": True, "content": "bash requires a command"}
        try:
            timeout_s = int(args.get("timeout", 120) or 120)
        except (TypeError, ValueError, OverflowError):
            return {"is_error": True, "content": "bash timeout must be an integer"}
        if timeout_s <= 0:
            timeout_s = 120

        # Our own pipe, not asyncio's PIPE: with that, waiting for the shell also
        # waits for every background child that still holds the pipe.
        output = _CommandOutput()
        target = cwd or Path.cwd()
        try:
            argv = ["/bin/sh", "-c", command]
            if strict_sandbox():
                argv = sandbox_cmd(argv, target)
        except OSError as exc:
            return {"is_error": True, "content": f"spawn failed: {exc}"}
        read_fd, write_fd = os.pipe()
        try:
            pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: output, os.fdopen(read_fd, "rb", buffering=0))
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=write_fd,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(target),
                env=child_env(),
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            return {"is_error": True, "content": f"spawn failed: {exc}"}
        finally:
            os.close(write_fd)
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout_s)
        except (TimeoutError, asyncio.CancelledError) as exc:
            await _kill_process_group(proc)
            pipe.close()
            if isinstance(exc, asyncio.CancelledError):
                raise
            text = output.text()[0].rstrip("\n")
            return {"is_error": True, "content": f"{text}\ncommand timed out after {timeout_s} s".lstrip("\n")}
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(output.closed.wait(), timeout=0.5)
        text, truncated = output.text()
        notes = ""
        if proc.returncode or not text:
            notes += f"\n(exit {proc.returncode})"
        if not output.closed.is_set():
            # The pipe stays open and is drained, so the child does not die writing to it.
            notes += "\n(a background process is still running)"
        if notes:
            text = (text.rstrip("\n") + notes).lstrip("\n")
        result: dict = {"content": text}
        if proc.returncode:
            result["exit_code"] = proc.returncode
        if truncated:
            result["truncated"] = True
        return result

    return [
        {
            "name": "read",
            "description": "Read a file's content with bounded output",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "description": "skip this many lines first"},
                },
                "required": ["path"],
            },
            "execute": read_execute,
        },
        {
            "name": "edit",
            "description": (
                "Replace text in a file. `old_string` must occur exactly once, so give enough of what is around it. "
                "Several changes to one file go into `edits`; either all are made or none."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string", "description": "empty to delete the text"},
                    "edits": {
                        "type": "array",
                        "description": "instead of old_string and new_string",
                        "items": {
                            "type": "object",
                            "properties": {"old_string": {"type": "string"}, "new_string": {"type": "string"}},
                            "required": ["old_string", "new_string"],
                        },
                    },
                },
                "required": ["path"],
            },
            "execute": edit_execute,
        },
        {
            "name": "write",
            "description": "Write a file's full content (creates directories as needed)",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
            "execute": write_execute,
        },
        {
            "name": "bash",
            "description": "Run a shell command in the session working directory",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "integer", "description": "seconds, default 120"},
                },
                "required": ["command"],
            },
            "execute": bash_execute,
        },
    ]
