"""Single-file Lean refactoring previews. Lean checks each proposed revision."""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_right
from dataclasses import dataclass, replace
from pathlib import Path

from . import check, fill, lean, leantool

_ACTIONS = ("extract", "factor", "rename", "normalize", "format", "merge", "exercise", "repair")
TOOL = {
    "name": "refactor",
    "description": ("Preview a checked change to simple top-level Lean declarations. "
                    "Use rename_project with a fully qualified theorem and new_name to check built importers. "
                    "Never writes. An exercise deliberately fails proof verification."),
    "inputSchema": {
        "type": "object", "required": ["path", "action"],
        "properties": {
            "path": {"type": "string"},
            "action": {"type": "string", "enum": [*_ACTIONS, "rename_project"]},
            "declaration": {"type": "string", "description": "Name to change. Optional for format, omitted for merge."},
            "new_name": {"type": "string", "description": "Fresh simple identifier for rename or factor."},
            "width": {"type": "integer", "minimum": 40, "maximum": 160,
                      "description": "Preferred line width for format. Default 100."},
            "kind": {"type": "string", "enum": ["theorem", "lemma"], "description": "For normalize."},
            "source": {"type": "string", "description": "Second complete file using only imports already present, for merge."},
            "proof": {"type": "string", "description": "One replacement tactic for repair, without 'by'."},
            "base_sha256": {"type": "string"},
        },
    },
}

_IDENT = r"[^\W\d][\w']*"
_NAME = rf"{_IDENT}(?:\.{_IDENT})*"
_DECL = re.compile(rf"(theorem|lemma|def) +({_NAME})(?=[ :({{\[]|$)")
_CONTEXT = re.compile(r"(?:import|namespace|section|variable|open|end|universe|include|omit)(?: +.*)?")
_TIMEOUT = 300


@dataclass(frozen=True)
class _Decl:
    name: str
    kind: str
    line: int
    start: int
    end: int
    doc: int | None = None

    def split(self, text: str) -> tuple[str, str]:
        """A theorem statement with an unambiguous assignment."""
        if self.kind == "def":
            raise ValueError("this action requires a theorem or lemma")
        block = text[self.start:self.end]
        head, sep, proof = block.partition(":=")
        if (not sep or ":" not in head or re.search(r"\b(let|where|by)\b", head)
                or any(head.count(a) != head.count(b) for a, b in ("()", "[]", "{}"))
                or lean.mask_comments(head) != head):
            raise ValueError("expected a simple theorem statement ending in :=")
        return head + sep, proof


_SIMP = re.compile(r"^@\[simp\] +")


def _parse(text: str) -> list[_Decl]:
    """Find editable spans. Fail if we cannot account for a top-level command."""
    masked = lean.mask_comments(text)
    if any(c in masked for c in ('"', '«', '`', '\t')):
        raise ValueError("quoted syntax, strings and tabs are unsupported")
    commands = []
    indent = 0
    for row in re.finditer(r"(?m)^( *)(\S.*)", masked):
        code = row[2].rstrip()
        if _DECL.match(_SIMP.sub("", code)) or _CONTEXT.fullmatch(code):
            commands.append(row)
            indent = len(row[1])
        elif (len(row[1]) <= indent or not commands
              or re.match(r"(?:#|@|axiom\b|example\b|instance\b|set_option\b)", code)):
            line = masked.count("\n", 0, row.start()) + 1
            raise ValueError(f"unsupported command on line {line}")
    result = []
    lines, last = 1, 0
    for i, match in enumerate(commands):
        attr = _SIMP.match(match[2])
        offset = attr.end() if attr else 0
        start = match.start(2) + offset
        lines += text.count("\n", last, start)
        last = start
        stop = commands[i + 1].start() if i + 1 < len(commands) else len(text)
        end = start + len(masked[start:stop].rstrip())
        if decl := _DECL.match(match[2][offset:]):
            result.append(_Decl(decl[2], decl[1], lines, start, end))
        elif end > match.end() and not match[2].startswith("variable"):
            raise ValueError(f"unsupported command on line {lines}")
    if not result:
        raise ValueError("no named declarations")
    return result


def _ranges(project, setup, folder, text, command, **extra):
    """Map Lean's LF-normalized UTF-8 ranges to positions in the original text."""
    source = folder / "Parsed.lean"
    data = text.replace("\r\n", "\n").encode()
    source.write_bytes(data)
    result = leantool.call(project, {"command": command, "file": str(source),
                                   "options": setup["options"], **extra}, folder, _TIMEOUT)
    rows = result["commands" if command == "scan" else "proofs"]
    records = [*rows, *(step for row in rows for step in row.get("steps", []))]
    positions = sorted({item[k] for item in records for k in ("start", "stop")})
    crlf = [m.end() - n for n, m in enumerate(re.finditer("\r\n", text), 1)]
    where, previous, index = {}, 0, 0
    for byte in positions:
        if byte < 0 or byte > len(data):
            raise ValueError("invalid Lean source location")
        index += len(data[previous:byte].decode())
        where[byte], previous = index + bisect_right(crlf, index), byte
    for row in records:
        row["start"], row["stop"] = where[row["start"]], where[row["stop"]]
    return rows


def _proof_steps(project, setup, folder, text, d):
    def byte(pos):
        return len(text[:pos].replace("\r\n", "\n").encode())

    rows = _ranges(project, setup, folder, text, "steps", within=[[byte(d.start), byte(d.end)]])
    if len(rows) != 1 or (rows[0]["start"], rows[0]["stop"]) != (d.doc, d.end):
        raise ValueError("Lean could not identify an intact tactic proof")
    return rows[0]


def _commands(project, setup, folder, text: str, spans: list[_Decl]) -> list[_Decl]:
    """Check every editable span against the parser, also when elaboration failed."""
    commands = _ranges(project, setup, folder, text, "scan")
    kinds = {"Lean.Parser.Command.declaration", "lemma", "Batteries.Tactic.Lemma.lemmaCmd"}
    declarations = [c for c in commands if c["kind"] in kinds]
    if len(declarations) != len(spans):
        raise ValueError("could not account for every Lean declaration")
    checked = []
    for d, command in zip(spans, declarations, strict=True):
        start, end = command["start"], command["stop"]
        prefix = lean.mask_comments(text[start:d.start]).lstrip()
        if (start > d.start or end != d.end or (prefix and not _SIMP.fullmatch(prefix))
                or (command["kind"] != "Lean.Parser.Command.declaration" and d.kind != "lemma")):
            raise ValueError(f"unexpected declaration boundary on line {d.line}")
        checked.append(replace(d, doc=start))
    return checked


def _match(spec: check.Module, spans: list[_Decl]) -> dict[str, _Decl]:
    by_line = {s.line: s for s in spans}
    found = {}
    for c in spec.written():
        span = by_line.pop(c["line"], None)
        if not span or not ("." + c["name"]).endswith("." + span.name):
            raise ValueError(f"cannot safely locate {c['name']}")
        found[c["name"]] = span
    if by_line:
        raise ValueError("Lean did not identify every declaration")
    return found


def _uses(project: leantool.Project, folder: Path) -> dict[str, list[str]]:
    """Include dependencies from proof terms, which check.compare deliberately ignores."""
    obj = folder / f"{check.MODULE}.olean"
    parts = [str(p) for ext in ("", ".server", ".private") if (p := Path(str(obj) + ext)).is_file()]
    answer = leantool.call(project, {"command": "status", "files": [[check.MODULE, parts]]}, folder, _TIMEOUT)
    return {d["name"]: d["uses"] for d in answer["modules"][0]["declared"]}


def _extract(text, selection, spans, spec, uses):
    keep, todo = set(), list(selection)
    while todo:
        current = todo.pop()
        if current in keep:
            continue
        if current not in uses or current not in spans:
            raise ValueError(f"missing dependencies for {current}")
        keep.add(current)
        todo.extend(uses[current])
    for key, span in sorted(spans.items(), key=lambda pair: pair[1].start, reverse=True):
        if key not in keep:
            start = span.doc if span.doc is not None else span.start
            line = text.rfind("\n", 0, start) + 1
            if not text[line:start].strip():
                start = line
            end = span.end
            rest = re.match(r" *\r?\n", text[end:])
            text = text[:start] + text[end + (rest.end() if rest else 0):]
    spec.constants = {k: v for k, v in spec.constants.items() if k in keep or v["line"] is None}
    return text


def _semantic_rename(project, path, text, start, short, new):
    """Resolve repeated references with Lean rather than rewriting all matching words."""
    from .lsp import LeanLSP

    line = text.count("\n", 0, start)
    prefix = text[text.rfind("\n", 0, start) + 1:start]
    position = {"line": line, "character": len(prefix.encode("utf-16-le")) // 2}
    with LeanLSP(project.root, path) as client:
        if not client.open_file() or client.source != text:
            raise ValueError("Lean could not load the original file for rename")
        version, _ = client.diagnostics()
        reply = client._request("textDocument/rename", {"textDocument": {"uri": client.uri},
                                                        "position": position, "newName": new})
        edit = (reply or {}).get("result") or {}
        if not client.has_revision(text, version) or set(edit) != {"changes"} or set(edit["changes"]) != {client.uri}:
            raise ValueError("rename requires local single-file edits from Lean")
        edits = edit["changes"][client.uri]
    if not edits or any(edit["newText"] != new for edit in edits):
        raise ValueError("unexpected rename edits from Lean")
    ranges = []
    for edit in edits:
        left, right = edit["range"]["start"], edit["range"]["end"]
        ranges.append((left["line"], left["character"], right["line"], right["character"]))
    return rename_edits(text, ranges, short, new)


def rename_edits(text, ranges, short, new):
    """Apply Lean's UTF-16 reference spans while preserving explicit qualifiers."""
    from .lsp import apply_text_edits

    width = len(short.encode("utf-16-le")) // 2
    edits, expected = [], []
    for line, start, end_line, end in ranges:
        if line != end_line or start < 0 or end - start < width:
            raise ValueError("unexpected rename range from Lean")
        # If Lean selected a qualifier, check the separating dot as well as the name.
        dot = "." if start < end - width else ""
        span = {"start": {"line": line, "character": end - width - len(dot)},
                "end": {"line": line, "character": end}}
        expected.append({"range": span, "newText": dot + short})
        edits.append({"range": span, "newText": dot + new})
    if apply_text_edits(text, expected) != text:
        raise ValueError("reference text does not match the theorem name")
    return apply_text_edits(text, edits)


def _rename(project, path, text, name, new, spans, spec, uses):
    """Rename a theorem and unambiguous proof references confirmed by Lean."""
    d = spans[name]
    d.split(text)
    short = name.split(".")[-1]
    renamed = name.removesuffix(short) + new
    old = spec.constants.pop(name)
    spec.constants[renamed] = {**old, "name": renamed}
    start = d.start + text[d.start:d.end].index(d.name, len(d.kind)) + len(d.name) - len(short)
    edits = [start]
    for user, refs in uses.items():
        if name not in refs:
            continue
        other = spans[user]
        head, body = other.split(text)
        matches = list(re.finditer(rf"(?<![\w']){re.escape(short)}(?![\w'])", lean.mask_comments(body)))
        if len(matches) != 1:
            return _semantic_rename(project, path, text, start, short, new)
        edits.append(other.start + len(head) + matches[0].start())
    for pos in sorted(edits, reverse=True):
        text = text[:pos] + new + text[pos + len(short):]
    return text


def _context(goal: str) -> tuple[list[tuple[list[str], str]], str]:
    """Read the local context printed by Lean at one tactic position."""
    hypotheses, turnstile, target = goal.rpartition("⊢")
    if not turnstile or not target.strip():
        raise ValueError("Lean did not report a goal at this position")
    groups: list[tuple[list[str], str]] = []
    for line in hypotheses.splitlines():
        if not line or line.startswith("case "):
            continue
        if line.startswith(" ") and groups:
            names, body = groups[-1]
            groups[-1] = names, body + " " + line.strip()
            continue
        names, sep, body = line.partition(" : ")
        # A local definition can be generalized to an explicit argument. Lean
        # rejects the helper if its proof depends on unfolding the definition.
        body = body.partition(" := ")[0]
        if not sep or not names or not body or ":=" in body:
            raise ValueError("cannot capture this local context")
        groups.append((names.split(), body))
    return groups, target.strip()


def _capture(groups, target: str, proof: str) -> tuple[str, list[str]]:
    """Keep referenced locals and the earlier binders needed for their types."""
    names = [name for group, _ in groups for name in group]
    if len(set(names)) != len(names):
        raise ValueError("cannot capture shadowed local names")
    # Some tactics consult the whole context without naming any hypotheses.
    needed = set(re.findall(_IDENT, lean.mask_comments(target + " " + proof)))
    if needed.intersection({"assumption", "contradiction", "grind", "omega", "linarith", "aesop", "simp_all"}):
        needed.update(names)
    bindings = []
    for group, body in reversed(groups):
        if len(group) == 1 and group[0].startswith("inst✝"):
            bindings.append((f"[{body}]", []))
        else:
            selected = [n for n in group if n in needed]
            if not selected:
                continue
            if not all(re.fullmatch(_IDENT, n) for n in selected):
                raise ValueError("cannot capture an inaccessible hypothesis")
            bindings.append((f"({' '.join(selected)} : {body})", selected))
        needed.update(re.findall(_IDENT, body))
    bindings.reverse()
    return "".join(" " + b for b, _ in bindings), [n for _, ns in bindings for n in ns]


def _factor(text: str, d: _Decl, new: str, steps: list[dict], site: str, args: dict) -> tuple[str, dict]:
    d.split(text)
    choices = []
    for step in steps:
        code = text[step["start"]:step["stop"]]
        have = re.fullmatch(rf"have\s+({_IDENT})\s*:\s*(.+?)\s*:=\s*(.+)", code, re.DOTALL)
        if have and (not site or site == have[1]):
            choices.append((step, have))
        elif code == "sorry" and site == "sorry":
            choices.append((step, None))
    if not choices or (site and len(choices) != 1):
        raise ValueError("select a typed have or tactic gap using declaration:local_name or declaration:sorry")
    step, have = choices[0]
    if not step["goals"]:
        raise ValueError("the selected step has no goal")
    groups, target = _context(step["goals"][0])
    start, stop = step["start"], step["stop"]
    if have:
        target, proof = have[2], have[3]
        if re.search(r"\b(let|by|where)\b", target) or lean.mask_comments(target) != target:
            raise ValueError("expected a simple type for the local hypothesis")
        start += have.start(3)
    else:
        proof = "sorry"
    if re.fullmatch(r"(?:by\s+)?sorry", proof):
        proof = "by " + _tactic(args)
    elif "proof" in args:
        raise ValueError("proof is only supported for factoring a gap")
    binders, names = _capture(groups, target, proof)
    # Preserve explicitly qualified declaration names and surrounding namespaces.
    helper = d.name.rpartition(".")[0]
    helper = f"{helper}.{new}" if helper else new
    insertion = d.doc if d.doc is not None else d.start
    indent = text[text.rfind("\n", 0, insertion) + 1:insertion]
    if indent.strip():
        raise ValueError("expected the declaration on its own line")
    nl = "\r\n" if "\r\n" in text else "\n"
    declaration = f"theorem {helper}{binders} : {target} := {proof}"
    call = " ".join([helper, *names])
    if not have:
        call = "exact " + call
    source = (text[:insertion] + declaration + nl + nl + indent + text[insertion:start]
              + call + text[stop:])
    return source, {"helper": helper, "captured": names, "line": text.count("\n", 0, start) + 1}


def _tactic(args):
    from .validate import runs_code

    tactic = args.get("proof", "first | rfl | assumption | simp | decide").strip()
    if (not tactic or len(tactic.splitlines()) != 1 or lean.mask_comments(tactic) != tactic
            or runs_code(tactic) or re.search(r"(?:#|\b(?:axiom|theorem|lemma|def|section|namespace|end)\b)", tactic)):
        raise ValueError("proof must be a single tactic line without comments")
    return tactic


def _repair(project, path, setup, folder, text, spans, args, result):
    """Replace a single failing tactic. Only the reference copy has a temporary gap."""
    diag = leantool.compile_file(project, path, setup, "Original", folder, _TIMEOUT)
    errors = result["diagnostics"] = diag.errors()
    lines = {e["line"] for e in errors}
    if len(lines) != 1:
        raise ValueError("repair requires exactly one failing line")
    line = lines.pop()
    name = args["declaration"]
    targets = [d for d in spans if (("." + name).endswith("." + d.name) or ("." + d.name).endswith("." + name))
               and d.line <= line <= d.line + text.count("\n", d.start, d.end)]
    if len(targets) != 1:
        raise ValueError("failing line is outside the selected declaration")
    d = targets[0]
    head, body = d.split(text)
    tactic = _tactic(args)
    if not re.match(r"\s*by\b", body):
        raise ValueError("repair requires a tactic proof")
    rows = body.split("\n")
    i = line - d.line - head.count("\n")
    if i < 0:
        raise ValueError("the failure is in the statement")
    prefix = re.match(r" *by +" if i == 0 else r" +", rows[i])
    if not prefix or not rows[i].strip():
        raise ValueError("cannot locate the failing tactic")
    rows[i] = prefix[0] + tactic + ("\r" if rows[i].endswith("\r") else "")
    before, after = text[:d.start] + head, text[d.end:]
    stub = before + " by sorry" + "\n" * body.count("\n") + after
    return stub, before + "\n".join(rows) + after, d


def repair_spec(project, path, setup, folder, text, declaration) -> str:
    """Derive a fresh reference for reviewing a repair of the saved, failing proof."""
    if not declaration or path.read_bytes() != text.encode():
        raise ValueError("repair requires the original source and declaration")
    folder = folder / "repair"
    folder.mkdir(exist_ok=True)
    spans = _commands(project, setup, folder, text, _parse(text))
    stub, _, repaired = _repair(project, path, setup, folder, text, spans, {"declaration": declaration}, {})
    # Confirm the qualified name using Lean, including for an otherwise broken file.
    proof = _proof_steps(project, setup, folder, text, repaired)
    if not ("." + proof["decl"]).endswith("." + declaration):
        raise ValueError("the broken proof does not match the requested name")
    if path.read_bytes() != text.encode():
        raise ValueError("source changed during repair")
    return stub


def _merge_sources(text: str, extra: str) -> str:
    """Reuse the destination's built imports and retain comments on removed imports."""
    def imports(source):
        masked = lean.mask_comments(source)
        for row in re.finditer(r"(?m)^ *(import) +([^\n]*)", masked):
            name = row[2].strip()
            if not re.fullmatch(_NAME, name):
                raise ValueError("merge expects one simple import per line")
            yield name, row.start(1), row.start(2)

    available = {name for name, _, _ in imports(text)}
    pieces, cursor = [], 0
    for name, start, module in imports(extra):
        if name not in available:
            raise ValueError(f"merge requires {name} to be imported by the destination")
        # Only remove the two tokens. A block comment may cross the import line.
        pieces.append(extra[cursor:start])
        between = extra[start + len("import"):module]
        cursor = module + len(name)
        if between.strip():
            pieces.append(between)
        else:
            while cursor < len(extra) and extra[cursor] == " ":
                cursor += 1
    pieces.append(extra[cursor:])
    newline = "\r\n" if "\r\n" in text else "\n"
    body = "".join(pieces).replace("\r\n", "\n").lstrip("\n").replace("\n", newline)
    separator = "" if text.endswith(newline * 2) else newline if text.endswith(newline) else newline * 2
    return text + separator + body


def _format(project, setup, folder, text, args, result):
    """Use Lean's parser and formatter, independently checking the compiled revision."""
    width = args.get("width", 100)
    if type(width) is not int or not 40 <= width <= 160:
        raise ValueError("expected a line width between 40 and 160")
    if set(args) - {"path", "action", "width", "declaration", "base_sha256"}:
        raise ValueError("unexpected arguments for format")
    clean = text.replace("\r\n", "\n")
    if "\r" in clean or ("\r\n" in text and clean.count("\n") != text.count("\r\n")):
        raise ValueError("format requires consistent LF or CRLF line endings")
    reference = folder / "Reference.lean"
    reference.write_bytes(clean.encode())
    spec = check.compile_spec(project, reference, setup, folder, _TIMEOUT)
    if not spec.written():
        raise ValueError("expected named declarations to format")
    request = {"command": "format", "file": str(reference), "options": setup["options"], "width": width}
    if "declaration" in args:
        ident = args["declaration"].strip()
        matches = [c for c in spec.written() if ident and ("." + c["name"]).endswith("." + ident)]
        if len(matches) != 1:
            raise ValueError(f"expected one declaration matching {ident}")
        request["line"] = matches[0]["line"]
    answer = leantool.call(project, request, folder, _TIMEOUT)
    changed = answer["source"]
    if "\r\n" in text:
        changed = changed.replace("\n", "\r\n")
    candidate = folder / "Candidate.lean"
    candidate.write_bytes(changed.encode())
    report = check.verify(project, candidate, setup, folder, spec=spec)
    if report.ok and report.replayed is not True:
        raise ValueError("kernel replay unavailable for formatting")
    result.update(width=width, declarations=answer["declarations"], changed_lines=answer["changed_lines"])
    return changed, report


def _preview(project, path, setup, folder, text, spans, args, result):
    action = args["action"]
    spans = _commands(project, setup, folder, text, spans)
    reference = folder / "Reference.lean"
    if action == "repair":
        stub, changed, repaired = _repair(project, path, setup, folder, text, spans, args, result)
        reference.write_bytes(stub.encode())
    else:
        reference.write_bytes(text.encode())
    spec = check.compile_spec(project, reference, setup, folder, _TIMEOUT)
    names = _match(spec, spans)
    if action == "merge":
        extra = args.get("source", "")
        changed = _merge_sources(text, extra)
        second = _commands(project, setup, folder, extra, _parse(extra))
        other = folder / "second"
        other.mkdir()
        additional = other / "Additional.lean"
        additional.write_bytes(extra.encode())
        more = check.compile_spec(project, additional, setup, other, _TIMEOUT)
        _match(more, second)
        conflicts = spec.constants.keys() & more.constants.keys()
        if conflicts:
            raise ValueError(f"conflicting declaration: {min(conflicts)}")
        spec.constants.update(more.constants)
    else:
        requested, site = args["declaration"], ""
        if action == "factor":
            requested, _, site = requested.partition(":")
        selected = []
        for ident in requested.split(",") if action == "extract" else [requested]:
            choices = [n for n in names if ("." + n).endswith("." + ident.strip())]
            if len(choices) != 1:
                raise ValueError(f"expected one declaration matching {ident}")
            selected.append(choices[0])
        name = selected[0]
        d = names[name]
        if action in ("rename", "factor"):
            new = args.get("new_name", "")
            if not re.fullmatch(_IDENT, new) or re.search(rf"(?<![\w']){re.escape(new)}(?![\w'])", lean.mask_comments(text)):
                raise ValueError("new_name must be a fresh simple identifier")
        if action == "extract":
            changed = _extract(text, selected, names, spec, _uses(project, folder / "spec"))
            result["included"] = [c["name"] for c in spec.written()]
        elif action == "rename":
            uses = _uses(project, folder / "spec")
            changed = _rename(project, path, text, name, new, names, spec, uses)
        elif action == "normalize":
            d.split(text)
            kind = args.get("kind", "theorem")
            if kind not in ("theorem", "lemma"):
                raise ValueError("kind must be theorem or lemma")
            block = re.sub(r"(?m) +(?=\r?$)", "", text[d.start:d.end])
            changed = text[:d.start] + kind + " " + block[len(d.kind):].lstrip() + text[d.end:]
        elif action == "factor":
            proof = _proof_steps(project, setup, folder, text, d)
            if proof["decl"] != name:
                raise ValueError("Lean did not locate the requested proof")
            changed, result["factor"] = _factor(text, d, new, proof["steps"], site, args)
        elif action == "exercise":
            head, _ = d.split(text)
            changed = text[:d.start] + head + " by sorry" + text[d.end:]
            result["intentional_gaps"] = [{"name": name, "line": d.line}]
        elif action == "repair":
            if d != repaired:
                raise ValueError("the broken proof does not match the requested name")
            if _proof_steps(project, setup, folder, text, d)["decl"] != name:
                raise ValueError("Lean did not locate the requested proof")
            result["repair_declaration"] = name
    candidate = folder / "Candidate.lean"
    candidate.write_bytes(changed.encode())
    report = check.verify(project, candidate, setup, folder, spec=spec)
    if action == "rename" and report.ok:
        callers = {caller for caller, references in uses.items() if name in references}
        updated = _uses(project, folder)
        renamed = name.removesuffix(name.split(".")[-1]) + new
        if name in updated or any(renamed not in updated.get(caller, []) for caller in callers):
            raise ValueError("the updated proof references do not match the original callers")
    return changed, report


def handle(path: Path, args: dict) -> dict:
    """Return a preview even on rejection. Never replace the source on disk."""
    raw = path.read_bytes()
    text = raw.decode()
    base = hashlib.sha256(raw).hexdigest()
    result = {"path": str(path), "source": text, "base_sha256": base, "diff": "", "ok": False, "written": False}
    try:
        if args.get("base_sha256", base) != base:
            raise ValueError("source changed since preview")
        action = args.get("action")
        if "width" in args and action != "format":
            raise ValueError("width is only available for format")
        if action not in _ACTIONS or (action not in ("merge", "format") and not args.get("declaration")):
            raise ValueError("expected a supported action and declaration")
        spans = [] if action == "format" else _parse(text)
        project = leantool.open_project(path)
        before = check.receipt(project, path)
        setup = leantool.file_setup(project, path)
        with project.workdir() as folder:
            if action == "format":
                source, report = _format(project, setup, folder, text, args, result)
            else:
                source, report = _preview(project, path, setup, folder, text, spans, args, result)
        if before != check.receipt(project, path) or path.read_bytes() != raw:
            raise ValueError("source changed during verification")
        report.file, report.receipt = str(path), before
        result.update(source=source, sha256=hashlib.sha256(source.encode()).hexdigest(),
                      diff=fill.diff(path.name, text, source), check=report.as_dict(),
                      ok=report.ok and action != "exercise")
    except (ValueError, leantool.LeanToolError, OSError) as exc:
        result["error"] = str(exc)
    return result
