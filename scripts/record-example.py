"""Capture the public demonstration from a fresh native check and real Lean steps."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "scripts"))

from proofkit import Engine, EngineError, digest
from proofkit.trace import choose_proof, proof_tree
from public_recording import recording_lock


def record(binary: str) -> dict:
    tools = [tool for tool in ("lean", "lake", "leanchecker", binary) if not shutil.which(tool)]
    if tools:
        raise EngineError("Missing required executables on PATH. " + ", ".join(tools))
    shared = ROOT / "shared"
    source = (shared / "swap-and.lean").read_text()
    specification = source.replace("· exact h.left", "· sorry")
    if specification == source:
        raise EngineError("Review the public example before editing its specification.")
    with tempfile.TemporaryDirectory(prefix="ProofLab-") as temp:
        root = Path(temp).resolve()
        pin = (ROOT / "lean/lean-toolchain").read_text()
        (root / "lean-toolchain").write_text(pin)
        version = subprocess.run(
            ["lean", "--version"], cwd=root, timeout=30, capture_output=True,
            text=True, check=True,
        ).stdout
        expected = pin.strip().split(":v")[-1]
        if f"version {expected}," not in version and f"version {expected})" not in version:
            raise EngineError(f"The recording requires the pinned Lean {expected} toolchain.")
        (root / "lakefile.toml").write_text('name = "ProofLab"\n')
        (root / "Basics.lean").write_text(specification)
        engine = Engine(root, binary, trusted=True, timeout=180,
                        env={**os.environ, "PROVER_NO_SESSIONS": "1", "PROVER_CORPUS_GROW": "0"})
        report = engine.verify("Basics.lean", source, specification, revision=digest(source), standalone=True)
        if report["state"] != "verified":
            raise EngineError(report["reason"])
        result = choose_proof(engine.steps("Basics.lean", source), 5)
        if not result or result["name"].split(".")[-1] != "swap_and" or not result.get("finished"):
            raise EngineError("Lean did not return a complete swap_and trace.")
        tree = proof_tree(result, source)
        if tree["open"] or not tree["finished"] or tree["ambiguous"]:
            raise EngineError("Trace is missing final goals or is ambiguous.")
        rows = {step["line"]:step for step in tree["steps"]}
        if not all(line in rows and not rows[line]["errors"] for line in (5, 6, 7, 8)):
            raise EngineError("The recorded steps do not match the public source.")
        data = {"format":"lean-prover-recording/v1","status":"recorded","source":source,
                "specification":specification,"report":report,"pin":pin.strip(),"tree":tree}
        recording_lock(json.dumps(data), source, specification, pin.strip())
        return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prover", default="prover")
    parser.add_argument("--out", type=Path, default=ROOT / "shared/swap-and-record.json")
    args = parser.parse_args()
    try:
        data = record(args.prover)
    except (EngineError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Recording unavailable. {exc}",file=sys.stderr)
        return 1
    target = args.out
    with tempfile.NamedTemporaryFile(dir=target.parent, mode="w", delete=False) as out:
        json.dump(data,out,ensure_ascii=False,indent=2)
        out.write("\n")
    os.replace(out.name,target)
    print(f"Recorded {target}. Run scripts/sync-design.py to update the sites.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
