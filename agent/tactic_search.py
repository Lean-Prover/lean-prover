"""Bounded, model-free completion of agent-supplied tactics in the original goal."""
from __future__ import annotations

import re
import time
from itertools import zip_longest

from . import fill, leantool, strategies
from .validate import runs_code

MODES = ("best_of_n", "beam", "sketch")
_COMPLETE = ("assumption", "rfl", "simp", "omega", "decide", "grind", "simp_all", "constructor <;> assumption")


def _safe(script: str) -> bool:
    return (0 < len(script) <= 2500 and not script.endswith("?")
            and not re.search(r"\b(sorry|admit|sorryAx|native_decide)\b", script)
            and not runs_code(script))


def proposals(proofs):
    """Validate the entire submission, even the part after a possible early success."""
    if not isinstance(proofs, list) or not 1 <= len(proofs) <= 24 or not all(isinstance(p, str) for p in proofs):
        raise ValueError("expected 1–24 tactic strings")
    scripts = [p.strip() for p in proofs]
    if not all(map(_safe, scripts)):
        raise ValueError("expected tactics up to 2500 characters without gaps, executable commands or a trailing ?")
    return list(dict.fromkeys(scripts))


def _steps(text):
    """Order inexpensive moves using only the visible proof state."""
    goal = strategies.Goal(text)
    target = goal.target
    facts = [(name, ty) for name, ty in goal.facts.items() if name.isidentifier()]
    if any(ty == target for _, ty in facts):
        yield "assumption"
    for name, ty in facts:
        if " → " in ty and ty.rsplit(" → ", 1)[1] == target:
            yield "apply " + name
        if " ∧ " in ty and target in ty.split(" ∧ "):
            yield "exact " + name + (".1" if ty.startswith(target + " ∧ ") else ".2")
    if " → " in target or target.startswith("∀"):
        yield "intro h" if "h" not in goal.facts else "intro"
    if " ∧ " in target or " ↔ " in target:
        yield "constructor"
    if " ∨ " in target:
        yield "left"
        yield "right"
    if " = " in target:
        yield "rfl"
        yield "simp"
    yield from _COMPLETE


def initial(goal: str, mode: str, limit: int) -> list[str]:
    """Local controls for compare-search, independent of other strategies' results."""
    if mode == "best_of_n":
        return list(_COMPLETE[:limit])
    tactics = list(dict.fromkeys(_steps(goal)))
    if mode == "sketch":
        # An explicit outline gives Lean the proof obligations to complete.
        if tactics[0] == "constructor" and " ∧ " in strategies.Goal(goal).target:
            return ["refine ⟨?_, ?_⟩"]
        return [tactics[0]]
    return tactics[:min(limit, 2)]


def _extend(parent, mode, width):
    prefix = parent["proof"]
    moves = list(dict.fromkeys(_steps(parent["goals"][0])))
    if moves[0] == "assumption" or moves[0].startswith("exact "):
        # A direct local witness leaves at most the remaining sibling goals.
        moves = moves[:1]
    if mode == "sketch":
        # A sketch keeps its structure. Try discharging all holes together
        # before attempting the first one individually.
        if len(parent["goals"]) > 1:
            yield prefix + "\nall_goals assumption"
        yield from (prefix + "\n" + move for move in moves[:3])
    else:
        yield from (prefix + "\n" + move for move in moves[:max(2, width)])


def _children(frontier, mode, width):
    # Give every retained branch its first choice before taking second choices.
    for choices in zip_longest(*(_extend(row, mode, width) for row in frontier)):
        for parent, proof in zip(frontier, choices, strict=True):
            if proof is not None:
                yield parent["attempt"], proof


def explore(session, text, gap, proofs, mode, limit, seconds, *, width=2, stop=lambda: False, progress=lambda _: None):
    """One Lean attempt per edge. Every edge replays the prefix from a fresh goal."""
    if mode not in MODES or not 1 <= limit <= 24 or not 1 <= width <= 8:
        raise ValueError("invalid search mode, attempt limit or beam width")
    if len(gap.goals) != 1 or not gap.provable:
        raise ValueError("search requires a single proposition at the selected gap")
    pending = [(None, proof) for proof in proposals(proofs)]
    tried, states = set(), {tuple(gap.goals)}
    rows = []

    def finish(why, solution=None):
        return {"search": mode, "attempt_limit": limit, "attempts_used": len(rows),
                "effective_seconds": seconds, "termination": why, "solution": solution, "results": rows}

    while pending:
        frontier = []
        for parent, proof in pending:
            if stop():
                return finish("cancelled")
            if proof in tried or not _safe(proof):
                continue
            tried.add(proof)
            progress(f"line {gap.line} · {mode} · attempt {len(rows) + 1}/{limit}")
            start = time.monotonic()
            answer = session.scan(text, tries=[[gap.index, [proof]]], seconds=seconds)
            if stop():
                return finish("cancelled")
            sites = answer["sorries"]
            if gap.index >= len(sites) or (sites[gap.index]["start"], sites[gap.index]["goals"]) != (gap.start, gap.goals):
                raise ValueError("goal changed during search")
            attempts = sites[gap.index]["attempts"]
            if len(attempts) != 1 or attempts[0]["tactic"] != proof:
                raise ValueError("Lean did not return the requested tactic")
            attempt = attempts[0]
            goals = attempt["goals"]
            closed = attempt["ok"] and not (goals or attempt["error"] or attempt["sketch"])
            row = {"attempt": len(rows) + 1, "parent": parent, "proof": proof, "works": closed,
                   "goals": goals, "error": attempt["error"], "seconds": round(time.monotonic() - start, 4)}
            rows.append(row)
            if closed:
                return finish("closed", proof)
            if len(rows) >= limit:
                return finish("attempt_limit")
            if (mode != "best_of_n" and goals and not attempt["error"] and not attempt["sketch"]
                    and tuple(goals) not in states):
                states.add(tuple(goals))
                frontier.append(row)
        frontier.sort(key=lambda r: (len(r["goals"]), sum(map(len, r["goals"])), r["attempt"]))
        pending = list(_children(frontier[:width], mode, width)) if frontier else []
    return finish("exhausted")


def preview(session, path, text, gap, args, progress, stop):
    from .operations import digest

    mode = args["search"]
    seconds = args.get("seconds", 10)
    if not gap.goals:
        raise ValueError("no open goal to search")
    limit = args.get("attempts", 8)
    seeds = args.get("proofs") or initial(gap.goals[0], mode, limit)
    result = explore(session, text, gap, seeds, mode, limit,
                     max(1, round(seconds * leantool.busy())), width=args.get("beam_width", 2),
                     progress=progress, stop=stop)
    if mode == "beam":
        result["beam_width"] = args.get("beam_width", 2)
    result.update(path=str(path), base_sha256=digest(text), goals=gap.goals, seconds_per_attempt=seconds,
                  written=False, verified=False, model_calls=0)
    if proof := result["solution"]:
        edit = fill.replacement(text, gap, proof)
        result["results"][-1]["replacement"] = dict(zip(("start", "stop", "text"), edit, strict=True))
        result["source"] = fill.splice(text, [edit])
        result["diff"] = fill.diff(path.name, text, result["source"])
    return result
