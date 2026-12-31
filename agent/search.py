"""Beam search over proof attempts (``prover search --beam N``).

Each round asks the model for N replies. They start from the N best attempts so
far, at different temperatures, and Lean checks all of them at once. The best N
of old and new attempts go on, so one bad reply never loses a good attempt and
the budget goes to promising paths instead of N independent runs.

``beam_search`` knows nothing about models or Lean and is tested with a stub
``step``; ``_lean_step`` is what the CLI uses.
"""

from __future__ import annotations

import os
import secrets
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import lean, llm
from .automation import Automation
from .prover_loop import (
    HEADER,
    SYSTEM,
    _extract_body,
    _resolve_lean_dir,
    _setup_problem,
    _split_signature,
    strict,
)
from .validate import audit_file, runs_code

DEFAULT_BEAM = 3
USELESS = 10**6              # diagnostics of an attempt that shows no progress at all
TEMPERATURE_STEP = 0.3       # added for every further reply to the same attempt
MAX_SILENT_ROUNDS = 3        # rounds without a single usable reply before giving up
_lock = threading.Lock()


@dataclass
class State:
    """One proof attempt."""

    statement: str = ""
    body: str = ""
    history: list = field(default_factory=list)
    diag_count: int = 0
    goal_count: int = 0
    proved: bool = False
    proof: str = ""
    last_output: str = ""        # compiler diagnostics from the most recent build
    replies: int = 0             # replies asked for from this attempt
    refutation: dict | None = None
    error: str = ""              # why the statement cannot be tried at all


def _score(s: State) -> tuple[int, int]:
    """Progress heuristic: fewer diagnostics, then fewer open goals, wins."""
    return (s.diag_count, s.goal_count)


def beam_search(
    initial: State,
    step,
    is_goal,
    beam_width: int = DEFAULT_BEAM,
    max_iters: int = 20,
) -> State:
    """Best-first beam search.

    ``step(state) -> list[State]`` makes new attempts from one; ``is_goal(state)
    -> bool`` recognizes a finished one. Every round calls ``step`` ``beam_width``
    times. Returns the first goal, else the best attempt after ``max_iters`` rounds.
    """
    width = max(1, beam_width)
    frontier = [initial]
    silent = 0
    with ThreadPoolExecutor(width) as pool:
        for _ in range(max_iters):
            parents = [frontier[i % len(frontier)] for i in range(width)]
            children = [c for made in pool.map(step, parents) for c in made]
            for child in children:
                if is_goal(child):
                    return child
            silent = 0 if children else silent + 1
            if silent >= MAX_SILENT_ROUNDS:
                break
            # Between equals the newer attempt wins: the older one had its chance.
            frontier = sorted([*children, *frontier], key=_score)[:width]
    return frontier[0]


def _new_state_from_build(state: State, body: str, lean_file: Path, lean_dir: Path,
                          timeout: int) -> State:
    """Write ``body``, compile it, and score the resulting state."""
    new = State(statement=state.statement, body=body, history=state.history, diag_count=USELESS)
    signature = _split_signature(state.statement)
    if program := runs_code(body, signature):
        new.last_output = f"This was not given to Lean: `{program}` runs a program. Use ordinary tactics."
        return new
    lean_file.parent.mkdir(parents=True, exist_ok=True)
    lean_file.write_text(f"{HEADER}{signature}\n{body}\n", encoding="utf-8")
    rc, out = lean.compile_only(lean_file, lean_dir, timeout=timeout)
    errors = [d for d in lean.parse_diagnostics(out) if d.severity == "error"]
    new.last_output = lean.error_report(lean_dir, out)[-3000:]
    if errors:
        new.diag_count = len(errors)
        new.goal_count = sum("unsolved goals" in d.message.lower() for d in errors)
    elif rc == 0 and not lean.has_sorry_warning(out):
        audit = audit_file(lean_file, lean_dir, expected_signature=state.statement, timeout=timeout)
        new.proved, new.proof = audit.ok, body if audit.ok else ""
        new.diag_count = 0 if audit.ok else USELESS
        new.last_output = "" if audit.ok else audit.reason
    # What is left (a timeout, or `sorry`) says nothing about progress.
    return new


def _lean_step(
    state: State,
    *,
    signature: str,
    lean_dir: Path,
    system_prompt: str,
    temperature: float,
    model_name: str,
    timeout: int,
) -> list[State]:
    """One reply of the model to `state`, checked by Lean."""
    with _lock:
        nth, state.replies = state.replies, state.replies + 1
    user_msg = (f"Theorem signature:\n{signature}\n\n"
                f"Compiler diagnostics:\n{_build_diagnostics_text(state)}\n\n"
                "Write ONLY the tactic proof body.")
    history = [*state.history, {"role": "user", "content": user_msg}]
    resp = llm.chat(system_prompt, history, model_name=model_name,
                    temperature=min(1.0, temperature + TEMPERATURE_STEP * nth))
    body = "" if resp.content.startswith("[LLM error") else _extract_body(resp.content)
    if not body:
        return []
    history.append({"role": "assistant", "content": resp.content})
    lean_file = lean_dir / "tmp" / f"beam_{os.getpid()}_{secrets.token_hex(4)}.lean"
    try:
        return [_new_state_from_build(State(statement=state.statement, history=history),
                                      body, lean_file, lean_dir, timeout)]
    finally:
        lean_file.unlink(missing_ok=True)


def search_problem(
    statement: str,
    *,
    beam_width: int = DEFAULT_BEAM,
    max_steps: int = 20,
    temperature: float = 0.2,
    model_name: str | None = None,
    lean_dir: Path | None = None,
    timeout: int = 60,
) -> State:
    """Beam-search a single theorem statement: up to ``max_steps`` rounds of
    ``beam_width`` replies."""
    from .llm import model as active_model

    lean_dir = lean_dir or _resolve_lean_dir()
    signature = _split_signature(statement)
    start = State(statement=statement, diag_count=USELESS)
    first = Automation(lean_dir).look(strict(f"{signature}\n  sorry"))
    if first is not None and first.errors and not first.stopped:
        report = first.report("statement")
        start.error = _setup_problem(report, lean_dir) or f"the statement does not compile:\n{report}"
        return start
    if first is not None and not first.errors:
        start.last_output = f"Automation alone does not close it. The goal:\n{first.goals}"
        if gap := first.refuted:
            from . import disprove, leantool

            try:
                start.refutation = disprove.replay(lean_dir, statement, gap.refutation, HEADER, timeout=timeout)
            except (OSError, leantool.LeanToolError) as exc:
                start.error = f"refutation check unavailable: {exc}"
            return start
        if first.done:
            body = first.text.removeprefix(strict(signature).rstrip("\n")).strip("\n")
            lean_file = lean_dir / "tmp" / f"beam_{os.getpid()}_{secrets.token_hex(4)}.lean"
            try:
                found = _new_state_from_build(start, body, lean_file, lean_dir, timeout)
            finally:
                lean_file.unlink(missing_ok=True)
            if found.proved:
                return found
    return beam_search(
        start,
        lambda s: _lean_step(
            s, signature=signature, lean_dir=lean_dir, system_prompt=SYSTEM,
            temperature=temperature, model_name=model_name or active_model(), timeout=timeout),
        lambda s: s.proved,
        beam_width=beam_width,
        max_iters=max_steps,
    )


def _build_diagnostics_text(state: State) -> str:
    return state.last_output or "(no diagnostics yet: first attempt)"


def enabled() -> bool:
    return os.getenv("PROVER_BEAM") == "1"


def main(argv: list[str] | None = None) -> int:
    import argparse

    from .disprove import is_refuted
    from .problems import load_problems

    ap = argparse.ArgumentParser(prog="prover search", description=__doc__)
    ap.add_argument("--problems", default="benchmark/problems.json")
    ap.add_argument("--beam", type=int, default=DEFAULT_BEAM, help="attempts kept, and model replies per round")
    ap.add_argument("--max-steps", type=int, default=20, help="rounds")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--out", default="benchmark/search_report.json")
    args = ap.parse_args(argv)

    problems = load_problems(args.problems)
    if args.limit is not None:
        problems = problems[: args.limit]
    import json

    results = []
    for p in problems:
        st = search_problem(p.statement, beam_width=args.beam, max_steps=args.max_steps)
        refuted = is_refuted(p.statement, st.refutation)
        results.append({"id": p.id, "proved": st.proved, "proof": st.proof,
                        "false": refuted, "error": st.error,
                        **({"refutation_check": st.refutation} if refuted else {}),
                        "diag_count": st.diag_count, "goal_count": st.goal_count})
        if st.error:
            print(f"{p.id}: {st.error}", file=sys.stderr)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(results, indent=2), encoding="utf-8")
    solved = sum(1 for r in results if r["proved"])
    print(f"beam search: {solved}/{len(results)} proved (beam={args.beam})")
    print(f"report: {args.out}")
    return 2 if results and all(r["error"] for r in results) else 0        # a broken setup, not a score


if __name__ == "__main__":
    sys.exit(main())
