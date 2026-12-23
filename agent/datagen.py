"""SFT/RL data generation from Lean-verified corpus (agent/datagen).

Every assumption is explicit: this module produces the *expert* half of expert
iteration and of any later fine-tune — (statement, tactic) pairs where the
tactic is exactly what Lean itself accepted. No model involvement, no
internet, no secrets.

Data sources (merged, deduped by id):
- `corpus/lean_proved.jsonl` — 103+ entries from the baseline + synthesized
  templates + auto-growth during proving.
- JSON reports under `benchmark/` (`--report PATH` may be repeated).

Output: `benchmark/train_sft.jsonl` with one JSON per line:
```
{"id", "source", "statement", "tactic", "fidelity"}
```
`fidelity` is the "replay category": `native` for hammer/search files (the
tactic is the chain itself — up to verifier), `templated` for mathlib-style
templates, `auto` for loop-grown entries. The `tactic` column is always
exactly the one verified during corpus construction — we never fabricate or
guess a proof.

Intended use (documented, not enforced): keypoints for supervised
fine-tune on any OpenAI-compatible chat model; instructions say "prove
the Lean theorem below; reply with only the tactic body".
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import textwrap
from pathlib import Path

FIDELITY_SYSTEM = (
    "You are a Lean 4 proof assistant. You are given a theorem statement in "
    "Lean 4 in mathlib. Reply with a single ```lean code block containing only "
    "the tactic body that proves it. No prose."
)


def _statement_prefix(statement: str) -> str:
    """Statement without its proof body: cut at the LAST ``:=`` (the one that
    opens the proof), so multi-declaration/scaffolded statements keep their
    full declaration. A plain ``.split(':=')[0]`` truncates at the first ``:=``.
    """
    s = statement.strip()
    decl = list(re.finditer(r"(?m)^\s*(?:theorem|lemma|example)\b", s))
    start = decl[-1].start() if decl else 0
    m = re.search(r":=\s*by\b", s[start:])
    if m:
        return s[: start + m.start()].strip()
    return s.rsplit(":=", 1)[0].strip() if ":=" in s else s


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _tactic_from_statement(statement: str) -> str:
    m = list(re.finditer(r":=\s*by\b", statement))
    if not m:
        return ""
    body = statement[m[-1].end():].strip()
    return "" if not body or body == "sorry" else body


def _entry_from_report(path: Path, fid: str) -> list[dict]:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    tactic = report.get("tactic", "prover_finish")
    if tactic == "prover_search":
        tactic = f"prover_search {report.get('search_depth', 3)}"
        budget = report.get("search_budget") or 1000
        if budget != 1000:
            # Budget rides as a file-level option, not a tactic arg.
            tactic = f"set_option prover_search.budget {budget}\n{tactic}"
    return [
        {"id": s.get("id", f"{path.stem}_{i}"),
         "source": path.name,
         "statement": _statement_prefix(s["statement"]),
         "tactic": s.get("tactic") or tactic,
         "fidelity": fid}
        for i, s in enumerate(report.get("solved_ids", []))
    ]


def _theorem_key(statement: str) -> str:
    """Last declaration up to its proof, whitespace-normalised (ignores scaffolds and `open` lines)."""
    s = _statement_prefix(statement)
    decl = list(re.finditer(r"(?m)^\s*(?:theorem|lemma|example)\b", s))
    return " ".join(s[decl[-1].start():].split()) if decl else " ".join(s.split())


def held_out_keys() -> set[str]:
    """Theorems of the evaluation sets: never training data."""
    root = Path(__file__).resolve().parent.parent / "benchmark"
    return {_theorem_key(p["statement"]) for pat in ("minif2f*.json", "putnam.json", "formalqual*.json")
            for f in root.glob(pat) for p in json.loads(f.read_text(encoding="utf-8"))}


def gather(corpus_path: Path, reports: list[Path], held_out: frozenset | set = frozenset()) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []

    def add(entry: dict) -> None:
        if held_out and _theorem_key(entry["statement"]) in held_out:
            return
        if entry["statement"] and entry["tactic"].strip() and entry["id"] not in seen:
            seen.add(entry["id"])
            out.append(entry)

    for e in _read_jsonl(corpus_path):
        stmt = str(e.get("statement", ""))
        tactic = textwrap.dedent(str(e.get("tactic") or "").strip("\n")).rstrip() or _tactic_from_statement(stmt)
        diff = str(e.get("difficulty", ""))
        add({
            "id": str(e.get("id", "?")),
            "source": "corpus",
            "statement": _statement_prefix(stmt) if stmt else "",
            "tactic": tactic,
            "fidelity": "auto" if diff == "auto" else "templated",
        })
    for p in reports:
        for e in _entry_from_report(p, "native"):
            add(e)
    return out


def _format_tactic_block(tactic: str) -> str:
    indented = "\n".join(
        f"  {ln}" if ln.strip() else ""
        for ln in tactic.splitlines()
    )
    return f"```lean\n{indented}\n```"


def write_sft(entries: list[dict], out: Path) -> int:
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(out.parent), prefix=f".{out.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            for e in entries:
                json.dump(
                    {
                        "id": e["id"],
                        "system": FIDELITY_SYSTEM,
                        "instruction": e["statement"],
                        "output": _format_tactic_block(e["tactic"]),
                        "source": e["source"],
                        "fidelity": e["fidelity"],
                    }, f, ensure_ascii=False)
                f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, out)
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
    return len(entries)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--corpus", default="corpus/lean_proved.jsonl")
    ap.add_argument("--report", action="append", default=[],
                    help="JSON report (repeatable); default: all committed "
                         "baseline reports under benchmark/")
    ap.add_argument("--out", default="benchmark/train_sft.jsonl")
    args = ap.parse_args(argv)

    from .prover_loop import _resolve_lean_dir

    corpus_arg = Path(args.corpus)
    corpus = corpus_arg if (corpus_arg.is_absolute() or corpus_arg.exists()) else _resolve_lean_dir().parent / corpus_arg
    reports = [Path(r) for r in args.report]
    if not reports:
        default_dir = Path("benchmark")
        if default_dir.exists():
            # Default is the repo's own worked baselines. miniF2F runs are a
            # hold-out evaluation benchmark, so they stay out of the SFT set
            # unless explicitly passed via --report.
            reports = sorted(
                p for pat in ("lean_baseline*.json", "automation_baseline.json") for p in default_dir.glob(pat)
                if "minif2f" not in p.name
            )
    entries = gather(corpus, reports, set() if args.report else held_out_keys())
    if not entries:
        print("no entries gathered (missing corpus + reports?)", file=sys.stderr)
        return 1
    n = write_sft(entries, Path(args.out))
    fid = {e["fidelity"]: 0 for e in entries}
    for e in entries:
        fid[e["fidelity"]] += 1
    print(f"datagen: {n} entries → {args.out}  "
          + ", ".join(f"{k}={v}" for k, v in sorted(fid.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
