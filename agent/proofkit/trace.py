"""Reconstruct the open frontier from the native proof_steps rows.

Nodes describe local tactic transitions. They carry no theorem verdict. Keep
identical goals distinct and avoid inferring closure from an error or a hole.
"""
from __future__ import annotations

import re
from collections import defaultdict, deque

from .markers import isolated_bullets, markers
from .report import digest


def goal_parts(goal: str) -> dict:
    context, sep, target = goal.rpartition("⊢")
    lines = context.strip().splitlines()
    case = lines.pop(0) if lines and lines[0].startswith("case ") else ""
    return {"case": case, "context": "\n".join(lines),
            "target": target.strip() if sep else goal.strip(), "raw": goal}


def plain_goals(rendered: str | None) -> list[str]:
    if not isinstance(rendered, str) or "⊢" not in rendered:
        return []
    # Lean 4.33's handlePlainGoal renders one fenced block per goal.
    # Older servers and saved sessions may use the original plain format.
    rendered = rendered.replace("\r\n", "\n").strip()
    if rendered.startswith("```"):
        blocks = re.split(r"\n```[ \t]*\n---[ \t]*\n```lean[ \t]*\n", rendered)
        if not blocks[0].startswith("```lean\n") or not blocks[-1].endswith("\n```"):
            return []
        blocks[0] = blocks[0].removeprefix("```lean\n")
        blocks[-1] = blocks[-1].removesuffix("\n```")
        return [block.strip() for block in blocks if "⊢" in block]
    # A case can contain multiline hypotheses, so do not split on each newline.
    return [part.strip() for part in re.split(r"\n\n(?=case |\S.*(?:\n|⊢))", rendered)
            if "⊢" in part]


def isolated_branch(source: str) -> tuple[str, list[int]]:
    """Keep parse-only placeholders out of the buffer and its proof certificate."""
    return isolated_bullets(source, "skip")


def choose_proof(proofs: list[dict], line: int) -> dict | None:
    available = [p for p in proofs if p.get("rows")]
    if not available:
        return None
    return max((p for p in available if p["line"] <= line), key=lambda p: p["line"],
               default=available[0])


def _key(goal: str) -> str:
    return re.sub(r"^case [^\n]+\n", "", goal.strip())


def proof_tree(proof: dict, source: str, hidden: list[int] | None = None) -> dict:
    """Match unchanged siblings, attach new subgoals to the focused goal.

    Lean supplies pretty-printed goals, without metavariable IDs. When several
    goals disappear and change at once we record the ambiguity in the trace.
    """
    rows = proof["rows"]
    nodes: list[dict] = []
    active: list[int] = []
    withheld: list[int] = []
    ambiguous = False
    steps = []
    private_lines = set(hidden or ())
    for index, row in enumerate(rows):
        raw = row["code"].strip()
        line = row["line"]
        placeholder = line in private_lines
        tactic = "" if placeholder else raw.removeprefix("·").strip()
        before = [nodes[i]["raw"] for i in active]
        after = row.get("goals", [])
        errors = row.get("errors", [])
        # A checked declaration can mention "sorry" in comments or string
        # literals. Only infer a gap from text in an incomplete Lean trace.
        incomplete = proof.get("sorry") or not proof.get("finished")
        gap = placeholder or (incomplete and any(m.group == "admissions" for m in markers(tactic)))
        if not all(isinstance(s, str) for s in after + errors):
            raise ValueError("Invalid Lean trace.")
        steps.append({
            "line": line, "code": tactic, "before": before, "after": after,
            "errors": [] if placeholder else errors, "premises": row.get("premises", []),
            "isolated": placeholder,
        })
        # Named case blocks can focus a later branch first. Match exact
        # pretty-printed identities before falling back to unnamed targets.
        # For indistinguishable residual goals keep the last sibling.
        next_active = [None] * len(after)
        available = set(active)
        for identity in (str.strip, _key):
            if not available or None not in next_active:
                break
            old = defaultdict(deque)
            for idx in active:
                if idx in available:
                    old[identity(nodes[idx]["raw"])].append(idx)
            for i in reversed(range(len(after))):
                if next_active[i] is not None:
                    continue
                candidates = old[identity(after[i])]
                if candidates:
                    next_active[i] = candidates.pop()
                    available.remove(next_active[i])
        kept = set(next_active)
        affected = [n for n in active if n not in kept]
        if not affected and active and (gap or errors or None in next_active):
            affected = active[:1]
        parent = affected[0] if affected else None
        changed = any(n is None for n in next_active)
        if len(affected) > 1 and changed:
            ambiguous = True
        for n in affected:
            item = nodes[n]
            item.update(tactic=tactic, line=line, step=index, errors=[] if placeholder else errors)
            if gap or n in kept:
                item["state"] = "open"
                if n not in kept:
                    withheld.append(n)
            elif errors:
                item["state"] = "failed"
                withheld.append(n)
            elif changed:
                item["state"] = "branch" if n == parent else "transition"
            else:
                item["state"] = "closed"
        if errors and parent is not None and not placeholder and not gap:
            nodes[parent]["state"] = "failed"
        for i, goal in enumerate(after):
            if next_active[i] is not None:
                continue
            n = len(nodes)
            next_active[i] = n
            nodes.append({
                **goal_parts(goal), "id": n, "parent": parent if parent is not None else -1,
                "line": line, "step": index, "state": "open", "tactic": "", "errors": [],
                "level": nodes[parent]["level"] + 1 if parent is not None else 0,
                "children": [],
            })
            if parent is not None:
                nodes[parent]["children"].append(n)
        active = [n for n in next_active if n is not None]
    frontier = list(dict.fromkeys([*active, *withheld]))
    # Incomplete traces never assign a green terminal state to an unknown gap.
    if nodes and not frontier and (not proof.get("finished") or proof.get("sorry")):
        nodes[-1]["state"] = "open" if not nodes[-1]["errors"] else "failed"
        frontier.append(len(nodes) - 1)
    return {
        "schema": "lean-prover-trace/v1", "source_sha256": digest(source),
        "name": proof["name"], "line": proof["line"], "nodes": nodes, "steps": steps,
        "open": frontier, "holes": hidden or [], "ambiguous": ambiguous,
        "finished": bool(proof.get("finished") and not proof.get("sorry") and not frontier),
    }


def _connective(expr: str) -> tuple[str, str, str] | None:
    """Read a simple printed binary proposition, preserving balanced operands.

    This deliberately limited recognizer proposes tactics only. It never
    substitutes for elaboration or claims equivalence of Lean expressions.
    """
    pairs = {"(": ")", "[": "]", "{": "}", "⟨": "⟩"}
    stack: list[str] = []
    splits = {}
    for n, char in enumerate(expr):
        if char in pairs:
            stack.append(pairs[char])
        elif char in pairs.values():
            if not stack or char != stack.pop():
                return None
        elif not stack:
            if char in "→↔∀∃⟶":
                return None
            if char in "∧∨=" and n and expr[n-1:n+2] == f" {char} ":
                splits.setdefault(char, n)
    if stack:
        return None
    for op in ("∨", "∧", "="):
        if op in splits:
            n = splits[op]
            return op, expr[:n].strip(), expr[n+1:].strip()
    return None


def _projections(name: str, prop: str, depth: int = 0):
    yield name, prop
    if depth >= 6:
        return
    split = _connective(prop)
    if split and split[0] == "∧":
        for side, arg in zip(("left", "right"), split[1:], strict=True):
            if arg.startswith("(") and arg.endswith(")"):
                arg = arg[1:-1].strip()
            yield from _projections(f"{name}.{side}", arg, depth + 1)


def tactic_options(goal: str) -> list[dict]:
    """Offer deterministic, local suggestions for the current actual goal."""
    parts = goal_parts(goal)
    target = parts["target"]
    if not target:
        return []
    facts = []
    for line in parts["context"].splitlines():
        names, sep, prop = line.partition(" : ")
        if not sep:
            continue
        for name in names.split():
            if re.fullmatch(r"[^\W\d]\w*'*", name):
                facts.extend(_projections(name, prop))
    options = []
    seen = set()

    def offer(code, why):
        if code not in seen:
            options.append({"code": code, "why": why})
            seen.add(code)

    shape = _connective(target)
    for term, ty in sorted(facts, key=lambda item: item[0].count(".")):
        if ty == target:
            if "." in term:
                parent, side = term.rsplit(".", 1)
                part = "first" if side == "left" else "second"
                offer(f"exact {term}", f"Use the {part} part of {parent}.")
            else:
                offer(f"exact {term}", f"{term} has the required type.")
    if target == "True":
        offer("trivial", "Use the constructor of True.")
    if shape:
        op, left, right = shape
        if op == "=" and left == right:
            offer("rfl", "Both sides have the same expression.")
        for term, ty in facts:
            if op == "=" and ty == f"{right} = {left}":
                offer(f"exact Eq.symm {term}", f"Reverse the equality in {term}.")
            if op == "∨" and ty in (left, right):
                side = "inl" if ty == left else "inr"
                offer(f"exact Or.{side} {term}", f"{term} proves one side of the disjunction.")
        if op == "∧":
            offer("constructor", "Prove the two parts separately.")
    for term, ty in facts:
        if ty == "False":
            offer(f"exact False.elim {term}", f"Eliminate the contradiction in {term}.")
    if " → " in target or target.startswith("∀ "):
        offer("intro", "Introduce the first bound variable or assumption.")
    return options


def tactic_edit(source: str, line: int, column: int, tactic: str) -> dict:
    """One edit for GTK and private checks. Offsets count Unicode characters."""
    lines = source.split("\n")
    if not 1 <= line <= len(lines) or not 1 <= column <= len(lines[line-1]) + 1:
        raise ValueError("The editing position changed.")
    old = lines[line-1]
    start = end = column - 1
    hole = re.fullmatch(r"[\t ]*(?:·[\t ]*)?(sorry|admit)[\t ]*(?:--.*)?\r?", old)
    if hole and start <= hole.end(1):
        start, end = hole.span(1)
    elif (inline := re.search(r"\b(sorry|admit)(?=\s*(?:--.*)?$)", old)):
        # Preserve unrelated identifiers and do not replace text in comments.
        first, last = inline.span(1)
        prefix = old[:first]
        if (first <= start <= last and re.search(r"(?:\bby|:=|·)\s+$", prefix)
                and not any(needle in prefix for needle in ('"', "--", "/-"))):
            start, end = first, last
    offset = sum(len(row) + 1 for row in lines[:line-1])
    if end > start and not any(
        m.offset + m.first == offset + start and m.group == "admissions"
        for m in markers(source[:offset + len(old)])
    ):
        # Never replace the text of a multiline string or block comment.
        start = end = column - 1
    if old[:start].endswith("·") or re.search(r":=\s*by$", old[:start]):
        tactic = " " + tactic
    return {"start": offset + start, "end": offset + end, "text": tactic}


def insert_tactic(source: str, line: int, column: int, tactic: str) -> tuple[str, int, int]:
    """One-based Unicode offsets consistent with the project's language clients."""
    edit = tactic_edit(source, line, column, tactic)
    prefix = source[:edit["start"]] + edit["text"]
    return (prefix + source[edit["end"]:], prefix.count("\n") + 1,
            len(prefix.rsplit("\n", 1)[-1]) + 1)
