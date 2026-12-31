"""Compare two separately runnable CLIs on deterministic offline requests."""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BLOOD = Path(__file__).resolve().parents[1]
NATIVE = Path(os.environ.get("PROVER_BINARY", BLOOD / "target/prover")).resolve()


def schema_contract(payload):
    tools = {item["name"]: item for item in payload["tools"]}
    assert len(tools) == len(payload["tools"])
    return payload["schema_version"], tools


def compare(workspace):
    python = shutil.which(os.environ.get("PROVER_PYTHON_CLI", "prover"))
    if not python or Path(python).samefile(NATIVE):
        raise SystemExit(
            "Set PROVER_PYTHON_CLI to the Python package's prover executable."
        )
    python = Path(python).absolute()
    env = dict(
        os.environ,
        HOME=str(workspace),
        PROVER_CONFIG_DIR=str(workspace / ".prover"),
        PROVER_ROOT=str(BLOOD.parent),
        PROVER_LEAN_DIR=str(BLOOD.parent / "lean"),
        PROVER_NO_MODEL="1",
        PROVER_OFFLINE="1",
        PROVER_NO_SESSIONS="1",
        COLUMNS="240",
    )

    def run(exe, *args):
        return subprocess.run(
            [exe, *args],
            env=env,
            cwd=workspace,
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            timeout=30,
        ).stdout

    def json_result(exe, *args):
        return json.loads(run(exe, *args))

    assert run(NATIVE, "version") == run(python, "version")
    commands = set(re.search(r"\{([a-z,-]+)\}", run(python, "--help"))[1].split(","))
    root_help = run(NATIVE, "--help")
    native = set(re.findall(r"^  ([a-z][a-z-]*) ", root_help, re.MULTILINE))
    # The native workspace is the default. Still check all legacy alias options below.
    assert "tui" not in native and "prover --browse" in root_help
    native.add("tui")
    # The pinned installer and integrated proof check ship only in Blood.
    # Keep the comparison exact for the reference CLI and for this addition.
    assert native == commands | {"setup"}, (commands | {"setup"}) ^ native
    setup_help = run(NATIVE, "setup", "--help")
    assert setup_help.startswith("Usage: prover setup")
    assert set(re.findall(r"^  --([a-z0-9-]+)", setup_help, re.MULTILINE)) == {
        "install-lean",
        "archive",
        "offline",
        "local",
        "live",
        "provider",
        "model",
        "max-steps",
        "timeout",
        "save-certificate",
        "json",
    }
    flags_checked = 0
    aliases = set()
    for name in sorted(commands):
        native_help = run(NATIVE, name, "--help")
        assert native_help.startswith(f"Usage: prover {name}")
        expected = set()
        # Match option definitions only. Some descriptions name other flags.
        subcommands = (
            ["train", "suggest", "serve"] if name == "tactic-ranker" else [None]
        )
        for part in subcommands:
            args = [name, part] if part else [name]
            page = run(python, *args, "--help")
            for line in page.splitlines():
                match = re.match(
                    r"^  (?:(-[A-Za-z])(?: [^,]+)?, )?--([a-z0-9-]+)", line
                )
                if not match or match[2] == "help":
                    continue
                expected.add(match[2])
                label = line[match.end() :].split("  ", 1)[0].strip()
                values = ["example"] * len(label.split())
                # Place help last so the native parser consumes the flag before
                # returning, without dispatching commands that could have effects.
                for option in filter(None, (match[1], "--" + match[2])):
                    if option == match[1]:
                        aliases.add((name, option))
                    assert run(NATIVE, *args, option, *values, "--help") == native_help
                invalid = ["--" + match[2] + ("" if values else "=unexpected")]
                denied = subprocess.run(
                    [NATIVE, *args, *invalid, "--help"],
                    check=False,
                    cwd=workspace,
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                assert denied.returncode == 2, (name, invalid, denied.stdout[:120])
        present = set(re.findall(r"^  --([a-z0-9-]+)", native_help, re.MULTILINE))
        assert expected <= present, (name, expected - present)
        flags_checked += len(expected)
    print(
        f"{len(commands)} command names, {flags_checked} long options and {len(aliases)} short aliases checked"
    )

    original_registry = ast.parse((BLOOD.parent / "agent/commands.py").read_text())
    slash_commands = {
        ast.literal_eval(kw.value)
        for node in ast.walk(original_registry)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "SlashCommand"
        for kw in node.keywords
        if kw.arg == "name"
    }
    terminal = subprocess.run(
        [NATIVE, "tui", "--offline", "--no-model", "--no-record"],
        cwd=workspace,
        env=env,
        check=True,
        input="/help\n/quit\n",
        text=True,
        capture_output=True,
        timeout=10,
    )
    advertised = set(re.findall(r"/([a-z]+)\b", terminal.stdout))
    assert slash_commands and slash_commands <= advertised, slash_commands - advertised
    print(f"{len(slash_commands)} terminal command names match")

    tools = schema_contract(json_result(python, "capabilities", "--json"))
    version, actual = schema_contract(json_result(NATIVE, "capabilities", "--json"))
    assert tools[0] == version and list(tools[1]) == list(actual)
    for name, expected in tools[1].items():
        assert expected == actual[name], (name, expected, actual[name])
    print(f"{len(actual)} tool schemas, defaults, constraints and effects match")
    for dialect in ("openai-tools", "anthropic-tools", "responses-tools"):
        py, blood = [json_result(exe, "connect", dialect) for exe in (python, NATIVE)]
        assert py == blood, dialect
    assert run(python, "connect", "instructions") == run(
        NATIVE, "connect", "instructions"
    )
    print("All three model tool exports and client instructions match")

    for project, flags in (("demo", ["--demo"]), ("pinned", [])):
        trees = []
        for exe, suffix in ((python, "py"), (NATIVE, "native")):
            target = workspace / f"{project}-{suffix}"
            run(exe, "init", "--dir", target, *flags)
            trees.append(
                {
                    path.relative_to(target): path.read_bytes()
                    for path in target.rglob("*")
                    if path.is_file()
                }
            )
        assert trees[0] and trees[0] == trees[1], project
    print("Both project templates match file for file")
    manifest = workspace / "plan.json"
    # Use a forward reference and an independent task to exercise ready-queue
    # order when only one worker or a limited model budget is available.
    manifest.write_text(
        json.dumps(
            [
                {
                    "id": "next",
                    "statement": "theorem done : True",
                    "depends_on": ["α𝔸"],
                    "split": "evaluation",
                },
                {"id": "solo", "statement": "theorem single : 2 = 2"},
                {
                    "id": "α𝔸",
                    "statement": "theorem pair : True ∧ True",
                    "hint": 'try "simp"\nλ',
                },
            ]
        )
    )
    for args in [("demo-native/Demo",), ("plan.json",), ("plan.json", "--decompose")]:
        reference, actual = [
            json_result(exe, "project", *args, "--plan") for exe in (python, NATIVE)
        ]
        for plan in (reference, actual):
            assert plan.pop("wall_seconds") >= 0
        assert reference == actual, args
    assert not (workspace / "prover-project.json").exists()
    print("Demo and Unicode project plans, dependencies and task revisions match")
    original = json_result(python, "providers", "--json")["providers"]
    current = json_result(NATIVE, "providers", "--json")["providers"]
    assert current[: len(original)] == original
    assert all(entry["kind"] == "cli" for entry in current[len(original) :])
    print(f"{len(original)} built-in provider names, API kinds and origins match")
    for difficulty in ("trivial", "easy", "medium", "hard"):
        args = ("call", "problems", json.dumps({"difficulty": difficulty}))
        py, blood = (json_result(exe, *args) for exe in (python, NATIVE))
        assert py["ok"] and blood["ok"] and py["result"] == blood["result"]
    print("All four benchmark tiers match")

    # Keep the comparison reproducible on a clean checkout with no user corpus.
    corpus = workspace / "examples.jsonl"
    templates = json.loads((BLOOD / "templates.json").read_text())
    corpus.write_text(
        "".join(
            json.dumps(dict(row, tactic="prover_finish")) + "\n" for row in templates
        )
    )
    exports = []
    for exe, label in ((python, "python"), (NATIVE, "blood")):
        target = workspace / f"{label}.jsonl"
        run(exe, "datagen", "--corpus", corpus, "--out", target)
        exports.append([json.loads(line) for line in target.read_text().splitlines()])
    assert len(exports[0]) == len(templates) and exports[0] == exports[1]
    print(f"{len(templates)} offline training examples match")

    interpreter = python.with_name("python")
    reference = os.environ.get("PROVER_REFERENCE_PYTHON") or (
        str(interpreter) if interpreter.is_file() else sys.executable
    )
    for script, expected in [
        ("benchmark_compare.py", "reconstructed imports"),
        ("lemma_compare.py", "lemma rankings"),
    ]:
        comparison = subprocess.run(
            [reference, BLOOD / "tests" / script],
            env=dict(env, PROVER_BINARY=str(NATIVE)),
            text=True,
            capture_output=True,
            cwd=workspace,
            check=False,
            timeout=150,
        )
        assert not comparison.returncode, comparison.stderr[-900:]
        assert expected in comparison.stdout
        print(comparison.stdout.strip())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        compare(Path(temp))
