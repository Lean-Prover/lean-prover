#!/usr/bin/env python3
"""Merge a retry report into the main report.json, keeping the best result
per problem (proved wins over failed). Prints a summary of flips.

Usage: python3 benchmark/merge_reports.py [retry_report.json] [main report.json]
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path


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


def main() -> int:
    retry_path = Path(sys.argv[1] if len(sys.argv) > 1 else "report-retry.json")
    main_path = Path(sys.argv[2] if len(sys.argv) > 2 else "report.json")

    if not retry_path.exists():
        print(f"retry report not found: {retry_path}", file=sys.stderr)
        return 1
    if not main_path.exists():
        print(f"main report not found: {main_path}", file=sys.stderr)
        return 1

    main_report = json.loads(main_path.read_text(encoding="utf-8"))
    retry = json.loads(retry_path.read_text(encoding="utf-8"))

    by_id = {r["id"]: r for r in main_report["results"]}
    flips = []
    unchanged = 0
    for r in retry["results"]:
        prev = by_id.get(r["id"])
        if prev is None:
            continue
        if r["proved"] and not prev["proved"]:
            flips.append(r["id"])
            by_id[r["id"]] = r  # the proved attempt replaces the failed one
        elif not r["proved"] and not prev["proved"]:
            unchanged += 1

    # Rebuild the results in the original order with the merged entries.
    order = [x["id"] for x in main_report["results"]]
    main_report["results"] = [by_id[i] for i in order]

    solved = sum(1 for r in main_report["results"] if r["proved"])
    main_report["score"] = solved
    main_report["total"] = len(main_report["results"])
    main_report["total_tokens"] = sum(r.get("tokens", 0) for r in main_report["results"])
    main_report["total_cost_usd"] = round(
        sum(r.get("cost_usd", 0.0) for r in main_report["results"]), 6
    )

    _atomic_write_text(main_path, json.dumps(main_report, indent=2, ensure_ascii=False))
    print(f"merged {len(retry['results'])} retry results into {main_path}")
    print(f"new score: {solved}/{main_report['total']}")
    if flips:
        print(f"flips ({len(flips)}): {', '.join(flips)}")
    else:
        print("no new flips in this retry")
    if unchanged:
        print(f"still failing: {unchanged}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
