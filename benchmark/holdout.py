"""Reproduce proof gaps from a pinned local checkout without importing the original module."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import re
import subprocess
import tempfile
from contextlib import chdir, redirect_stdout
from pathlib import Path

from agent import fill, leantool, research
from agent.cli.parser import _build_parser


def gap_source(data: bytes, pin: dict) -> str:
    """Only the declaration headers and their common context enter the evaluation."""
    if hashlib.sha256(data).hexdigest() != pin["source_sha256"]:
        raise ValueError("benchmark source changed")
    lines = data.decode().splitlines(keepends=True)
    end = pin["header_through"]
    if not 0 <= end < len(lines) or not pin["declarations"]:
        raise ValueError("missing evaluation statements")
    parts = lines[:end]
    for decl in pin["declarations"]:
        start, last = decl["start"], decl["end"]
        if not end < start <= last <= len(lines):
            raise ValueError("invalid declaration range")
        header, sep, _ = "".join(lines[start - 1:last]).partition(":=")
        if not sep or not header.startswith("theorem " + decl["name"] + " "):
            raise ValueError("declaration does not match the pinned header")
        parts.append(header + ":= by sorry\n\n")
        end = last
    return "".join(parts)


def validate(row, report, declarations):
    evaluation = report["evaluation"]
    if report["model_calls"] or any(evaluation[k] is not False for k in ("retrieval", "reuse_proofs", "corpus_growth")):
        raise ValueError("holdout isolation check failed")
    audit = row.get("check", {})
    if not (report["complete"] and audit.get("replayed") and audit.get("ok")):
        return "unresolved"
    expected = [d["name"] for d in declarations]
    actual = [d["name"].split(".")[-1] for d in audit["theorems"]]
    proofs = row.get("candidate", {}).get("gaps", [])
    if actual != expected or len(proofs) != len(expected) or any(g["status"] != "filled" for g in proofs):
        raise ValueError("replay did not cover the selected declarations")
    return "verified"


def run(root, pin, seconds):
    if seconds < 1:
        raise ValueError("expected positive seconds")
    if (root / "lean-toolchain").read_text().strip() != pin["toolchain"]:
        raise ValueError("toolchain changed")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=15).strip()
    if revision != pin["revision"]:
        raise ValueError("different project revision")
    if not re.fullmatch(r"\w+(?:\.\w+)*", pin["module"]):
        raise ValueError("invalid module name")
    path = root.joinpath(*pin["module"].split(".")).with_suffix(".lean")
    if path.resolve(strict=True) != path:
        raise ValueError("expected a regular project source")
    original = path.read_bytes()
    text = gap_source(original, pin)
    base = root / ".lake/prover"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as folder, chdir(folder):
        source = Path("Holdout.lean").resolve()
        source.write_bytes(text.encode())
        project = leantool.open_project(source)
        setup = leantool.file_setup(project, source)
        with project.workdir() as work:
            modules = leantool.call(project, {"command": "names", "file": str(source),
                                    "options": setup["options"]}, work, 300)["modules"]
        if pin["module"] in modules:
            raise ValueError("evaluation imports its original module")
        sha = hashlib.sha256(text.encode()).hexdigest()
        task = {"id": pin["module"], "path": source.name, "path_sha256": sha, "split": "evaluation"}
        Path("tasks.json").write_text(json.dumps({"tasks": [task]}))
        args = _build_parser().parse_args(["project", "tasks.json", "--fill", "--max-model-calls", "0",
                                           "--seconds", str(seconds), "--no-model", "--offline"])
        with redirect_stdout(io.StringIO()):
            research.command(args)
        report = json.loads(Path("prover-project.json").read_bytes())
        row = report["tasks"][0]
        if row["status"] == "error":
            raise ValueError(row["error"])
        if path.read_bytes() != original or source.read_bytes() != text.encode():
            raise ValueError("holdout isolation check failed")
        audit = row.get("check", {})
        status = validate(row, report, pin["declarations"])
        environment = {"os": platform.system(), "machine": platform.machine(), "cpu_count": os.cpu_count(),
                       "lean_num_threads": os.getenv("LEAN_NUM_THREADS"), "python": platform.python_version()}
        return {"status": status, "environment": environment, "tactics": fill.HAMMERS,
                "gap_sha256": sha,
                "original_module_imported": False, "imports_checked": len(modules), "model_calls": 0,
                "wall_seconds": report["wall_seconds"], "evaluation": report["evaluation"],
                "replayed": audit.get("replayed"), "theorems": audit.get("theorems", []),
                "findings": audit.get("findings", []), "termination": report.get("termination"),
                "proofs": [{k: g[k] for k in ("line", "declaration", "status", "proof", "attempts") if k in g}
                           for g in row.get("candidate", {}).get("gaps", [])]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="trusted, built checkout of the pinned project")
    parser.add_argument("--pin", type=Path, default=Path(__file__).with_name("projects") / "batteries.json")
    parser.add_argument("--seconds", type=int, default=600)
    args = parser.parse_args()
    os.environ.update(PROVER_NO_MODEL="1", PROVER_OFFLINE="1", PROVER_CORPUS_GROW="0", PROVER_RETRIEVE="0")
    pin = {}
    try:
        pin = json.loads(args.pin.read_bytes())
        result = run(args.root.resolve(strict=True), pin, args.seconds)
    except (leantool.LeanToolError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        result = {"status": "setup_failed", "error": str(exc)}
    print(json.dumps({"pin": pin, **result}, indent=2, ensure_ascii=False))
    return {"verified": 0, "unresolved": 1, "setup_failed": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
