"""Read one Lean statement for human review, independently of a model or compiler."""

from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from pathlib import Path

from . import lean
from .operations import digest
from .validate import runs_code

_NAME = r"[^\W\d][\w']*"
_HEADER = re.compile(rf"(theorem|lemma)\s+({_NAME}(?:\.{_NAME})*)\s*")
_CLOSE = dict(zip("([{⦃⟨", ")]}⦄⟩", strict=True))
_KINDS = {"(": "explicit", "{": "implicit", "[": "instance", "⦃": "strict implicit"}
_COMMAND = re.compile(
    r"\b(?:theorem|lemma|example|axiom|def|instance|import|open|namespace|"
    r"syntax|macro|set_option|abbrev|variable|sorry|admit|by)\b"
)
_MAX_BYTES = 1024 * 1024


def _clean(text: str) -> str:
    if re.search(r"\r(?!\n)", text) or any(
            c not in "\n\t\r" and unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in text):
        raise ValueError("remove control or invisible formatting characters before review")
    return text.strip()


def _top_level(text: str) -> str:
    """Mask balanced subexpressions, preserving offsets for splitting at outer delimiters."""
    out, ends = list(text), []
    for i, c in enumerate(text):
        if c in _CLOSE:
            ends.append(_CLOSE[c])
        elif c in _CLOSE.values() and (not ends or c != ends.pop()):
            raise ValueError("mismatched delimiters in statement")
        if ends:
            out[i] = " "
    if ends:
        raise ValueError("unclosed delimiter in statement")
    return "".join(out)


def _binders(text: str, origin: str) -> list[dict]:
    """Read grouped explicit, implicit and type-class binders, plus bare forall binders."""
    groups = []
    top = _top_level(text) if text.lstrip().startswith(tuple(_KINDS)) else ""
    start = 0
    for end, char in enumerate(top):
        if char not in _CLOSE.values():
            continue
        raw = text[start:end + 1].strip()
        if not raw or raw[0] not in _KINDS:
            raise ValueError(f"unsupported binder in {origin}")
        groups.append((_KINDS[raw[0]], raw[1:-1].strip()))
        start = end + 1
    if tail := text[start:].strip():
        groups.append(("explicit", tail))
    items = []
    for kind, body in groups:
        names, colon, typ = body.partition(":")
        if not colon and kind == "instance":
            names, typ = "", names
        ids = names.split()
        if (not ids and kind != "instance" or any(not re.fullmatch(_NAME, n) for n in ids)
                or ((colon or kind == "instance") and not typ.strip())):
            raise ValueError(f"unsupported {origin} binder")
        items.append({"kind": kind, "origin": origin, "names": ids, "type": typ.strip() or None})
    return items


def describe(statement: str) -> dict:
    """A conservative visual breakdown. Type inference and equivalence require separate checks."""
    masked = lean.mask_comments(statement).strip()
    if any(c in masked for c in ('"', "«", "»", "`", "#", ";")) or runs_code(statement):
        raise ValueError("expected a single theorem without commands or quoted syntax")
    decl = _HEADER.match(masked)
    if not decl:
        raise ValueError("expected a named Lean theorem or lemma")
    rest = masked[decl.end():]
    # Only a placeholder may follow the signature. Preserve the original bytes for the pin.
    rest, assignment, body = rest.partition(":=")
    if ((assignment and not re.fullmatch(r"(?:by\s+)?sorry", body.strip()))
            or _COMMAND.search(rest) or statement.count(":=") != masked.count(":=")):
        raise ValueError("review one declaration with no proof or just ':= by sorry'")
    split = _top_level(rest).find(":")
    if split < 0:
        raise ValueError("missing theorem type")
    binders = _binders(rest[:split], "declaration")
    target = rest[split + 1:].strip()
    premises = []
    for _ in range(128):
        if not target or target.startswith(":"):
            raise ValueError("missing conclusion")
        flat = _top_level(target)
        if quantifier := re.match(r"(?:∀|forall\b)\s*", target):
            comma = flat.find(",")
            if comma < 0:
                raise ValueError("expected a comma after the universal quantifier")
            quantified = target[quantifier.end():comma].strip()
            if bound := re.fullmatch(rf"({_NAME})\s*(?:∈|≤|≥|<|>)\s*.+", quantified, re.DOTALL):
                premises.append(quantified)
                quantified = bound[1]
            if not quantified:
                raise ValueError("empty universal quantifier")
            binders.extend(_binders(quantified, "forall"))
            target = target[comma + 1:].strip()
        elif arrow := re.search(r"→|->", flat):
            left = target[:arrow.start()].strip()
            # An arrow under another connective or quantifier need not be a top-level implication.
            if re.search(r"∃|↔|<->|\b(?:if|let|fun|exists)\b", flat[:arrow.start() + 2]):
                break
            if not left:
                raise ValueError("empty premise")
            premises.append(left)
            target = target[arrow.end():].strip()
        else:
            break
    else:
        raise ValueError("too many quantified variables or implications")
    # The distinction between a proof and a parameter is semantic. Surface
    # likely hypotheses without hiding any of the other binders.
    propositions = {n for b in binders if b["type"] == "Prop" for n in b["names"]}
    likely = []
    for b in binders:
        typ = b["type"] or ""
        if b["kind"] == "instance" or not typ:
            continue
        if typ in propositions or re.search(r"[=≠≤≥<>∈∣∧∨¬↔]|\b(?:False|True|Even|Odd|Prime)\b",
                                             typ.replace("->", "→")):
            likely.append(f"{' '.join(b['names'])} : {typ}")
    return {"declaration": decl[2], "binders": binders, "premises": likely + premises, "conclusion": target}


def review(statement: str, passage: str = "", warning: str = "") -> dict:
    statement, passage, warning = map(_clean, (statement, passage, warning))
    if len(statement) > 65536:
        raise ValueError("statement too large for review")
    details = describe(statement)
    pin = digest(json.dumps([passage, statement, warning], ensure_ascii=False, separators=(",", ":")))
    return {"original": passage, "statement": statement, "statement_sha256": digest(statement),
            "review_sha256": pin, "warning": warning, "review_required": True, "proved": False,
            "compiled": None, **details}


def read_review(source: str, passage: str | None) -> dict:
    """Accept plain Lean, a formalize result or a structured agent response. Recompute all fields."""
    if source == "-":
        text = sys.stdin.read(_MAX_BYTES + 1)
    else:
        path = Path(source)
        if not path.is_file() or path.stat().st_size > _MAX_BYTES:
            raise ValueError("expected a regular file of at most 1 MiB")
        text = path.read_bytes().decode("utf-8")
    if len(text.encode()) > _MAX_BYTES:
        raise ValueError("review input exceeds 1 MiB")
    if not text.lstrip().startswith("{"):
        block = re.fullmatch(r"```(?:lean4?)?[ \t]*\r?\n(.*)\r?\n```", text.strip(), re.DOTALL)
        return review(block[1] if block else text, passage or "")
    try:
        obj = json.loads(text)
    except RecursionError as exc:
        raise ValueError("review JSON nested too deeply") from exc
    for key in ("result", "structuredContent"):
        if isinstance(obj, dict) and key in obj:
            obj = obj[key]
    if not isinstance(obj, dict) or not isinstance(obj.get("statement"), str):
        raise ValueError("expected a formalization with a Lean statement")  # noqa: TRY004
    original, warning = obj.get("original", ""), obj.get("warning", "")
    if not isinstance(original, str) or not isinstance(warning, str):
        raise ValueError("expected text in original and warning")  # noqa: TRY004
    if passage and original and passage.strip() != original.strip():
        raise ValueError("supplied passage differs from the recorded original")
    if obj.get("compiled") is False:
        warning = "The source reports a failed compilation. " + warning
    result = review(obj["statement"], original or passage or "", warning)
    for key in ("statement_sha256", "review_sha256"):
        if key in obj and obj[key] != result[key]:
            raise ValueError(f"review input changed since {key} was recorded")
    return result


def save_project(report: dict, path: Path, confirmation: str) -> None:
    """Create a new private task file only after an exact review confirmation."""
    if path.suffix != ".json":
        raise ValueError("--save-project expects a new .json file")
    if confirmation != report["review_sha256"]:
        raise ValueError("--confirm must match the review SHA-256 for this passage and statement")
    task = {"id": report["declaration"], "split": "private", "statement": report["statement"],
            "statement_sha256": report["statement_sha256"]}
    if report["original"]:
        task["passage"] = report["original"]
    data = json.dumps({"review_sha256": confirmation, "warning": report["warning"], "tasks": [task]},
                      ensure_ascii=False, indent=2) + "\n"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
        out.write(data)


def render(report: dict) -> str:
    lines = ["Original passage", report["original"] or "(none supplied)", "", "Proposed Lean statement",
             report["statement"], "", "Quantified variables and binders"]
    for binder in report["binders"]:
        names = " ".join(binder["names"]) or "(anonymous)"
        lines.append(f"  {names} : {binder['type'] or '(inferred)'}   [{binder['kind']}, {binder['origin']}]")
    if not report["binders"]:
        lines.append("  (none written)")
    lines += ["", "Possible premises (syntax only)", *(f"  {p}" for p in report["premises"] or ["(none detected)"]),
              "", "Conclusion", report["conclusion"]]
    if report.get("warning"):
        lines += ["", "Warning", report["warning"]]
    lines += ["", "Check each quantifier, assumption and conclusion against the original passage.",
              "This comparison cannot establish equivalence or prove the theorem.",
              f"Statement SHA-256  {report['statement_sha256']}", f"Review SHA-256     {report['review_sha256']}"]
    return "\n".join(lines)
