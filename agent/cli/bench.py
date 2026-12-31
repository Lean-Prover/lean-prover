"""``prover bench`` — run the benchmark suite (the scoring core).

``prove_best_of`` / ``_prove_one`` are read through the ``agent.main`` facade
at call time so tests that monkeypatch them keep working after the CLI split.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import sys
import tempfile
import time
from contextvars import copy_context
from datetime import UTC, datetime
from pathlib import Path

from .. import check, disprove, lean, leantool, llm, validate
from ..events import counterexample, result_summary
from ..problems import outcome_counts, statement_hash
from ..proofkit import digest
from ..proofkit.engine import strict_json
from ..proofkit.toolchain import read_pin
from ..prover_loop import (
    HEADER,
    _resolve_lean_dir,
    hammer_settings,
    proof_outcome,
    run_metadata,
)
from ..provider_config import models_disabled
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
_FAILED = frozenset({"error", "unavailable", "timed_out"})
_JUDGED = frozenset({"verified", "refuted", "unresolved"})


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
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
    outcome = proof_outcome(r, p["statement"])
    verified = outcome == "verified"
    refutation = getattr(r, "refutation", None)
    result = {
        "id": p["id"],
        "difficulty": p.get("difficulty"),
        "statement": p["statement"],
        "statement_hash": statement_hash(p["statement"]),
        "proved": verified,
        "verified": verified,
        "outcome": outcome,
        "verification": "lean" if verified or outcome == "refuted" else None,
        "statement_sha256": digest(p["statement"].strip()),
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
        **({"proof": r.proof, "check": r.check} if verified else {}),
        **({"false": counterexample(refutation), "refutation_check": refutation}
           if outcome == "refuted" else {}),
        **({"error": error} if (error := getattr(r, "error", "")) else {}),
    }
    cost_str = (f" cost={llm.cost_text(result['cost_usd'])} ({result['pricing_status']})"
                if result["model_calls"] else "")
    if not quiet:
        said = {"proved": verified, "steps": r.steps, "seconds": r.seconds, "error": result.get("error"),
                "refutation": result.get("refutation_check"), "stopped": outcome == "cancelled"}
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
    print(f"    -> ERROR {p['id']}: {exc}", file=sys.stderr)
    return {"id": p["id"], "difficulty": p.get("difficulty"), "statement": p["statement"],
            "statement_hash": statement_hash(p["statement"]), "proved": False, "steps": 0, "seconds": 0.0,
            "verified": False, "outcome": "error", "statement_sha256": digest(p["statement"].strip()),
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


def _engine_sources() -> str:
    """Fingerprint installed solver sources even in a locally modified checkout."""
    root = Path(__file__).resolve().parents[1]
    total = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.suffix in {".py", ".lean"} and path.is_file():
            total.update(path.relative_to(root).as_posix().encode() + b"\0")
            total.update(hashlib.sha256(path.read_bytes()).digest())
    return total.hexdigest()


def _bench_settings(args, tasks: list[dict]) -> dict:
    """Record the approved mode and effective per-tier budgets without credentials."""
    from .. import router
    from ..provider_config import offline

    root = _resolve_lean_dir()
    routes = {}
    for tier in sorted({p.get("difficulty") or "" for p in tasks}):
        if models_disabled() or args.max_steps <= 0:
            routes[tier] = {"max_steps": 0, "model": "", "provider": None}
        else:
            cfg = router.select(tier, max_steps=args.max_steps)
            routes[tier] = {"max_steps": args.max_steps, **cfg, "provider": llm.provider_for_run(cfg["model"]).public_info()}
    return {
        "profile": "kernel", "engine_source_sha256": _engine_sources(),
        "lean": read_pin(root), "project_sha256": check.project_digest(root),
        "allowed_axioms": sorted(check.STANDARD_AXIOMS), "routes": routes, "offline": offline(),
        "parallel": args.parallel, "max_steps": args.max_steps, "attempts": args.n_attempts,
        "adaptive": args.adaptive, "hammers": not args.no_hammers, "goal_feedback": not args.no_goal_feedback,
        "full_file": args.full_file, "search": None if args.no_hammers else hammer_settings(),
    }


def _same_audit(old: dict, fresh: dict) -> bool:
    return all(old.get(k) == fresh.get(k) for k in (
        "toolchain", "source_sha256", "spec_sha256", "targets", "theorems", "allowed_axioms", "axioms"
    )) and old.get("receipt", {}).get("project_sha256") == fresh.get("receipt", {}).get("project_sha256")


def _replay_negative(row: dict, root: Path) -> dict:
    statement, saved = row["statement"], row.get("refutation_check")
    if not disprove.is_refuted(statement, saved) or not saved.get("proposition"):
        raise ValueError("the original negation receipt is missing")
    proposal = {"statement": saved["proposition"]}
    fresh = disprove.replay(root, statement, proposal, HEADER, candidate=saved["lean"])
    if (not disprove.is_refuted(statement, fresh)
            or fresh["original"] != saved["original"]
            or fresh["negation_spec"] != saved["negation_spec"]
            or not _same_audit(saved["check"], fresh["check"])):
        raise ValueError("the original negation did not replay in this environment")
    # A fresh proof of the negation does not authenticate saved witness text.
    return {**row, "false": "verified negation", "refutation_check": fresh, "verification": "validated"}


def _check_task_result(row: dict, task: dict) -> None:
    """Check task and verdict consistency. This does not replay any proof."""
    statement = task["statement"]
    if (not isinstance(row, dict) or row.get("id") != task["id"] or row.get("statement") != statement
            or row.get("difficulty") != task.get("difficulty")
            or row.get("statement_hash") != statement_hash(statement)
            or row.get("statement_sha256") != digest(statement.strip())
            or type(row.get("tokens")) is not int or row["tokens"] < 0):
        raise ValueError("the saved task order, statement or usage changed")
    positive = row.get("proved") is True
    negative = row.get("outcome") == "refuted"
    if (row.get("proved") is not positive or row.get("verified") is not positive
            or (row.get("outcome") == "verified") != positive
            or bool(row.get("proof")) != positive or bool(row.get("check")) != positive
            or bool(row.get("false")) != negative or bool(row.get("refutation_check")) != negative
            or row.get("outcome") not in _JUDGED | _FAILED | {"cancelled"}
            or bool(row.get("error")) != (row.get("outcome") in _FAILED)):
        raise ValueError("inconsistent saved verdict")


def _resume_row(row: dict, task: dict, root: Path) -> dict:
    """Treat saved rows as proposals. Never open a path supplied by a report."""
    _check_task_result(row, task)
    statement = task["statement"]
    positive = row["proved"]
    negative = row["outcome"] == "refuted"
    row = {**row, "lean_file": None, "session": None}
    if negative:
        return _replay_negative(row, root)
    if not positive:
        return row
    source = row["proof"]
    if not validate.matches_proof(statement, source, row["check"]):
        raise ValueError("the saved proof does not match its statement and receipt")
    result = validate.validate_text(source, root, expected_signature=statement)
    if (not result.ok or not validate.matches_proof(statement, source, result.evidence)
            or not _same_audit(row["check"], result.evidence)):
        raise ValueError("the previous proof did not replay in this environment")
    return {**row, "check": result.evidence, "verification": "validated"}


def _check_usage(row: dict, *, model_allowed: bool) -> None:
    """Check saved usage for contradictions. Saved estimates remain self-reported."""
    if not isinstance(row, dict) or any(type(row.get(k)) is not int or row[k] < 0 for k in
                                        ("steps", "tokens", "prompt_tokens", "completion_tokens", "model_calls")):
        raise ValueError("missing or negative saved usage")
    calls = row["model_calls"]
    if "attempt_usage" in row:
        attempts = row["attempt_usage"]
        if (not isinstance(attempts, list) or len(attempts) < 2 or len(attempts) != row.get("attempts")
                or any(not isinstance(item, dict) or type(item.get("model_calls")) is not int
                       or item["model_calls"] < 0 or "attempt_usage" in item
                       or not model_allowed and (item.get("model") or item.get("provider") or item.get("cost_usd"))
                       for item in attempts)
                or sum(item["model_calls"] for item in attempts) != calls):
            raise ValueError("inconsistent per-attempt usage")
    amount, pricing = row.get("cost_usd"), row.get("pricing_status")
    if ((amount is not None and (type(amount) not in (float, int) or amount < 0
                                or isinstance(amount, float) and not math.isfinite(amount)))
            or pricing not in {"estimated", "not_used", "unknown_usage", "unknown_price", "partial"}
            or pricing == "estimated" and amount is None
            or pricing not in {"estimated", "not_used"} and amount is not None
            or calls and (not model_allowed or pricing == "not_used")
            or not calls and (row["tokens"] or row["prompt_tokens"] or row["completion_tokens"] or amount)
            # A successful hammer records the tactic number in steps, even
            # with no inference budget. Model calls and tokens are separate.
            or not model_allowed and (row.get("model") or row.get("provider")
                                      or row["steps"] and row.get("outcome") != "verified")):
        raise ValueError("inconsistent saved usage or model route")


def checked_rows(tasks: list[dict], rows: list[dict], settings: dict, *, interrupted: bool = False) -> list[dict]:
    """Use one task, usage and receipt check before printing, recording or exporting a score."""
    if interrupted:
        # Parallel work can finish out of order. The collector sorts the
        # surviving rows into task order, but the subset may have gaps.
        finished = {row["id"] for row in rows}
        tasks = [task for task in tasks if task["id"] in finished]
    if len(tasks) != len(rows):
        raise ValueError("incomplete problem set")
    summaries = []
    for task, row in zip(tasks, rows, strict=True):
        _check_task_result(row, task)
        route = settings["routes"][task.get("difficulty") or ""]
        _check_usage(row, model_allowed=route["max_steps"] > 0)
        summary = _public_row(row)
        evidence = summary["outcome"] in {"verified", "refuted"}
        if (summary["outcome"] != row["outcome"]
                or row.get("verification") not in (("validated", "lean") if evidence else (None,))):
            raise ValueError(f"missing or inconsistent verdict on {task['id']}")
        summaries.append(summary)
    return summaries


def _resume(raw: bytes, tasks: list[dict], settings: dict, prov: dict) -> list[dict]:
    prior = strict_json(raw.decode())
    if (not isinstance(prior, dict) or not prov["problems_sha256"]
            or any(prior.get(k) != v for k, v in prov.items())
            or prior.get("max_steps") != settings["max_steps"] or prior.get("settings") != settings
            or prior.get("solver") != LEADERBOARD_SOLVER or prior.get("schema_version") != SCHEMA_VERSION):
        raise ValueError("different problem set, environment or solver settings")
    rows = prior.get("results")
    if not isinstance(rows, list) or len(rows) < len(tasks):
        raise ValueError("the report lacks a consecutive prefix")
    root = _resolve_lean_dir()
    saved = []
    for row, task in zip(rows[:len(tasks)], tasks, strict=True):
        route = settings["routes"][task.get("difficulty") or ""]
        _check_usage(row, model_allowed=route["max_steps"] > 0)
        saved.append(_resume_row(row, task, root))
    return saved


def cmd_bench(args: argparse.Namespace) -> int:
    if args.max_steps < 0:
        print("Expected a nonnegative model step budget.", file=sys.stderr)
        return 2
    if models_disabled():
        args = argparse.Namespace(**(vars(args) | {"max_steps": 0}))
    if args.max_steps == 0 and args.no_hammers:
        print("Enable automation to benchmark without model steps.", file=sys.stderr)
        return 2
    if args.max_steps > 0:
        _warn_model_mismatch()
    from ..problems import active_problems, load_problems

    prov = provenance(args.problems)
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
    tasks = [p.as_dict() for p in active_problems(problems_all)]
    problems = tasks[start:]

    goal_feedback = not args.no_goal_feedback

    from .. import settings

    quiet = bool(settings.get("quiet"))

    if not problems:
        print(f"--start {args.start}: past the last problem", file=sys.stderr)
        return 2
    if provenance(args.problems) != prov:
        print("Problem set changed while loading.", file=sys.stderr)
        return 2
    earlier: list[dict] = []
    recorded = None
    solver_settings = _bench_settings(args, tasks)
    report = Path(args.report) if args.report else None
    partial = report.with_name(f"{report.stem}.partial{report.suffix}") if report else None
    source = Path(args.problems).resolve()
    outputs = [Path(p).resolve() for p in (report, partial, getattr(args, "results", None)) if p]
    if (source in outputs or len(set(outputs)) != len(outputs)
            or source.is_dir() and any(p.is_relative_to(source) for p in outputs)):
        print("Choose separate problem, report and result files.", file=sys.stderr)
        return 2
    if start and args.report and Path(args.report).exists():
        try:
            recorded = Path(args.report).read_bytes()
            earlier = _resume(recorded, tasks[:start], solver_settings, prov)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, leantool.LeanToolError) as exc:
            print(f"Cannot resume {args.report}: {exc}. Use a new report.", file=sys.stderr)
            return 2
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

    def changed() -> bool:
        try:
            return (provenance(args.problems) != prov or solver_settings != _bench_settings(args, tasks)
                    or recorded is not None and Path(args.report).read_bytes() != recorded)
        except OSError:
            return True

    if changed():
        print("Benchmark inputs, report or environment changed. Discarded this run.", file=sys.stderr)
        return 2
    try:
        summaries = checked_rows(tasks if earlier else problems, results, solver_settings, interrupted=interrupted)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"Benchmark results rejected. {exc}", file=sys.stderr)
        return 2
    metadata = _bench_metadata(results)
    solved = sum(r["proved"] for r in summaries)
    if getattr(args, "validate", False):
        from ..prover_loop import _get_lean_file
        from ..validate import validate_file

        lean_dir = _resolve_lean_dir()
        validated = sum(r["proved"] for r in earlier)
        for r in results[len(earlier):]:
            if r.get("outcome") == "refuted":
                try:
                    r.update(_replay_negative(r, lean_dir))
                except (ValueError, OSError, leantool.LeanToolError) as exc:
                    r.pop("false", None)
                    r.pop("refutation_check", None)
                    r.update(outcome="error", verification=None, error=str(exc))
                continue
            if r["proved"]:
                lf = Path(r.get("lean_file") or _get_lean_file(r["id"], lean_dir))
                if not lf.exists():
                    print(f"  validate fail {r['id']}: proof file missing ({lf})", file=sys.stderr)
                    r.update(proved=False, verified=False, verification=None, outcome="error", error="proof file missing")
                    r.pop("check", None)
                    r.pop("proof", None)
                    continue
                vr = validate_file(lf, lean_dir, expected_signature=r.get("statement", ""))
                if vr.ok and validate.matches_proof(r["statement"], r.get("proof", ""), vr.evidence):
                    validated += 1
                    r.update(check=vr.evidence, verification="validated")
                else:
                    reason = vr.reason if not vr.ok else "proof inputs changed"
                    print(f"  validate fail {r['id']}: {reason}")
                    r.update(proved=False, verified=False, verification=None, outcome="error", error=reason)
                    r.pop("check", None)
                    r.pop("proof", None)
        if changed():
            print("Inputs changed during validation. Discarded this run.", file=sys.stderr)
            return 2
        print(f"Validated: {validated}/{solved} (kernel replay)")
        # Rows that did not replay have been downgraded to errors.
        summaries = [_public_row(row) for row in results]

    counts = outcome_counts(summaries, len(tasks), not interrupted)
    solved, refuted = counts["score"], counts["refuted"]
    complete, unjudged = counts["complete"], counts["unjudged"]
    if complete:
        label = "Validated score" if getattr(args, "validate", False) else "Score"
        print(f"\n{label}: {solved}/{len(tasks)}")
    else:
        print(f"\nNo score. {unjudged} unjudged, {solved} verified, {refuted} refuted.")
    print(f"Total tokens: {total_tokens}, estimated cost: {llm.cost_text(metadata['total_cost_usd'])} "
          f"({metadata['pricing_status']})")
    _print_breakdown(results)
    if interrupted:
        report = partial
    if report:
        _atomic_write_text(
            report,
            json.dumps({
                **counts, "total_tokens": total_tokens, **metadata,
                "max_steps": args.max_steps, "solver": LEADERBOARD_SOLVER,
                "schema_version": SCHEMA_VERSION, "settings": solver_settings,
                "results": results, **prov,
            }, indent=2),
        )
        print(f"Report written to {report}")
    results_path = getattr(args, "results", None)
    if results_path and not interrupted:
        write_results(results_path, results, args, prov, complete=complete, settings=solver_settings, problems=len(tasks),
                      wall_seconds=time.monotonic() - started if not start else None)
    if interrupted:
        return 130
    # Keep the compatibility CLI's mixed-run exit. Consumers must check complete.
    return 2 if unjudged == len(tasks) else 0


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


def _public_check(report: dict) -> dict:
    """Only the audit summary and input identities, never local paths or logs."""
    fields = ("verified", "ok", "verdict", "scope", "targets", "target_matched", "audit_ok", "replayed",
              "partial", "allowed_axioms", "axioms", "input_sha256", "source_sha256", "spec_sha256",
              "statement_sha256", "olean_sha256", "toolchain")
    return {key: report[key] for key in fields if key in report}


def _public_row(row: dict) -> dict:
    """Summarize a just-checked row without upgrading a proposal to a verdict."""
    statement = row["statement"]
    outcome = row.get("outcome", "unresolved")
    claimed = row.get("proved") is True
    negative = row.get("refutation_check")
    accepted = (not row.get("error") and row.get("verification") != "skipped"
                and row.get("verified") is claimed and row.get("proved") is claimed)
    positive = (accepted and claimed and not row.get("false") and not negative and outcome == "verified"
                and validate.matches_proof(statement, row.get("proof"), row.get("check")))
    refuted = (accepted and not claimed and not row.get("check") and not row.get("proof")
               and outcome == "refuted" and disprove.is_refuted(statement, negative))
    result = {k: row[k] for k in ("id", "difficulty", "statement", "steps", "seconds", "tokens",
                                   "cost_usd", "statement_hash", "model", "provider", "model_calls",
                                   "pricing_status", "attempt_usage") if k in row}
    if type(row.get("attempts")) is int:
        result["attempts"] = row["attempts"]
    if positive:
        result.update(proof=row["proof"], check=_public_check(row["check"]))
    elif refuted:
        result["refutation"] = {k: negative[k] for k in (
            "original", "original_sha256", "statement_sha256", "proposition", "negation_spec", "lean") if k in negative}
        result["refutation"]["check"] = _public_check(negative["check"])
    elif row.get("error"):
        outcome = outcome if outcome in _FAILED else "error"
    elif claimed or row.get("false") or negative or row.get("verified") or outcome in {"verified", "refuted"}:
        outcome = "unaudited"
    elif outcome not in {"error", "cancelled", "unresolved", "rejected", "timed_out", "unavailable"}:
        outcome = "unresolved"
    return {**result, "proved": positive, "verified": positive, "outcome": outcome,
            "statement_sha256": digest(statement),
            "verification": ("validated" if row.get("verification") == "validated" else "lean")
            if positive or refuted else "skipped" if row.get("verification") == "skipped" else None}


def write_results(path: str, results: list[dict], args: argparse.Namespace,
                  prov: dict | None = None, solver: str = LEADERBOARD_SOLVER,
                  *, wall_seconds: float | None = None, complete: bool = True,
                  settings: dict | None = None, problems: int | None = None) -> None:
    """Write a compact, web-friendly per-problem results document.

    Leaner than ``--report``: per-problem entries carry only the fields the
    site's benchmark page renders (the proof and counts, omitting traces and private paths),
    wrapped with run provenance so the page can attribute scores to a model +
    commit.
    """
    metadata = _bench_metadata(results)
    model = getattr(args, "name", None) or metadata["model"] or (
        "unknown" if metadata["model_calls"] else "no model")
    compact = [_public_row(row) for row in results]
    counts = outcome_counts(compact, len(compact) if problems is None else problems, complete)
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
            **counts,
            "total_tokens": sum(r.get("tokens", 0) for r in compact),
            **({"settings": settings} if settings else {}),
            "n_attempts": getattr(args, "n_attempts", 1),
            **({"wall_seconds": round(wall_seconds, 2)} if wall_seconds is not None else {}),
            "results": compact,
        }, indent=2),
    )
    print(f"Results written to {path}")
