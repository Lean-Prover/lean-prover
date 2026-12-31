"""Compare local Mathlib caches and keyword retrieval on the frozen benchmark.

This test reads an existing Mathlib source tree. All indexes, simulated Lean
responses and simulated model requests stay inside a disposable CLI fixture.
"""

import json
import os
import sys
from pathlib import Path

from cli_test import CliTest

ROOT = Path(__file__).resolve().parents[2]


def recommend(case, statement):
    case.scripted(["trivial"], theorem=statement)
    events = case.of_type("retrieve")
    if not events:
        return []
    (event,) = events
    assert event["method"] == "keyword" and event["corpus"] == 0, event
    return event["lemmas"]


def stamp(path):
    info = path.stat()
    return info.st_ino, info.st_mtime_ns, info.st_size


def compare(case, source):
    from agent import lean, retrieval

    work = case.cwd / "lean"
    link = work / ".lake/packages/mathlib/Mathlib"
    link.parent.mkdir(parents=True)
    link.symlink_to(source, target_is_directory=True)
    case.env.update(PROVER_RETRIEVE="1", PROVER_CORPUS_GROW="0", PROVER_NO_SESSIONS="1")
    problems = json.loads((ROOT / "benchmark/problems.json").read_bytes())
    assert len(problems) == 108
    cache = work / "tmp/lemma_index.json"

    # Build the two indexes independently. Compare complete rows in order,
    # since retrieval breaks ties using the original source order.
    expected = retrieval.load_index(work)
    assert expected
    first = problems[0]["statement"]
    previous = stamp(cache)
    from_python = recommend(case, first)
    assert stamp(cache) == previous, "Blood rewrote the Python index"
    cache.unlink()
    assert recommend(case, first) == from_python
    built = json.loads(cache.read_bytes())
    meta = built.pop()["_meta"]
    assert len(built) == len(expected), (len(built), len(expected))
    for i, (actual, wanted) in enumerate(zip(built, expected, strict=True)):
        assert actual == wanted, (i, actual, wanted)
    del built
    previous = stamp(cache)
    assert retrieval.load_index(work) == expected
    assert stamp(cache) == previous, "Python rewrote the Blood index"
    print(
        f"{meta['count']} Mathlib files, {len(expected)} matching rows, "
        "both caches reusable",
        flush=True,
    )

    for number, problem in enumerate(problems, 1):
        statement = problem["statement"]
        hits = retrieval.search_lemmas(
            lean.split_signature(statement),
            lean_dir=work,
            index=expected,
            keyword_only=True,
        )
        wanted = [row["name"] for row in hits]
        actual = from_python if number == 1 else recommend(case, statement)
        assert actual == wanted, (problem["id"], actual, wanted)
        if number % 12 == 0:
            print(f"{number}/{len(problems)} keyword rankings match", flush=True)
    assert stamp(cache) == previous, "Repeated retrieval changed the index"


def main():
    if not __debug__:
        raise SystemExit("Use Python with assertions enabled.")
    lean = Path(os.getenv("PROVER_LEAN_DIR") or ROOT / "lean").resolve()
    source = lean / ".lake/packages/mathlib/Mathlib"
    if not source.is_dir():
        raise SystemExit(
            "Set PROVER_LEAN_DIR to a local Lake project with Mathlib sources."
        )
    sys.path.insert(0, str(ROOT))
    case = CliTest()
    try:
        case.setUp()
        compare(case, source)
    finally:
        case.doCleanups()


if __name__ == "__main__":
    main()
