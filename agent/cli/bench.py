"""``prover bench`` — run the benchmark suite (the scoring core).

``prove_best_of`` / ``_prove_one`` are read through the ``agent.main`` facade
at call time so tests that monkeypatch them keep working after the CLI split.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import tempfile
import time
from contextvars import copy_context
from datetime import UTC, datetime
from pathlib import Path

from .. import lean, llm
from ..events import counterexample, result_summary
from ..prover_loop import run_metadata
from .common import _lazy_main, _warn_model_mismatch
from .leaderboard import (
    LEADERBOARD_SOLVER,
    SCHEMA_VERSION,
    _check_frozen_set,
    _report_drift,
    _resolve_set_name,
    provenance,
)

_m = _lazy_main()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _prove_one(p: dict, max_steps: int, idx: int, total: int, goal_feedback: bool = True,
               record_session: bool = True, skip_hammers: bool = False,
               n_attempts: int = 1, full_file: bool = False,
               adaptive_steps: bool = False, quiet: bool = False) -> tuple[dict, int, float | None]:
    """Prove a single problem. Returns (result_dict, tokens, cost)."""
    if not quiet:
        print(f"[{idx}/{total}] {p['id']}: {p['statement'][:70]}...")
    r = _m.prove_best_of(p["statement"], n_attempts=n_attempts, max_steps=max_steps,
                         verbose=False, problem_id=p["id"],
                         goal_feedback=goal_feedback, record_session=record_session,
                         skip_hammers=skip_hammers, difficulty=p.get("difficulty"),
                         full_file=full_file, adaptive_steps=adaptive_steps)
    from ..problems import statement_hash

    result = {
        "id": p["id"],
        "difficulty": p.get("difficulty"),
        "statement": p["statement"],
        "statement_hash": statement_hash(p["statement"]),
        "proved": r.proved,
        "verification": "skipped" if os.getenv("PROVER_SKIP_AXIOM_AUDIT") == "1" else "lean",
        "steps": r.steps,
        "seconds": round(r.seconds, 1),
        "tokens": r.total_tokens,
        "prompt_tokens": r.total_prompt_tokens,
        "completion_tokens": r.total_completion_tokens,
        **run_metadata(r),
        "session": r.session_path,
        "lean_file": getattr(r, "lean_file", None),
        "trace": r.trace,
        "attempts": len(r.attempts),
        **({"proof": proof} if r.proved and (proof := getattr(r, "proof", "")) else {}),
        **({"false": counterexample(refutation)} if (refutation := getattr(r, "refutation", None)) else {}),
        **({"error": error} if (error := getattr(r, "error", "")) else {}),
    }
    cost_str = (f" cost={llm.cost_text(result['cost_usd'])} ({result['pricing_status']})"
                if result["model_calls"] else "")
    if not quiet:
        said = next((e for e in reversed(r.trace) if e.get("event") == "result"), {"proved": r.proved, "steps": r.steps})
        print(f"    -> {result_summary(said)} ({r.total_tokens} tokens{cost_str})")
    return result, r.total_tokens, r.estimated_cost_usd


def _print_breakdown(results: list[dict]) -> None:
    """What the score is made of."""
    alone = sum(1 for r in results if r["proved"] and not r.get("model_calls", r["tokens"]))
    print(f"Proved without a model: {alone}")
    for key, what in (("false", "Statements that are false"), ("error", "Problems that could not be tried")):
        some = [r for r in results if r.get(key)]
        if some:
            print(f"{what}: {len(some)}")
            for r in some[:10]:
                print(f"  {r['id']}: {str(r[key]).splitlines()[0][:160]}")


class RunInterrupted(KeyboardInterrupt):
    """Ctrl-C during a run; args = (results so far, tokens, cost)."""


def _error_result(p: dict, exc: Exception) -> dict:
    from ..problems import statement_hash

    print(f"    -> ERROR {p['id']}: {exc}", file=sys.stderr)
    return {"id": p["id"], "difficulty": p.get("difficulty"), "statement": p["statement"],
            "statement_hash": statement_hash(p["statement"]), "proved": False, "steps": 0, "seconds": 0.0,
            "tokens": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": None,
            "model_calls": 0, "provider": None, "model": None, "pricing_status": "unknown_usage",
            "session": None, "trace": [], "attempts": 0, "error": str(exc)}


@lean.patient()
def _run_problems(
    problems: list[dict],
    max_steps: int,
    *,
    start: int = 1,
    goal_feedback: bool = True,
    record: bool = True,
    no_hammers: bool = False,
    n_attempts: int = 1,
    full_file: bool = False,
    adaptive: bool = False,
    quiet: bool = False,
    parallel: int = 1,
) -> tuple[list[dict], int, float | None]:
    """Prove a list of problems (parallel or serial), returning
    (results_sorted, total_tokens, total_cost). Shared by ``cmd_bench`` and
    ``_leaderboard_run`` so the two pipelines cannot drift."""
    results: list[dict] = []
    total_tokens = 0

    total_display = start - 1 + len(problems)

    def _run(i: int, p: dict) -> tuple[dict, int, float | None]:
        return _m._prove_one(p, max_steps, i, total_display, goal_feedback, record,
                             no_hammers, n_attempts, full_file, adaptive, quiet)

    interrupted = False
    if parallel and parallel > 1:
        print(f"Running {len(problems)} problems in parallel (workers={parallel})...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as executor:
            futures = {executor.submit(copy_context().run, _run, i, p): p for i, p in enumerate(problems, start)}
            pending = iter(concurrent.futures.as_completed(futures))
            while True:
                try:
                    fut = next(pending, None)
                    if fut is None:
                        break
                    result, tokens, _ = fut.result()
                except KeyboardInterrupt:
                    interrupted = True
                    executor.shutdown(wait=False, cancel_futures=True)
                    break
                except Exception as exc:  # noqa: BLE001 — isolate worker crash
                    result, tokens, _ = _error_result(futures[fut], exc), 0, 0.0
                results.append(result)
                total_tokens += tokens
    else:
        for i, p in enumerate(problems, start):
            try:
                result, tokens, _ = _run(i, p)
            except KeyboardInterrupt:
                interrupted = True
                break
            except Exception as exc:  # noqa: BLE001 — same isolation as the parallel path
                result, tokens, _ = _error_result(p, exc), 0, 0.0
            results.append(result)
            total_tokens += tokens

    # Sort results by original problem order.
    id_order = {p["id"]: i for i, p in enumerate(problems)}
    results.sort(key=lambda r: id_order.get(r["id"], 0))
    total_cost = llm.cost_summary(results)["total_cost_usd"]
    if interrupted:
        raise RunInterrupted(results, total_tokens, total_cost)
    return results, total_tokens, total_cost


def cmd_bench(args: argparse.Namespace) -> int:
    _warn_model_mismatch()
    from ..problems import active_problems, load_problems

    problems_all = load_problems(args.problems)
    set_name = _resolve_set_name(args.problems, getattr(args, "set", None))
    if set_name is not None:
        drifted = _check_frozen_set(args.problems, set_name, problems_all)
        if drifted:
            _report_drift(drifted, set_name)
            return 1
    if args.start < 1:
        print(f"--start must be >= 1 (got {args.start})", file=sys.stderr)
        return 2
    start = args.start - 1  # 1-indexed for humans
    problems = [p.as_dict() for p in active_problems(problems_all)[start:]]

    goal_feedback = not args.no_goal_feedback

    from .. import settings

    quiet = bool(settings.get("quiet"))

    if not problems:
        print(f"--start {args.start}: past the last problem", file=sys.stderr)
        return 2
    prov = provenance(args.problems)
    earlier: list[dict] = []
    if start and args.report and Path(args.report).exists():
        prior = json.loads(Path(args.report).read_text(encoding="utf-8"))
        if (prior.get("problems_sha256"), prior.get("max_steps")) != (prov["problems_sha256"], args.max_steps):
            print(f"{args.report} is from a different problem set or step budget; pass another --report",
                  file=sys.stderr)
            return 2
        todo = {p["id"] for p in problems}
        earlier = [r for r in prior["results"] if r["id"] not in todo]
    started = time.monotonic()
    interrupted = False
    try:
        results, total_tokens, _ = _run_problems(
            problems, args.max_steps,
            start=start + 1, goal_feedback=goal_feedback, record=not args.no_record,
            no_hammers=args.no_hammers, n_attempts=args.n_attempts,
            full_file=args.full_file, adaptive=args.adaptive, quiet=quiet,
            parallel=args.parallel,
        )
    except RunInterrupted as stop:
        results, total_tokens, _ = stop.args
        interrupted = True
        print(f"\ninterrupted: {len(results)}/{len(problems)} problems finished", file=sys.stderr)
    if earlier:
        results = earlier + results
        total_tokens = sum(r["tokens"] for r in results)
    metadata = _bench_metadata(results)

    solved = sum(1 for r in results if r["proved"])
    print(f"\nScore: {solved}/{len(results)}")
    print(f"Total tokens: {total_tokens}, estimated cost: {llm.cost_text(metadata['total_cost_usd'])} "
          f"({metadata['pricing_status']})")
    _print_breakdown(results)
    if getattr(args, "validate", False):
        from ..prover_loop import _get_lean_file, _resolve_lean_dir
        from ..validate import validate_file

        lean_dir = _resolve_lean_dir()
        validated = 0
        for r in results:
            if r["proved"]:
                lf = Path(r.get("lean_file") or _get_lean_file(r["id"], lean_dir))
                if not lf.exists():
                    print(f"  validate fail {r['id']}: proof file missing ({lf})", file=sys.stderr)
                    r["proved"] = False
                    continue
                vr = validate_file(lf, lean_dir, expected_signature=r.get("statement", ""))
                if vr.ok:
                    validated += 1
                else:
                    print(f"  validate fail {r['id']}: {vr.reason}")
                    r["proved"] = False
        print(f"Validated: {validated}/{solved} (comparator)")
        solved = sum(1 for r in results if r["proved"])
        print(f"Validated score: {solved}/{len(results)}")
    report = Path(args.report) if args.report else None
    if report and interrupted:
        report = report.with_name(f"{report.stem}.partial{report.suffix}")
    if report:
        _atomic_write_text(
            report,
            json.dumps({
                "score": solved, "total": len(results),
                "total_tokens": total_tokens, **metadata,
                "max_steps": args.max_steps, "solver": LEADERBOARD_SOLVER,
                "schema_version": SCHEMA_VERSION, "complete": not interrupted,
                "results": results, **prov,
            }, indent=2),
        )
        print(f"Report written to {report}")
    results_path = getattr(args, "results", None)
    if results_path and not interrupted:
        write_results(results_path, results, args, prov, wall_seconds=time.monotonic() - started if not start else None)
    if interrupted:
        return 130
    # Nothing could be tried: that is a broken setup, not a score.
    return 2 if all(r.get("error") for r in results) else 0


def _bench_metadata(results: list[dict]) -> dict:
    """Keep routed models distinct and avoid attributing a mixed run to today's defaults."""
    names = sorted({r["model"] for r in results if r.get("model")})
    routes = []
    for row in results:
        if row.get("provider") and row["provider"] not in routes:
            routes.append(row["provider"])
    return {**llm.cost_summary(results),
            "model": "mixed" if len(names) > 1 else names[0] if names else None,
            "provider": routes[0] if len(routes) == 1 else None,
            "models": names, "providers": routes}


def write_results(path: str, results: list[dict], args: argparse.Namespace,
                  prov: dict | None = None, solver: str = LEADERBOARD_SOLVER,
                  *, wall_seconds: float | None = None) -> None:
    """Write a compact, web-friendly per-problem results document.

    Leaner than ``--report``: per-problem entries carry only the fields the
    site's benchmark page renders (the proof and counts, omitting traces and private paths),
    wrapped with run provenance so the page can attribute scores to a model +
    commit.
    """
    metadata = _bench_metadata(results)
    model = getattr(args, "name", None) or metadata["model"] or llm.model()
    compact = [
        {
            "id": r["id"],
            "difficulty": r.get("difficulty"),
            "statement": r["statement"],
            "proved": r["proved"],
            "steps": r["steps"],
            "seconds": r["seconds"],
            "tokens": r["tokens"],
            "outcome": ("unaudited" if r["proved"] and r.get("verification") == "skipped" else
                        "verified" if r["proved"] else "refuted" if r.get("false") else
                        "error" if r.get("error") else "unresolved"),
            "verification": ("skipped" if r.get("verification") == "skipped" else "validated"
                             if getattr(args, "validate", False) else "lean") if r["proved"] else None,
            **{k: r[k] for k in ("cost_usd", "statement_hash", "model", "provider",
                                   "model_calls", "pricing_status", "attempt_usage") if k in r},
            **({"attempts": r["attempts"]} if type(r.get("attempts")) is int else {}),
            **({"proof": r["proof"]} if r["proved"] and r.get("proof") else {}),
        }
        for r in results
    ]
    _atomic_write_text(
        Path(path),
        json.dumps({
            "schema_version": SCHEMA_VERSION,
            **metadata,
            "model": model,
            "solver": solver,
            "max_steps": args.max_steps,
            "date": datetime.now(UTC).date().isoformat(),
            "provenance": prov or {},
            "complete": True,
            "n_attempts": getattr(args, "n_attempts", 1),
            **({"wall_seconds": round(wall_seconds, 2)} if wall_seconds is not None else {}),
            "results": compact,
        }, indent=2),
    )
    print(f"Results written to {path}")
