"""Build a separate Blood consumer and check the public API across processes."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path

from cli_test import CliTest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BINARY = ROOT / "target/sdk-check"


def build():
    with tempfile.TemporaryDirectory(prefix="blood-public-api-") as folder:
        base = Path(folder)
        library = base / "prover"
        library.mkdir()
        example = base / "consumer"
        example.mkdir()
        for file in ROOT.glob("*.blood"):
            if file.name != "package.blood":
                shutil.copyfile(file, library / file.name)
        # Blood keeps the compiler pin on the workspace root when a
        # standalone package becomes a workspace member.
        original = (ROOT / "package.blood").read_text()
        pin = re.search(r'(?m)^\s*(toolchain: "[^"]+")$', original)
        assert pin
        (library / "package.blood").write_text(original.replace(pin[1], ""))
        (base / "workspace.blood").write_text(
            'Workspace { members: ["consumer", "prover"], ' + pin[1] + " }\n"
        )
        (example / "package.blood").write_text(
            """Package {
    name: "consumer"
    version: "0.1.0"
    entry: "consumer.main"
    deps: [Dep {
        name: "prover"
        source: .Path { path: "../prover" }
        caps: [.Clock, .Env, .Fs, .Net, .Process, .Scheduler, .Stdio, .Tty]
    }]
}
"""
        )
        shutil.copyfile(HERE / "sdk_consumer.blood.in", example / "main.blood")
        BINARY.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                os.environ.get("BLOOD", "blood"),
                "build",
                "consumer.main",
                "--release",
                "-o",
                BINARY,
            ],
            cwd=example,
            check=True,
            timeout=600,
        )


def verify_lsp(path):
    connections = defaultdict(list)
    for line in path.read_text().splitlines():
        record = json.loads(line)
        connections[record.pop("pid")].append(record)
    # One-shot, persistent, reset, rebuild, in-flight replacement, toolchain change.
    assert len(connections) == 6, connections.keys()
    for i, frames in enumerate(connections.values()):
        methods = [frame["method"] for frame in frames]
        assert methods[:3] == ["initialize", "initialized", "textDocument/didOpen"]
        assert methods[-3:] == ["textDocument/didClose", "shutdown", "exit"]
        requests = [frame["id"] for frame in frames if "id" in frame]
        assert requests == list(range(1, len(requests) + 1))
        changes = [
            frame["params"]
            for frame in frames
            if frame["method"] == "textDocument/didChange"
        ]
        if i == 1:
            assert [c["textDocument"]["version"] for c in changes] == [2, 3]
            assert [c["contentChanges"][0]["text"] for c in changes] == [
                "𝔸bα\r\nnext",
                "𝔸bλ\r\ntest",
            ]
        else:
            assert not changes


def verify_consumer(case):
    original = "theorem t : True := by sorry\n"
    case.file.write_text(original)
    (case.cwd / "Finished.lean").write_text("theorem t : True := by trivial\n")
    project = case.cwd / "project"
    project.mkdir()
    writable = project / "Writable.lean"
    writable.write_text(original)
    log = case.cwd / "trace-lsp"
    log.touch()
    result = subprocess.run(
        [BINARY],
        cwd=case.cwd,
        env=case.env,
        check=False,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert not result.returncode and not result.stderr, (
        result.returncode,
        result.stderr,
    )
    assert "fixture-key" not in result.stdout
    answers = iter(map(json.loads, result.stdout.splitlines()))
    catalog = next(answers)
    names = {item["name"] for item in catalog["tools"]}
    assert len(names) == 22 and catalog["schema_version"] == "1"
    for wire in ("openai", "responses", "anthropic"):
        tools = next(answers)
        if wire == "openai":
            tools = [t["function"] for t in tools]
        assert {t["name"] for t in tools} == names
        key = "input_schema" if wire == "anthropic" else "parameters"
        assert [t[key] for t in tools] == [t["inputSchema"] for t in catalog["tools"]]

    def reply(tool, *, error="", request_id=""):
        row = next(answers)
        assert row["tool"] == tool and row["schema_version"] == "1", row
        assert row["id"] and row["elapsed_ms"] >= 0
        if request_id:
            assert row["id"] == request_id
        assert row["ok"] == (not error), row
        if error:
            assert error in row["error"], row
        return row["result"]

    assert len(reply("problems", request_id="catalog-λ")["problems"]) == 28
    reply("problems", error="unexpected argument")
    reply("problems", error="expected a JSON object")
    cancelled = reply("prove_theorem", error="cancelled", request_id="cancelled-λ")
    assert cancelled["outcome"] == "cancelled" and next(answers)["model_calls"] == 0
    stopped = reply("prove_theorem", error="cancelled", request_id="in-flight")
    assert stopped["outcome"] == "cancelled" and next(answers) is True
    assert (case.cwd / "mcp-busy").exists() and (case.cwd / "mcp-go").exists()
    checked = reply("check_file")
    assert checked["ok"] and checked["replayed"]
    patch = reply("fill_gaps")
    assert patch["whole_file_verified"] and not patch["written"]
    reply("fill_gaps", error="write")
    proof = reply("prove_theorem", request_id="proof-λ")
    assert proof["proved"] and proof["model_calls"] == 1 and proof["tokens"] == 10
    usage = next(answers)
    assert usage["model_calls"] == 1 and usage["tokens"] == 10
    assert (case.cwd / ".prover/sessions" / (proof["session"] + ".jsonl")).is_file()
    assert next(answers) == case.file.name
    assert next(answers) == hashlib.sha256(original.encode()).hexdigest()
    assert next(answers) == original
    assert reply("diagnostics")["compiled"]
    reviewed = reply("review_patch")
    assert reviewed["ok"] and not reviewed["written"]

    def inspected(version):
        result = reply("inspect_position")
        assert result["document_version"] == version
        assert result["diagnostic_count"] == 2
        return result

    assert inspected(1)["position"] == {"line": 0, "character": 2}
    assert inspected(1)["result"] == "0"
    assert inspected(2)["result"]["contents"] == "⊢ A"
    assert inspected(2)["result"]["contents"] == "⊢ A"
    assert inspected(2)["action"] == "actions"
    assert next(answers) == "ℕbα\r\nnext"
    assert next(answers) == "rejected stale edit"
    assert next(answers) == "Tbα\r\nnext"
    assert inspected(3)["result"] == {"before": "0", "after": "1"}
    reply("inspect_position", error="surrogate pair")
    reply("inspect_position", error="same snapshot")
    inspected(1)
    inspected(1)
    reply("inspect_position", error="environment changed")
    inspected(1)
    inspected(1)
    assert next(answers) == next(answers) == original
    reply("inspect_position", error="source changed")
    assert next(answers) == "rejected changed file"
    assert next(answers) == "rejected non-lean"
    reply("check_file", error="outside workspace")
    reply("fill_gaps", error="permission required")
    unavailable = reply("fill_gaps")
    assert not unavailable["written"] and not unavailable["whole_file_verified"]
    assert unavailable["check"]["verdict"] == "unverified"
    assert unavailable["check"]["checkers"][0]["status"] == "unavailable"
    saved = reply("fill_gaps")
    assert saved["written"] and saved["whole_file_verified"]
    assert writable.read_text() == saved["source"] != original
    reply("fill_gaps", error="source changed")
    assert list(answers) == []
    assert case.file.read_text() == "external change\n"
    verify_lsp(log)
    assert not list(case.cwd.rglob("run-*"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--build-only", action="store_true")
    group.add_argument("--run-only", action="store_true")
    options = parser.parse_args()
    if not __debug__:
        raise SystemExit("Enable Python assertions for this test.")
    if not options.run_only:
        build()
    if not options.build_only:
        case = CliTest()
        case.setUp()
        try:
            verify_consumer(case)
        finally:
            case.doCleanups()
        print(
            "Blood SDK consumer passed tool, proof, session and language-server checks"
        )


if __name__ == "__main__":
    main()
