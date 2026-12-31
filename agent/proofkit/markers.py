"""Lexical hints shared by the local editor and its isolated analysis branch.

Only Lean reports real goals. This pass finds visible source markers, with
Unicode character offsets, without reading any project configuration. It
does not parse macros, syntax quotations or interpolated expressions.
"""

from __future__ import annotations

import io
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass

# Consume character literals before interpreting a contained double quote.
# Test the literal's first character before the name boundary, so the regex
# engine can skip ordinary words in long source files.
_SPECIAL = re.compile(
    r"""--|/-|«|r(?<![\w']r)#*"|"|'(?<![\w']')(?:\\(?:x[\da-fA-F]{2}|u[\da-fA-F]{4}|.)|[^'\\\r\n])'"""
)
_NESTED = re.compile(r"/-|-/")
_QUOTE = re.compile(r'\\.?|"')
_HOLE = re.compile(r"sorry|admit|\?_")
_BY = re.compile(r":=\s*by$")
_COMMAND = re.compile(
    r"(?:end|namespace|section|variable|def|theorem|lemma|example|instance|axiom|"
    r"structure|class|inductive|private|protected|attribute)\b|@\["
)


@dataclass(frozen=True, slots=True)
class Marker:
    line: int
    offset: int
    raw: str
    first: int
    end: int
    group: str
    # Empty bullets and trailing := by need a caret, other markers are selected.
    caret: int | None = None

    @property
    def token(self) -> str:
        return self.raw[self.first : self.end]


def _part(char: str) -> bool:
    return (
        char.isalnum()
        or char in "_'.′!?`"
        or unicodedata.category(char).startswith("M")
    )


def masked_lines(source: str) -> Iterator[tuple[str, str, int]]:
    """Keep line and column offsets exact, even across CRLF or nested comments."""
    depth = 0
    terminator = ""
    escaped = False
    offset = 0
    for raw in io.StringIO(source, newline=""):
        line = raw.rstrip("\r\n")
        # Ordinary lines need no mask or temporary strings. Only skip
        # regex matching when there is no open comment or quoted span.
        if not depth and not terminator:
            if "--" in line:
                start = line.index("--")
                if not line[:start].strip():
                    yield line, line[:start] + " " * (len(line) - start), offset
                    offset += len(raw)
                    continue
            elif not ("/-" in line or '"' in line or "'" in line or "«" in line):
                yield line, line, offset
                offset += len(raw)
                continue
        i = 0
        pieces = []
        while i < len(line):
            if depth:
                found = _NESTED.search(line, i)
                end = found.end() if found else len(line)
                if found:
                    depth += 1 if found[0] == "/-" else -1
                pieces.append(" " * (end - i))
                i = end
            elif terminator:
                # A quoted value is code, so an indented string after a
                # bullet counts as its body. Its contents are opaque.
                if escaped:
                    found = _QUOTE.search(line, i)
                    end = found.end() if found else len(line)
                    if found and found[0] == '"':
                        terminator = ""
                else:
                    closing = line.find(terminator, i)
                    end = len(line)
                    if closing >= 0:
                        end = closing + len(terminator)
                        terminator = ""
                pieces.append("~" * (end - i))
                i = end
            else:
                found = _SPECIAL.search(line, i)
                if found is None:
                    pieces.append(line[i:])
                    break
                pieces.append(line[i : found.start()])
                i = found.end()
                token = found[0]
                if token == "--":
                    pieces.append(" " * (len(line) - found.start()))
                    break
                if token == "/-":
                    depth = 1
                    pieces.append("  ")
                else:
                    pieces.append("~" * len(token))
                    escaped = token == '"'
                    if token == "«":
                        terminator = "»"
                    elif token == '"':
                        terminator = '"'
                    elif token.startswith("r"):
                        terminator = '"' + token[1:-1]
        yield line, "".join(pieces), offset
        offset += len(raw)


def _insertion(raw: str, end: int) -> int:
    trailing = raw[end:]
    if not trailing.strip():
        return len(raw)
    # Preserve whitespace before a trailing comment.
    return end


def _empty(line: int, offset: int, raw: str, start: int, end: int) -> Marker:
    return Marker(line, offset, raw, start, end, "empty", _insertion(raw, end))


def markers(source: str, *, include_empty: bool = True) -> Iterator[Marker]:
    """Report explicit tokens and optionally empty tactic blocks in document order."""
    # Most `:= by` lines have a body. Keep the coordinates until the next
    # nonblank line resolves this, then build a marker only for an empty block.
    pending: tuple[int, int, str, int, int] | None = None
    level, bullet = 0, False
    for line, (raw, code, offset) in enumerate(masked_lines(source), 1):
        possible_token = "sorry" in code or "admit" in code or "?_" in code
        if not possible_token and pending is None and (
            not include_empty or ("by" not in code and "·" not in code)
        ):
            continue
        body = code.strip()
        if not body:
            continue
        if pending:
            indent = len(code) - len(code.lstrip())
            if indent <= level and (bullet or _COMMAND.match(body)):
                yield _empty(*pending)
            pending = None
        for match in _HOLE.finditer(code) if possible_token else ():
            start, end = match.span()
            if (start and _part(code[start - 1])) or (
                end < len(code) and _part(code[end])
            ):
                continue
            group = "holes" if match[0] == "?_" else "admissions"
            yield Marker(line, offset, raw, start, end, group)
        if include_empty and (body == "·" or (body.endswith("by") and _BY.search(body))):
            level = len(code) - len(code.lstrip())
            bullet = body == "·"
            stop = len(code.rstrip())
            pending = (line, offset, raw, stop - (1 if bullet else 2), stop)
    if pending:
        yield _empty(*pending)


def isolated_bullets(source: str, placeholder: str) -> tuple[str, list[int]]:
    """Insert an analysis placeholder in a private string only, never in a file."""
    if placeholder not in ("skip", "sorry"):
        raise ValueError("Unexpected analysis placeholder.")
    if "·" not in source:
        return source, []
    parts: list[str] = []
    lines: list[int] = []
    cursor = 0
    for item in markers(source):
        if item.token != "·" or item.caret is None:
            continue
        at = item.offset + item.caret
        parts.extend((source[cursor:at], " " + placeholder))
        lines.append(item.line)
        cursor = at
    if not lines:
        return source, []
    parts.append(source[cursor:])
    return "".join(parts), lines
