"""Compare native dataset and report utilities with the original Python scripts."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SETS = ROOT / "benchmark"
NATIVE = Path(os.environ.get("PROVER_BINARY", ROOT / "blood/target/prover")).resolve()
sys.path.insert(0, str(ROOT))


def native(work, *args):
    run = subprocess.run(
        [NATIVE, "bench", *args],
        cwd=work,
        text=True,
        capture_output=True,
        check=False,
        timeout=90,
    )
    assert not run.returncode and not run.stderr, (args, run.stderr[:500])


def compare_imports(work, dataset):
    from benchmark import import_standard

    source = work / dataset
    rows = json.loads((SETS / f"{dataset}.json").read_text())
    args = []
    if dataset.startswith("minif2f_"):
        kind, split = dataset.split("_")
        args = ["--split", split]
    elif dataset == "putnam":
        kind = dataset
    else:
        kind = "formalqual"
    for row in rows:
        name = row["source_name"]
        assert name and Path(name).name == name and name != ".."
        target = name
        if kind == "minif2f":
            file = source / "MiniF2F" / split.capitalize() / f"{name}.lean"
        elif kind == "putnam":
            file = source / "lean4/src" / f"{name}.lean"
        else:
            file = source / "FormalQualBench" / name / "Main.lean"
            target = "MainTheorem"
        assert not file.exists()
        file.parent.mkdir(parents=True, exist_ok=True)
        # These are round-trip cases built from the vendored statements.
        # Importing the upstream repositories would require network access.
        statement = row["statement"].replace(
            f"theorem prover_{target}", f"theorem {target}", 1
        )
        file.write_text("import Mathlib\n\n" + statement + "\n")
    output = source / "import.json"
    native(work, "import-standard", kind, "--src", source, "--dest", output, *args)
    if kind == "minif2f":
        expected = import_standard.import_minif2f(source, split)
    elif kind == "putnam":
        expected = import_standard.import_putnam(source)
    else:
        expected = import_standard.import_formalqual(source)
    result = json.loads(output.read_text())
    assert len(expected) == len(result) == len(rows)
    for ref, item in zip(expected, result, strict=True):
        assert item == ref, (dataset, ref["id"])
    return len(rows)


def compare_manifests(work):
    from benchmark import export_toml, gen_problems

    original = [
        {"id": i, "difficulty": d, "statement": s} for i, d, s in gen_problems.P
    ]
    output = work / "problems.json"
    native(work, "gen-problems", output)
    assert json.loads(output.read_text()) == original
    native(work, "export-toml", output, work / "problems", "--set", "reference")
    for row in original:
        path = work / "problems" / (row["id"] + ".toml")
        assert tomllib.loads(path.read_text()) == tomllib.loads(
            export_toml.problem_to_toml(row)
        )
    return len(original)


def compare_reports(work):
    from benchmark import make_report

    records = work / "sessions"
    os.environ["PROVER_SESSIONS_DIR"] = str(records)
    records.mkdir()
    cases = work / "cases.json"
    cases.write_text(json.dumps([{"id": "x'"}, {"id": "y"}, {"id": "z"}]))
    for i, name in enumerate(["x'", "y"]):
        path = records / ("20260101-000000-" + name.strip("'") + ".jsonl")
        path.write_text(
            "\n".join(
                map(
                    json.dumps,
                    [
                        {"event": "start", "problem_id": name, "model": "example"},
                        {
                            "event": "result",
                            "proved": not i,
                            "steps": 3,
                            "total_tokens": 25,
                            "cost_usd": 0.03,
                        },
                    ],
                )
            )
            + "\n"
        )
    ref, port = work / "ref.json", work / "port.json"
    with contextlib.redirect_stdout(io.StringIO()):
        assert make_report.main([str(cases), str(ref)]) == 0
    native(work, "make-report", cases, port)
    assert json.loads(ref.read_text()) == json.loads(port.read_text())
    retry = work / "retry.json"
    retry.write_text(
        json.dumps(
            {
                "results": [
                    {"id": "x'", "proved": False},
                    {"id": "y", "proved": True, "tokens": 30, "cost_usd": 0.05},
                ]
            }
        )
    )
    subprocess.run(
        [sys.executable, SETS / "merge_reports.py", retry, ref],
        stdout=subprocess.PIPE,
        cwd=work,
        check=True,
        timeout=10,
    )
    native(work, "merge-reports", retry, port)
    assert json.loads(ref.read_text()) == json.loads(port.read_text())


def main():
    if not __debug__:
        raise SystemExit("Enable assertions to run the benchmark comparison.")
    with tempfile.TemporaryDirectory(prefix="blood-benchmarks-") as folder:
        work = Path(folder)
        count = sum(
            compare_imports(work, name)
            for name in (
                "formalqual",
                "formalqual_test",
                "putnam",
                "minif2f_test",
                "minif2f_valid",
            )
        )
        originals = compare_manifests(work)
        compare_reports(work)
        print(
            f"{count} reconstructed imports, {originals} generated problems, TOML export, report recovery and retry merging match"
        )


if __name__ == "__main__":
    main()
