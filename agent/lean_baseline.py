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
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from .events import counterexample
from .lean import check_file, patient
from .prover_loop import prove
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
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("problems", [])
    problems = []
    for p in raw:
        problems.append(Problem(
            id=str(p.get("id", f"p{len(problems) + 1}")),
            difficulty=p.get("difficulty") or p.get("tier") or "unknown",
            statement=p["statement"],
        ))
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
        why = f"false: {counterexample(r.refutation)}" if r.refutation else r.error or r.open_goals or "not proved"
        return {"proved": r.proved, "output": "" if r.proved else why[-400:],
                **({"tactic": _signature_rest(r.proof, p.statement), "proof": r.proof} if r.proved else {})}

    def native(p: Problem) -> dict:
        f = tmp_dir / f"Baseline_{_safe_id(p.id)}.lean"
        f.write_text(build_lean_file(p.statement, tactic, search_budget,
                                     search_depth), encoding="utf-8")
        ok, output = check_file(f, lean_dir, timeout=timeout)
        if ok and not (audit := audit_file(f, lean_dir, expected_signature=p.statement)).ok:
            ok, output = False, audit.reason
        return {"proved": ok, "output": "" if ok else output[-400:],
                **({"proof": f.read_text(encoding="utf-8")} if ok else {})}

    def work(p: Problem) -> dict:
        start = time.time()
        found = (automatic if tactic == "automation" else native)(p)
        entry = {"id": p.id, "difficulty": p.difficulty, "statement": p.statement, **found,
                 "seconds": round(time.time() - start, 1)}
        with lock:
            done.append(entry)
            print(f"[{len(done)}/{len(problems)}] {p.id:<28} {'OK' if entry['proved'] else 'FAIL'}",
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
        "total": len(problems),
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
                    help="try only the problems that the report does not have yet")
    ap.add_argument("--results", default=None, metavar="FILE",
                    help="also write a short version for the website")
    ap.add_argument("--report-only", metavar="REPORT_JSON",
                    help="load a finished report and print summary/breakdown")
    args = ap.parse_args(argv)

    from .cli.bench import _atomic_write_text, provenance, write_results
    from .prover_loop import _resolve_lean_dir

    lean_dir = _resolve_lean_dir()

    if args.report_only:
        report = json.loads(Path(args.report_only).read_text(encoding="utf-8"))
        print_report(report)
        print_category_breakdown(report)
        return 0

    problems = load_problems(Path(args.problems))
    if not problems:
        print("no problems found", file=sys.stderr)
        return 1
    slice_problems = problems[max(0, args.start - 1):]
    out = Path(args.out or f"benchmark/{'automation' if args.tactic == 'automation' else 'lean'}_baseline.json")
    prior: dict = {}
    if out.exists():
        try:
            prior = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"{out} is unreadable ({exc}); fix or move it first", file=sys.stderr)
            return 1
        known = {p.id: " ".join(p.statement.split()) for p in problems}
        others = [str(e.get("id")) for e in prior.get("solved_ids", []) + prior.get("unsolved_ids", [])
                  if str(e.get("id")) not in known]
        if others or prior.get("tactic", args.tactic) != args.tactic:
            what = f"other problems ({', '.join(others[:3])}, ...)" if others else f"results of {prior['tactic']}"
            print(f"{out} holds {what}. Choose another file with --out, or remove it.", file=sys.stderr)
            return 1
        for key in ("solved_ids", "unsolved_ids"):      # a changed statement has to be tried again
            prior[key] = [e for e in prior.get(key, [])
                          if " ".join(str(e.get("statement", known[str(e["id"])])).split()) == known[str(e["id"])]]

    # Merge this slice into any prior report so `--start N` resumes instead of
    # overwriting the already-solved ids. Newest result wins per id.
    by_id = {str(e.get("id")): e for e in prior.get("solved_ids", []) + prior.get("unsolved_ids", [])}
    if args.resume:
        slice_problems = [p for p in slice_problems if p.id not in by_id]
    began, before = time.time(), float(prior.get("seconds", 0.0))
    out.parent.mkdir(parents=True, exist_ok=True)

    def save(entry: dict | None = None) -> dict:
        """The report so far. Written after every problem: a run takes hours and may be interrupted."""
        if entry:
            by_id[str(entry["id"])] = entry
        solved = sorted((e for e in by_id.values() if e["proved"]), key=lambda e: str(e["id"]))
        report = {
            "tactic": args.tactic,
            "total": len(by_id),
            "solved": len(solved),
            "seconds": round(before + time.time() - began, 2),
            "search_budget": args.search_budget if args.tactic == "prover_search" else None,
            "search_depth": args.search_depth if args.tactic == "prover_search" else None,
            "tiers": _tiers(solved, problems),
            "solved_ids": solved,
            "unsolved_ids": sorted((e for e in by_id.values() if not e["proved"]), key=lambda e: str(e["id"])),
        }
        _atomic_write_text(out, json.dumps(report, ensure_ascii=False, indent=2))
        return report

    print(f"baseline: {len(slice_problems)} problems this run, tactic={args.tactic}, "
          f"lean_dir={lean_dir}", file=sys.stderr)
    run_baseline(slice_problems, lean_dir, lean_dir / "tmp", tactic=args.tactic, timeout=args.timeout,
                 search_budget=args.search_budget, search_depth=args.search_depth, parallel=args.parallel, on_result=save)
    report = save()
    print_report(report)
    print(f"\nreport written to {out}")
    if args.results:
        # In the order of the problem file, which goes from easy to hard.
        tried = [{**by_id[p.id], "steps": 0, "tokens": 0} for p in problems if p.id in by_id]
        write_results(args.results, tried, argparse.Namespace(name="Lean automation, no model", max_steps=0),
                      provenance(args.problems), solver=args.tactic)
    return 0


if __name__ == "__main__":
    sys.exit(main())
