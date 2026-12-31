"""No-LLM baseline runner (`prover lean-baseline`).

How many problems need no model at all? This is the honest floor the agent must
beat. Three ways to find out:

- `automation` (default): what `prover prove` does before it asks a model
  (agent/automation.py). The proofs need nothing but Mathlib.
- `prover_finish`: the hammer chain of ProverSupport, one Lean run per problem.
- `prover_search`: its bounded proof search.

Every proof is audited like the agent's own (agent/validate.py). Output is a
per-tier table plus solved/unsolved lists, written to a JSON report.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from . import check, leantool, validate
from .events import counterexample
from .lean import check_file, patient
from .problems import outcome_counts, statement_hash
from .proofkit import digest
from .proofkit.engine import strict_json
from .prover_loop import _execution_failure, proof_outcome, prove
from .validate import audit_file

TACTICS = ("automation", "prover_finish", "prover_search")

HEADER = "import Mathlib\nimport ProverSupport\n\nopen BigOperators Nat Finset\n\n"
SEARCH_OPTIONS = "set_option maxHeartbeats 0\n\n"


def _signature(statement: str) -> str:
    from .lean import split_signature

    return split_signature(statement)


def build_lean_file(statement: str, tactic: str = "prover_finish",
                    search_budget: int = 1000, search_depth: int = 3) -> str:
    """The single-file check body: header + statement + one native tactic."""
    options = SEARCH_OPTIONS if tactic == "prover_search" else ""
    if tactic == "prover_search" and search_budget != 1000:
        options += f"set_option prover_search.budget {search_budget}\n"
    body = "prover_finish" if tactic == "prover_finish" else f"prover_search {search_depth}"
    return HEADER + options + _signature(statement) + "\n  " + body + "\n"


@dataclass
class Problem:
    id: str
    difficulty: str | None
    statement: str


def load_problems(path: Path) -> list[Problem]:
    raw = strict_json(path.read_bytes())
    if isinstance(raw, dict):
        raw = raw.get("problems", [])
    problems = []
    for p in raw:
        problems.append(Problem(
            id=str(p.get("id", f"p{len(problems) + 1}")),
            difficulty=p.get("difficulty") or p.get("tier") or "unknown",
            statement=p["statement"],
        ))
    if len({p.id for p in problems}) != len(problems):
        raise ValueError("duplicate problem id")
    return problems


def _safe_id(problem_id: str) -> str:
    """Restrict an untrusted problem id to filesystem-safe characters so it
    can never escape the tmp dir via ``..``/``/`` when used in a filename."""

    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", problem_id)
    return cleaned.strip(". ") or "problem"


@patient()
def run_baseline(
    problems: list[Problem],
    lean_dir: Path,
    tmp_dir: Path,
    tactic: str = "prover_finish",
    timeout: int = 120,
    search_budget: int = 1000,
    search_depth: int = 3,
    parallel: int = 1,
    on_result: Callable[[dict], None] = lambda _: None,
) -> dict:
    tmp_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()

    def automatic(p: Problem) -> dict:
        r = prove(p.statement, max_steps=0, verbose=False, record_session=False)
        outcome = proof_outcome(r, p.statement)
        if outcome == "verified":
            return {"proved": True, "output": "", "outcome": outcome, "check": r.check,
                    "tactic": _signature_rest(r.proof, p.statement), "proof": r.proof}
        if outcome == "refuted":
            why = counterexample(r.refutation)
            return {"proved": False, "output": f"false: {why}", "outcome": outcome,
                    "refutation_check": r.refutation, "false": why}
        return {"proved": False, "output": (r.error or r.open_goals or "not proved")[-400:], "outcome": outcome,
                **({"error": r.error} if r.error else {})}

    def native(p: Problem) -> dict:
        # Two different problem ids can have the same filesystem-safe spelling.
        with tempfile.TemporaryDirectory(dir=tmp_dir) as folder:
            f = Path(folder) / f"Baseline_{_safe_id(p.id)}.lean"
            candidate = build_lean_file(p.statement, tactic, search_budget, search_depth)
            f.write_bytes(candidate.encode())
            ok, output = check_file(f, lean_dir, timeout=timeout)
            if not ok:
                if failure := _execution_failure(output, lean_dir):
                    outcome, problem = failure
                    return {"proved": False, "output": problem, "outcome": outcome, "error": problem}
                return {"proved": False, "output": output[-400:], "outcome": "unresolved"}
            audit = audit_file(f, lean_dir, expected_signature=p.statement, timeout=timeout)
            if (not audit.ok or f.read_bytes() != candidate.encode()
                    or not validate.matches_proof(p.statement, candidate, audit.evidence)):
                why = audit.reason if not audit.ok else "proof inputs changed"
                return {"proved": False, "output": why[-400:], "outcome": "error", "error": why}
            return {"proved": True, "output": "", "proof": candidate, "check": audit.evidence, "outcome": "verified"}

    def work(p: Problem) -> dict:
        start = time.time()
        found = (automatic if tactic == "automation" else native)(p)
        entry = {"id": p.id, "difficulty": p.difficulty, "statement": p.statement, **found,
                 "statement_hash": statement_hash(p.statement), "statement_sha256": digest(p.statement.strip()),
                 "verified": found["proved"], "steps": 0, "tokens": 0, "model_calls": 0,
                 "seconds": round(time.time() - start, 1)}
        with lock:
            done.append(entry)
            print(f"[{len(done)}/{len(problems)}] {p.id:<28} {entry['outcome']}",
                  file=sys.stderr, flush=True)
            on_result(entry)
        return entry

    done: list[dict] = []
    lock = Lock()
    with ThreadPoolExecutor(max(1, parallel)) as pool:
        entries = list(pool.map(work, problems))
    solved = [e for e in entries if e["proved"]]
    unsolved = [e for e in entries if not e["proved"]]
    return {
        "tactic": tactic,
        **outcome_counts(entries, len(problems), True),
        "max_steps": 0, "model_calls": 0, "total_tokens": 0,
        "solved": len(solved),
        "seconds": round(time.time() - t0, 2),
        "search_budget": search_budget if tactic == "prover_search" else None,
        "search_depth": search_depth if tactic == "prover_search" else None,
        "tiers": _tiers(solved, problems),
        "solved_ids": solved,
        "unsolved_ids": unsolved,
    }


def _signature_rest(proof: str, statement: str) -> str:
    """The tactics of a finished file, without its header and statement."""
    _, found, rest = proof.partition(_signature(statement))
    return rest.strip("\n") if found else proof


def _tiers(solved: list[dict], all_problems: list[Problem]) -> dict[str, dict]:
    totals: dict[str, int] = defaultdict(int)
    for p in all_problems:
        totals[p.difficulty] += 1
    counts: dict[str, int] = defaultdict(int)
    for s in solved:
        counts[s["difficulty"]] += 1
    return {
        d: {"solved": counts[d], "total": totals[d]}
        for d in totals
    }


def print_report(report: dict) -> None:
    print(f"\ntactic:       {report['tactic']}")
    print(f"total:        {report['total']}")
    if report.get("complete") is False:
        print("Incomplete run. No aggregate score.")
        print(f"checked proofs: {report['solved']}")
        return
    pct_all = report["solved"] / report["total"] if report["total"] else 0.0
    print(f"solved:       {report['solved']}  ({pct_all:.0%})")
    print(f"wall time:    {report['seconds']}s")
    print("\nper tier:")
    for tier, v in sorted(report["tiers"].items()):
        pct = v["solved"] / v["total"] if v["total"] else 0
        print(f"  {tier:<10} {v['solved']:>3}/{v['total']:<3} ({pct:.0%})")
    print("\nsolved ids:")
    print("  " + " ".join(s["id"] for s in report["solved_ids"]) or "  (none)")
    print("\nunsolved ids:")
    print("  " + " ".join(s["id"] for s in report["unsolved_ids"]) or "  (none)")


def _source_of(pid: str) -> str:
    """Category of a problem id: 'minif2f_amc12_2001_p2' -> 'amc12'."""
    body = pid
    for prefix in ("minif2f_",):
        if body.startswith(prefix):
            body = body[len(prefix):]
            break
    return body.split("_", 1)[0]


def print_category_breakdown(report: dict) -> None:
    """Per-source solved/total breakdown plus the solved ids in each bucket."""
    by_source: dict[str, dict[str, list[str]]] = {}
    for s in report["solved_ids"]:
        by_source.setdefault(_source_of(s["id"]), {"solved": [], "unsolved": []})["solved"].append(s["id"])
    for s in report["unsolved_ids"]:
        by_source.setdefault(_source_of(s["id"]), {"solved": [], "unsolved": []})["unsolved"].append(s["id"])
    print("\nper source:")
    for src in sorted(by_source):
        bucket = by_source[src]
        n = len(bucket["solved"]) + len(bucket["unsolved"])
        print(f"  {src:<14} {len(bucket['solved']):>3}/{n:<3} "
              f"({len(bucket['solved']) / n:.0%})")
        if bucket["solved"]:
            print(f"      solved: {' '.join(bucket['solved'])}")


def _restore(raw: bytes, problems: list[Problem], args, settings: dict, root: Path) -> tuple[dict, float]:
    """Restore a reviewed local checkpoint through the ordinary benchmark replay."""
    from .cli.bench import _resume_row

    saved = strict_json(raw)
    known = {p.id: p for p in problems}
    if not isinstance(saved, dict):
        raise TypeError("expected a report")
    if saved.get("tactic") != args.tactic:
        raise ValueError(f"results of {saved.get('tactic')}")
    rows: dict[str, dict] = {}
    for key in ("solved_ids", "unsolved_ids"):
        if not isinstance(saved.get(key), list):
            raise TypeError("expected solved and unsolved rows")
        for row in saved[key]:
            name = row.get("id") if isinstance(row, dict) else None
            if not isinstance(name, str) or name not in known or name in rows:
                raise ValueError(f"other problems or duplicate id ({name})")
            if row.get("proved") is not (key == "solved_ids"):
                raise ValueError("conflicting saved status")
            rows[name] = row
    if saved.get("settings") != settings:
        raise ValueError("different problems, engine or search settings")
    seconds = saved.get("seconds")
    if type(seconds) not in (int, float) or seconds < 0:
        raise ValueError("invalid saved duration")
    kept = {}
    for index, task in enumerate(problems, 1):
        if task.id not in rows or (not args.resume and index >= args.start):
            continue
        row = rows[task.id]
        if row.get("tokens") != 0 or row.get("model_calls") != 0 or row.get("steps") != 0:
            raise ValueError("expected model-free rows")
        if row.get("outcome") in {"error", "cancelled", "timed_out", "unavailable"}:
            continue
        checked = _resume_row(row, vars(task), root)
        if checked["proved"]:
            if args.tactic != "automation" and checked["proof"] != build_lean_file(
                    task.statement, args.tactic, args.search_budget, args.search_depth):
                raise ValueError("different native tactic")
            checked["tactic"] = _signature_rest(checked["proof"], task.statement)
            checked["output"] = ""
        elif checked["outcome"] == "refuted":
            checked["output"] = "false: verified negation"
        kept[task.id] = checked
    return kept, float(seconds) if kept else 0.0


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--problems", default="benchmark/problems.json",
                    help="benchmark JSON file (list of {id,difficulty,statement})")
    ap.add_argument("--out", default=None,
                    help="JSON report path (default benchmark/automation_baseline.json, "
                         "or benchmark/lean_baseline.json for the native tactics)")
    ap.add_argument("--tactic", default="automation", choices=TACTICS,
                    help="what to try (default automation)")
    ap.add_argument("--parallel", type=int, default=1,
                    help="problems at the same time (each needs about 4 GB with Mathlib)")
    ap.add_argument("--timeout", type=int, default=120,
                    help="per-problem Lean timeout (seconds)")
    ap.add_argument("--search-budget", type=int, default=1000,
                    help="prover_search node budget (default 1000, e.g. 4000)")
    ap.add_argument("--search-depth", type=int, default=3,
                    help="prover_search depth (default 3, e.g. 4)")
    ap.add_argument("--start", type=int, default=1,
                    help="resume from problem N (1-indexed)")
    ap.add_argument("--resume", action="store_true",
                    help="replay a trusted local report and try the remaining problems")
    ap.add_argument("--results", default=None, metavar="FILE",
                    help="also write a short version for the website")
    ap.add_argument("--report-only", metavar="REPORT_JSON",
                    help="load a finished report and print summary/breakdown")
    args = ap.parse_args(argv)

    from .cli.bench import (
        _atomic_write_text,
        _engine_sources,
        provenance,
        write_results,
    )
    from .prover_loop import _resolve_lean_dir, hammer_settings

    lean_dir = _resolve_lean_dir()

    if args.report_only:
        report = strict_json(Path(args.report_only).read_bytes())
        print("Historical report only. No proof was replayed.")
        print_report(report)
        print_category_breakdown(report)
        return 0

    prov = provenance(args.problems)
    try:
        problems = load_problems(Path(args.problems))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"Invalid problem set: {exc}", file=sys.stderr)
        return 1
    if not problems or not prov["problems_sha256"]:
        print("no problems found", file=sys.stderr)
        return 1
    if min(args.start, args.parallel, args.timeout, args.search_budget, args.search_depth) < 1 or args.start > len(problems):
        print("Use positive limits and a start index in the problem set.", file=sys.stderr)
        return 1
    out = Path(args.out or f"benchmark/{'automation' if args.tactic == 'automation' else 'lean'}_baseline.json")
    outputs = [out.resolve()] + ([Path(args.results).resolve()] if args.results else [])
    if Path(args.problems).resolve() in outputs or len(set(outputs)) < len(outputs):
        print("Choose separate problem, report and result files.", file=sys.stderr)
        return 1
    settings = {**prov, "engine_source_sha256": _engine_sources(), "project_sha256": check.project_digest(lean_dir),
                "allowed_axioms": sorted(check.STANDARD_AXIOMS), "max_steps": 0, "parallel": args.parallel,
                "timeout": args.timeout, "search_depth": args.search_depth, "search_budget": args.search_budget,
                "tactic": args.tactic, "search": hammer_settings() if args.tactic == "automation" else None}
    by_id, before, previous = {}, 0.0, None
    if out.exists():
        try:
            previous = out.read_bytes()
            by_id, before = _restore(previous, problems, args, settings, lean_dir)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, leantool.LeanToolError) as exc:
            print(f"Cannot use {out}: {exc}. Choose another file with --out.", file=sys.stderr)
            return 1
    slice_problems = [p for p in problems[args.start - 1:] if p.id not in by_id]
    began = time.time()
    out.parent.mkdir(parents=True, exist_ok=True)

    def save(entry: dict | None = None) -> dict:
        """The report so far. Written after every problem: a run takes hours and may be interrupted."""
        nonlocal previous
        if (provenance(args.problems) != prov or check.project_digest(lean_dir) != settings["project_sha256"]
                or (out.read_bytes() if out.exists() else None) != previous
                or not entry and _engine_sources() != settings["engine_source_sha256"]):
            raise RuntimeError("benchmark inputs or checkpoint changed while solving")
        if entry:
            by_id[str(entry["id"])] = entry
        solved = sorted((e for e in by_id.values() if e["proved"]), key=lambda e: str(e["id"]))
        report = {
            "tactic": args.tactic, "settings": settings, "problems_sha256": prov["problems_sha256"],
            **outcome_counts(list(by_id.values()), len(problems), True),
            "max_steps": 0, "model_calls": 0, "total_tokens": 0,
            "solved": len(solved),
            "seconds": round(before + time.time() - began, 2),
            "search_budget": args.search_budget if args.tactic == "prover_search" else None,
            "search_depth": args.search_depth if args.tactic == "prover_search" else None,
            "tiers": _tiers(solved, problems),
            "solved_ids": solved,
            "unsolved_ids": sorted((e for e in by_id.values() if not e["proved"]), key=lambda e: str(e["id"])),
        }
        encoded = json.dumps(report, ensure_ascii=False, indent=2)
        _atomic_write_text(out, encoded)
        previous = encoded.encode()
        return report

    print(f"baseline: {len(slice_problems)} problems this run, tactic={args.tactic}, "
          f"lean_dir={lean_dir}", file=sys.stderr)
    try:
        run_baseline(slice_problems, lean_dir, lean_dir / "tmp", tactic=args.tactic, timeout=args.timeout,
                     search_budget=args.search_budget, search_depth=args.search_depth, parallel=args.parallel, on_result=save)
        report = save()
    except (RuntimeError, OSError) as exc:
        print(f"Could not save this run: {exc}", file=sys.stderr)
        return 1
    print_report(report)
    print(f"\nreport written to {out}")
    if args.results:
        # In the order of the problem file, which goes from easy to hard.
        tried = [by_id[p.id] for p in problems if p.id in by_id]
        write_results(args.results, tried, argparse.Namespace(name="Lean automation, no model", max_steps=0),
                      prov, solver=args.tactic, complete=report["complete"], settings=settings, problems=len(problems))
    return 2 if by_id and all(row["outcome"] in {"error", "timed_out", "unavailable"}
                             for row in by_id.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
