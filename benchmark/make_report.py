#!/usr/bin/env python3
"""Assemble report.json from session JSONL logs (~/.prover/sessions/).

Use after a bench run (especially if the process was interrupted before it
could write the report, e.g. a hung worker): reconstructs per-problem results
with full traces from the durable session files.
"""

import json
import os
import re
import sys
import tempfile
from pathlib import Path

TIER = {"trivial": 0, "easy": 1, "medium": 2, "hard": 3}


def _sessions_dir() -> Path:
    override = os.environ.get("PROVER_SESSIONS_DIR")
    if override:
        return Path(override)
    try:
        from agent.paths import ProverPaths
        return ProverPaths().sessions_dir
    except Exception:  # noqa: BLE001 — standalone utility, keep a sane default
        return Path.home() / ".prover" / "sessions"


def _safe_pid(pid: str) -> str:
    return re.sub(r"\W+", "_", pid)[:40].strip("_")  # same rule as session.flat._sanitize


def latest_session(pid: str, sessions_dir: Path | None = None) -> Path | None:
    sdir = sessions_dir or _sessions_dir()
    if not sdir.is_dir():
        return None
    safe = _safe_pid(pid)
    candidates = [
        p for p in sdir.glob("*.jsonl")
        if p.is_file() and p.name != "index.jsonl"
        and p.stem.endswith(f"-{safe}")
    ]
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for p in candidates:
        recs = load(p)
        start = next((r for r in recs if r.get("event") == "start"), None)
        if start is None or start.get("problem_id") in (None, pid):
            return p
    return None


def load(path: Path) -> list[dict]:
    recs = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line:
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    recs.append(obj)
            except json.JSONDecodeError:
                continue
    return recs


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


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    problems_path = Path(args[0]) if len(args) > 0 else Path("benchmark/problems.json")
    out_path = Path(args[1]) if len(args) > 1 else Path("report.json")
    sdir = _sessions_dir()

    problems = json.loads(problems_path.read_text(encoding="utf-8"))
    results = []
    missing = []
    for p in problems:
        sp = latest_session(p["id"], sessions_dir=sdir)
        if sp is None:
            missing.append(p["id"])
            continue
        recs = load(sp)
        result = next((r for r in recs if r.get("event") == "result"), None)
        if result is None:
            missing.append(p["id"])
            continue
        results.append({
            "id": p["id"],
            "proved": result.get("proved", False),
            "steps": result.get("steps", 0),
            "seconds": result.get("seconds", 0),
            "tokens": result.get("total_tokens", 0),
            "prompt_tokens": result.get("prompt_tokens", 0),
            "completion_tokens": result.get("completion_tokens", 0),
            "cost_usd": result.get("cost_usd", 0.0),
            "session": str(sp),
            "trace": recs,
        })

    if not results:
        print(f"no recorded sessions for {problems_path} in {sdir}; {out_path} left unchanged", file=sys.stderr)
        return 1

    # keep original problem order
    order = {p["id"]: i for i, p in enumerate(problems)}
    results.sort(key=lambda r: order[r["id"]])

    solved = sum(1 for r in results if r["proved"])
    total_tokens = sum(r["tokens"] for r in results)
    total_cost = sum(r["cost_usd"] for r in results)
    models = sorted({x["model"] for r in results for x in r["trace"] if x.get("event") == "start" and x.get("model")})
    model = models[0] if len(models) == 1 else f"mixed: {', '.join(models)}" if models else "?"
    if len(models) > 1:
        print(f"warning: these sessions come from {len(models)} models ({', '.join(models)})", file=sys.stderr)
    report = {
        "score": solved,
        "total": len(problems),
        "attempted": len(results),
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_cost, 6),
        "model": model,
        "results": results,
    }
    _atomic_write_text(out_path, json.dumps(report, indent=2, ensure_ascii=False))

    by_tier: dict[str, dict] = {}
    res_by_id = {r["id"]: r for r in results}
    for p in problems:
        t = by_tier.setdefault(p.get("difficulty") or "?", {"proved": 0, "total": 0})
        t["total"] += 1
        r = res_by_id.get(p["id"])
        if r and r["proved"]:
            t["proved"] += 1
    print(f"score: {solved}/{len(problems)} (attempted {len(results)})")
    for tier, v in sorted(by_tier.items(), key=lambda kv: TIER.get(kv[0], 9)):
        print(f"  {tier:>7}: {v['proved']}/{v['total']}")
    print(f"tokens: {total_tokens}  cost: ${total_cost:.4f}")
    if missing:
        print(f"MISSING ({len(missing)}): {missing}")
    print(f"wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
