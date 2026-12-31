"""``prover prove`` and ``prover ask`` commands.

The engine (``prove`` / ``prove_best_of``) is read through the ``agent.main``
facade at call time so tests that monkeypatch ``agent.main.prove`` /
``agent.main.prove_best_of`` keep working after the CLI split.
"""

from __future__ import annotations

import argparse
import json as _json
import sys

from ..events import counterexample
from ..llm import cost_text
from ..prover_loop import proof_outcome, run_metadata
from ..race import race
from .common import _lazy_main, _warn_model_mismatch, editor_link, user_notes

_m = _lazy_main()


def _run(args: argparse.Namespace, **extra):
    """Prove ``args.statement`` the way the flags ask for."""
    options = {"max_steps": args.max_steps, "goal_feedback": not args.no_goal_feedback,
               "record_session": not args.no_record, "full_file": args.full_file,
               "adaptive_steps": bool(getattr(args, "adaptive", False)), **extra}
    if notes := user_notes(args):
        options["notes"] = notes
    models = [m.strip() for m in (getattr(args, "models", None) or "").split(",") if m.strip()]
    if len(models) > 1:
        return race(_m.prove, args.statement, models, **options)
    if models:
        options["model_name"] = models[0]
    if getattr(args, "n_attempts", 1) > 1:
        return _m.prove_best_of(args.statement, n_attempts=args.n_attempts, **options)
    return _m.prove(args.statement, **options)


def _exit_code(r, statement: str) -> int:
    """0 proved, 1 not proved (or false), 2 the run could not do its work."""
    return 0 if proof_outcome(r, statement) == "verified" else 2 if r.error else 1


def cmd_prove(args: argparse.Namespace) -> int:
    from ..rendering import create_event_renderer

    if args.max_steps > 0:
        _warn_model_mismatch()
    mode = args.output
    if mode in ("json", "transcript"):
        # Stream output through a renderer instead of the default text summary.
        renderer = create_event_renderer(mode)
        r = _run(args, on_event=renderer.render, verbose=False)
        renderer.finish()       # what it returns is the last run's result, and there can be several
        return _exit_code(r, args.statement)

    print(f"Proving:\n{args.statement}\n")
    r = _run(args)
    outcome = proof_outcome(r, args.statement)
    verified = outcome == "verified"
    if r.attempts:
        print(f"best of {len(r.attempts)}" + (f": {r.model}" if r.model and getattr(args, "models", None) else ""))
    print(f"\nproved={verified} steps={r.steps} time={r.seconds:.1f}s")
    info = run_metadata(r)
    if route := info["provider"]:
        print(f"provider: {route['name']} ({route['kind']}, {route['origin']}) model={info['model']}")
    print(f"tokens: {r.total_tokens} (prompt={r.total_prompt_tokens}, completion={r.total_completion_tokens}) "
          f"cost={cost_text(info['cost_usd'])} ({info['pricing_status']})")
    if r.session_path:
        print(f"session: {r.session_path}")
    if verified:
        print("\n" + r.proof)
        if getattr(args, "link", False):
            print(f"\nOpen in Lean: {editor_link(r.proof)}")
    elif outcome == "refuted":
        print(f"\nRefuted by kernel replay. {counterexample(r.refutation)}\n\n{r.refutation['lean']}")
    elif r.error:
        print(f"prover: {r.error}", file=sys.stderr)
    elif r.refutation or r.termination == "unconfirmed_counterexample":
        print("Unresolved. A possible counterexample did not pass the full theorem check.")
    elif r.best_attempt:
        print(f"\nBest attempt:\n{r.best_attempt}")
        if r.open_goals:
            print(f"\nStill open:\n{r.open_goals}")
    return _exit_code(r, args.statement)


def cmd_ask(args: argparse.Namespace) -> int:
    """Single theorem request, script-friendly.

    fx's ``fx ask`` contract: non-interactive by default, JSON output stays on
    stdout (parseable), any human prose goes to stderr so stdout stays clean.
    """
    if args.max_steps > 0:
        _warn_model_mismatch()
    r = _run(args, verbose=False)
    outcome = proof_outcome(r, args.statement)
    verified = outcome == "verified"
    payload = {
        "outcome": outcome,
        "statement": args.statement,
        **run_metadata(r),
        "proved": verified,
        "verified": verified,
        **({"check": r.check} if verified else {}),
        "steps": r.steps,
        "seconds": round(r.seconds, 1),
        "tokens": r.total_tokens,
        "prompt_tokens": r.total_prompt_tokens,
        "completion_tokens": r.total_completion_tokens,
        "session": r.session_path,
        "proof": r.proof if verified else None,
        # Only one of these is set, and only when there is no proof.
        **({"false": r.refutation} if outcome == "refuted" else {}),
        **({"error": r.error} if r.error else {}),
        **({"best_attempt": r.best_attempt, "open_goals": r.open_goals} if r.best_attempt else {}),
    }
    print(_json.dumps(payload, ensure_ascii=False))
    # Human prose never pollutes stdout when --json is being consumed.
    print(
        f"ask: proved={verified} steps={r.steps} time={r.seconds:.1f}s "
        f"tokens={r.total_tokens} cost={cost_text(payload['cost_usd'])} ({payload['pricing_status']})",
        file=sys.stderr,
    )
    return _exit_code(r, args.statement)
