"""Run different tactic orderings on identical Lean goals with a common cap."""
from __future__ import annotations

import json
import platform
import time
from pathlib import Path

from . import check, fill, leantool, strategies, tactic_search
from .proofkit import digest
from .proofkit.modules import current, observe_project, signal
from .validate import runs_code

BASELINE = ("ring", "linarith", "nlinarith", "positivity", "simp", "omega", "grind", "norm_num")


def add_commands(sub):
    p = sub.add_parser("compare-search", help="compare tactic orderings locally on a Lean file with gaps")
    p.add_argument("path", type=Path)
    p.add_argument("--attempts", type=int, choices=range(1, 9), default=4, help="attempts per gap per ordering")
    p.add_argument("--seconds", type=int, default=10, help="Lean budget per attempt, adjusted for system load")
    p.add_argument("--ranker", type=Path, help="compare a locally trained arithmetic ranker on unseen goals")
    p.add_argument("--candidates", type=Path, help="optional JSON of additional named strategies keyed by gap line")
    p.add_argument("--explore", action="store_true", help="include best-of-N, beam and sketch completion")
    p.add_argument("--beam-width", type=int, choices=range(1, 9), help="branches kept per depth with --explore (default 2)")
    p.add_argument("--proposal", metavar="STRATEGY", help="emit just this strategy's complete replayed proposal for review")
    p.set_defaults(fn=command)


def _plans(gaps, limit, extra, *, explore=False):
    plans = {"baseline": [], "guided": []}
    for gap in gaps:
        if not gap.provable or len(gap.goals) != 1:
            raise ValueError(f"expected a single proposition at line {gap.line}")
        guided = [t for t in strategies.scripts(gap.goals[0]) if len(t) <= 2500 and not t.rstrip().endswith("?")]
        plans["baseline"].append(list(BASELINE[:limit]))
        plans["guided"].append(list(dict.fromkeys([*guided, *BASELINE]))[:limit])
    if explore:
        for mode in tactic_search.MODES:
            plans[mode] = [tactic_search.initial(g.goals[0], mode, limit) for g in gaps]
    if extra is not None:
        if not isinstance(extra, dict) or len(extra) > 8 or {"baseline", "guided"} & extra.keys():
            raise ValueError("expected up to eight distinct additional strategies")
        lines = {str(g.line) for g in gaps}
        for name, by_line in extra.items():
            if not isinstance(by_line, dict) or set(by_line) != lines or len(lines) != len(gaps):
                raise ValueError("expected one candidate list for each distinct gap line")
            plans[name] = [by_line[str(g.line)] for g in gaps]
    for label, plan in plans.items():
        for group in plan:
            if explore:
                prepared = tactic_search.proposals(group)
                if len(prepared) != len(group) or len(prepared) > limit:
                    raise ValueError("search requires distinct seeds within the attempt limit")
                if label in ("beam", "sketch"):
                    continue
            if not isinstance(group, list) or len(group) != limit or any(
                    not isinstance(t, str) or not t.strip() or len(t) > 2500 or t.rstrip().endswith("?")
                    or runs_code(t) for t in group) or len({t.strip() for t in group}) != limit:
                raise ValueError(f"expected {limit} distinct tactics per gap, up to 2500 characters each, no trailing ?")
    return plans


def _explore(session, original, gaps, groups, mode, limit, seconds, width):
    rows = []
    for gap, seeds in zip(gaps, groups, strict=True):
        result = tactic_search.explore(session, original, gap, seeds, mode, limit, seconds,
                                       width=width if mode == "beam" else 2)
        trace = result["results"]
        rows.append({"name": gap.decl, "line": gap.line, "seeds": seeds,
                     "candidates": [t["proof"] for t in trace], "attempts": {
                         t["proof"]: round(1000 * t["seconds"]) for t in trace},
                     "trace": trace, "solution": result["solution"], "termination": result["termination"]})
    return {"gaps": rows, "mode": mode, "attempts_used": sum(len(r["trace"]) for r in rows)}


def _ranked(gaps, ranker, attempts):
    from .pilots import _goal, _rank

    if not isinstance(ranker, dict) or not isinstance(ranker.get("train_sha256"), list) or not ranker["train_sha256"]:
        raise ValueError("retrain the ranker to record its training set digests")
    plans = {"ranked": [], "frequency": []}
    for gap in gaps:
        context, sep, target = gap.goals[0].partition("⊢")
        if not sep:
            raise ValueError("expected an arithmetic goal")
        goal = _goal(f"theorem test ({context.strip()}) : {target.strip()}")
        if digest(goal) in ranker["train_sha256"]:
            raise ValueError(f"training overlap at line {gap.line}")
        tactics = _rank(ranker, goal)
        frequent = sorted(tactics, key=lambda t: (-ranker["counts"][t], t))
        for label, ordering in (("ranked", tactics), ("frequency", frequent)):
            plans[label].append(list(dict.fromkeys([*ordering, *BASELINE]))[:attempts])
    return plans


def compare(path: Path, attempts: int, seconds: int, extra=None, *, explore=False, beam_width=None, ranker=None):
    if beam_width is not None and (not explore or not 1 <= beam_width <= 8):
        raise ValueError("--beam-width needs --explore and a width of 1–8")
    width = beam_width or 2
    if path.suffix != ".lean" or not path.is_file() or not 1 <= seconds <= 120 or not 1 <= attempts <= 8:
        raise ValueError("expected a Lean file, 1–120 seconds and 1–8 attempts")
    path = path.resolve()
    revision = signal(path)
    original = path.read_bytes().decode()
    base = digest(original)
    project = leantool.open_project(path)
    receipt = check.receipt(project, path)
    watched = observe_project(project.root, original, "")
    build = leantool.build_state(project.root)

    def unchanged():
        return (check.receipt(project, path) == receipt and path.read_bytes() == original.encode()
                and signal(path) == revision and leantool.build_state(project.root) == build
                and current(project.root, watched))

    setup = leantool.file_setup(project, path)
    if not unchanged():
        raise ValueError("file or project changed during search setup")
    results = {}
    with project.workdir() as folder:
        session = fill.Session(project, setup, folder, str(path), seconds=seconds)
        session.jobs = 1
        raw = session.scan(original)
        errors = [m["text"] for m in raw["messages"] if m["severity"] == "error"]
        if errors:
            raise ValueError(errors[0])
        gaps = session.gaps(original, raw)
        if not 1 <= len(gaps) <= 100:
            raise ValueError("expected a file with 1–100 gaps")
        plans = _plans(gaps, attempts, extra, explore=explore)
        if ranker is not None:
            if {"ranked", "frequency"} & plans.keys():
                raise ValueError("strategy names ranked and frequency are reserved with --ranker")
            plans.update(_ranked(gaps, ranker, attempts))
        effective_seconds = round(seconds * leantool.busy())
        for label, groups in plans.items():
            started = time.monotonic()
            if explore:
                mode = label if label in tactic_search.MODES else "best_of_n"
                results[label] = _explore(session, original, gaps, groups, mode, attempts, effective_seconds, width)
                results[label]["wall_seconds"] = round(time.monotonic() - started, 3)
                continue
            answer = session.scan(original, scripts=list(enumerate(groups)), seconds=effective_seconds)
            results[label] = {"wall_seconds": round(time.monotonic() - started, 3), "gaps": [], "attempts_used": 0}
            if any(m["severity"] == "error" for m in answer["messages"]):
                raise ValueError("scan failed during search")
            for gap, group, row in zip(gaps, groups, answer["sorries"], strict=True):
                if (gap.start != row["start"] or gap.stop != row["stop"]
                        or gap.decl != row["decl"] or gap.goals != row["goals"]):
                    raise ValueError("goal changed during search")
                # Serial firstThatWorks reports each completed tactic in times
                # and only the winner in attempts.
                times = row.get("times")
                solution = fill.winner(row["attempts"])
                if (not isinstance(times, dict) or (solution and not times)
                        or any(key not in group or type(ms) is not int or ms < 0 for key, ms in times.items())):
                    raise ValueError("unexpected tactic timings")
                results[label]["attempts_used"] += len(times)
                results[label]["gaps"].append({"name": gap.decl, "line": gap.line, "candidates": group,
                                               "attempts": times, "solution": solution})
        # Replay each distinct completed file against the original statements.
        # A missing tactic may be supplied by another arm for replay, never for scoring.
        cache = {}
        audits = {}
        spec = None
        for strategy in results.values():
            rows = strategy["gaps"]
            proofs = [row["solution"] or next((arm["gaps"][i]["solution"] for arm in results.values()
                      if arm["gaps"][i]["solution"]), None) for i, row in enumerate(rows)]
            strategy["closed"] = sum(bool(row["solution"]) for row in rows)
            strategy["verified"] = 0
            strategy["completed_targets"] = []
            strategy["shared_replay"] = False
            if not all(proofs) or not strategy["closed"]:
                continue
            text = fill.splice(original, [fill.replacement(original, gap, proof)
                                         for gap, proof in zip(gaps, proofs, strict=True)])
            sha = digest(text)
            if sha not in cache:
                if spec is None:
                    spec = check.compile_spec(project, path, setup, folder, 300)
                with project.workdir() as stage:
                    src = stage / "Solution.lean"
                    src.write_bytes(text.encode())
                    audit = check.verify(project, src, setup, stage, spec=spec)
                    audit.file = path.name
                    exact = audit.verified and audit.source_sha256 == sha and audit.spec_sha256 == base
                    cache[sha] = frozenset(audit.targets) if exact else frozenset()
                    audits[sha] = {"source": text, "check": audit.as_dict()}
            strategy["replay_sha256"] = sha
            strategy["shared_replay"] = strategy["closed"] < len(gaps)
            credit = [row["name"] for row in rows if row["solution"] and row["name"] in cache[sha]]
            strategy["verified"] = len(credit)
            if not strategy["shared_replay"]:
                strategy["completed_targets"] = sorted(set(credit))
    if not unchanged():
        raise ValueError("file or project changed during search")
    receipt["sha256"] = {path.name: base}
    if ranker is not None:
        receipt["ranker_sha256"] = digest(json.dumps(ranker, sort_keys=True, allow_nan=False))
    return {"receipt": receipt, "system": platform.platform(), "machine": platform.machine(), "model_calls": 0, "gaps": len(gaps),
            "attempt_limit": attempts, "seconds_per_attempt": seconds, "effective_seconds": effective_seconds, "parallel": 1,
            **({"beam_width": width} if explore else {}), "strategies": results, "replays": audits}


def proposal(report, strategy, path):
    if strategy not in report["strategies"]:
        raise ValueError(f"unknown strategy {strategy}")
    arm = report["strategies"][strategy]
    if arm["verified"] != report["gaps"] or not all(r["solution"] for r in arm["gaps"]):
        return {"ok": False, "strategy": strategy, "error": "strategy did not independently verify every gap"}
    replay = report["replays"][arm["replay_sha256"]]
    base = report["receipt"]["sha256"][path.name]
    sha = digest(replay["source"])
    audit = replay["check"]
    if (digest(path.read_bytes()) != base or sha != arm["replay_sha256"]
            or audit["source_sha256"] != sha or audit["spec_sha256"] != base
            or audit["verified"] is not True or audit["scope"] != "theorem"
            or any(r["name"] not in audit["targets"] for r in arm["gaps"])):
        return {"ok": False, "strategy": strategy, "error": "proposal does not match this search"}
    return {"ok": True, "strategy": strategy, "path": str(path), "source": replay["source"],
            "base_sha256": base, "check": audit, "written": False}


def command(args):
    try:
        extra = json.loads(args.candidates.read_bytes()) if args.candidates else None
        report = compare(args.path.resolve(), args.attempts, args.seconds, extra,
                         explore=args.explore, beam_width=args.beam_width,
                         ranker=json.loads(args.ranker.read_bytes()) if args.ranker else None)
        if args.proposal:
            candidate = proposal(report, args.proposal, args.path.resolve())
            print(json.dumps(candidate, allow_nan=False))
            return 0 if candidate["ok"] else 1
    except (OSError, ValueError, KeyError, TypeError, leantool.LeanToolError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    print(json.dumps(report, allow_nan=False))
    return 0 if any(s["verified"] == report["gaps"] for s in report["strategies"].values()) else 1
