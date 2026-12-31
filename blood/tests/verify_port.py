"""Run the complete offline release checks repeatedly against the same artifacts."""

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "target"
BINARY = TARGET / "prover"
BUNDLE = f"lean-prover-blood-{platform.system()}-{platform.machine()}"
ARCHIVE = TARGET / f"{BUNDLE}.tar.gz"
SOURCE = "lean-prover-blood-source"
PASSES = 19
CHECKS = 20


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def source_files():
    return sorted(
        [
            *ROOT.glob("*.blood"),
            *ROOT.glob("*.py"),
            *(file for file in (ROOT / "tests").iterdir() if file.is_file()),
            ROOT / "Makefile",
            ROOT / "README.md",
            ROOT / "templates.json",
            ROOT / "bundle.sh",
            ROOT / ".gitignore",
        ]
    )


def artifacts():
    files = source_files()
    manifest = {str(file.relative_to(ROOT)): digest(file) for file in files}
    return {
        "executable": digest(BINARY),
        "typescript_stdio": digest(ROOT.parent / "clients/typescript/dist/stdio.js"),
        "archive": digest(ARCHIVE),
        "source_archive": digest(ARCHIVE.with_name(f"{SOURCE}.tar.gz")),
        "source_and_tests": hashlib.sha256(
            json.dumps(manifest, sort_keys=True).encode()
        ).hexdigest(),
    }


def run(*command, cwd=ROOT, env, data="", clean=False):
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        input=data,
        check=False,
        text=True,
        capture_output=True,
        timeout=300,
    )
    if result.returncode or (clean and result.stderr):
        raise RuntimeError(
            f"{command[0]} exited {result.returncode}\n{result.stdout[-1800:]}\n{result.stderr[-3000:]}"
        )
    return result


def check_sources(resources):
    expected = {Path(k): v for k, v in resources.items() if k != "bin/prover"}
    for file in source_files():
        expected[Path("blood") / file.relative_to(ROOT)] = digest(file)
    seen = set()
    with tarfile.open(ARCHIVE.with_name(f"{SOURCE}.tar.gz")) as archive:
        for item in archive:
            path = Path(item.name)
            assert (
                path.parts[0] == SOURCE and ".." not in path.parts and path not in seen
            )
            seen.add(path)
            assert item.isfile() or item.isdir()
            if item.isdir():
                continue
            file = path.relative_to(SOURCE)
            data = archive.extractfile(item).read()
            if file == Path("BUILD.md"):
                assert b"make -C blood" in data
                continue
            assert hashlib.sha256(data).hexdigest() == expected.pop(file), file
            # bundle.sh installs the executable test fixture separately.
            # The adapter library has a module of the same name.
            if file.suffix == ".sh" or file == Path("blood/tests/toolchain.py"):
                assert item.mode == 0o755, file
            elif file.parts[:2] == ("agent", "proofkit"):
                assert item.mode == 0o644, file
    assert Path(SOURCE) / "BUILD.md" in seen
    assert not expected, list(expected)


def unpack(directory):
    with tarfile.open(ARCHIVE) as archive:
        names = set()
        for item in archive.getmembers():
            path = Path(item.name)
            assert (
                path.parts[0] == BUNDLE and ".." not in path.parts and path not in names
            )
            assert item.isfile() or item.isdir()
            assert not {".lake", ".prover", "__pycache__", ".git"}.intersection(
                path.parts
            )
            names.add(path)
        archive.extractall(directory, filter="data")
    bundle = directory / BUNDLE
    binary = bundle / "bin/prover"
    assert digest(binary) == digest(BINARY)
    header, *rows = (bundle / "BLOOD-RELEASE").read_text().splitlines()
    assert header == "lean-prover-blood 0.1.0"
    indexed = {p: h for h, p in (line.split("  ", 1) for line in rows)}
    assert len(indexed) == len(rows)
    actual = {
        str(p.relative_to(bundle)): digest(p)
        for p in bundle.rglob("*")
        if p.is_file() and p.name != "BLOOD-RELEASE"
    }
    assert indexed == actual
    check_sources(actual)
    for source in bundle.rglob("*"):
        if not source.is_file() or source == binary or source.name == "BLOOD-RELEASE":
            continue
        relative = source.relative_to(bundle)
        if relative.parts[0] == "notices":
            assert source.stat().st_size > 0
        else:
            assert digest(source) == digest(ROOT.parent / relative), relative
    return bundle


def portable_checks(temp, iteration):
    """Use just the extracted files with a clean home and no project overrides."""
    bundle = unpack(temp)
    binary = bundle / "bin/prover"
    work = temp / f"project {iteration} λ"
    work.mkdir()
    env = {
        "HOME": str(work),
        "PATH": os.environ["PATH"],
        "LANG": "C.UTF-8",
        "PROVER_OFFLINE": "1",
        "PROVER_NO_MODEL": "1",
        "PROVER_NO_SESSIONS": "1",
    }
    passed = {"Bundle contents and source files": True}

    def command(*args, data="", environment=env):
        return run(
            binary, *args, cwd=work, env=environment, data=data, clean=True
        ).stdout

    def payload(*args, data=""):
        return json.loads(command(*args, data=data))

    bare = dict(env, PATH=str(temp / "empty-path"))
    pin = digest(bundle / "BLOOD-RELEASE")
    command("update", "--from", bundle, "--sha256", pin, "--install", environment=bare)
    installed = work / ".local/bin/prover"
    assert installed.is_symlink() and digest(installed) == digest(binary)
    assert run(installed, "version", cwd=work, env=bare, clean=True).stdout == command(
        "version", environment=bare
    )
    installed_response = json.loads(
        run(installed, "call", "problems", "{}", cwd=work, env=bare, clean=True).stdout
    )
    # Request IDs and wall-clock measurements vary between processes.
    assert installed_response["ok"] is True
    assert installed_response["result"] == payload("call", "problems", "{}")["result"]
    version = command("version", environment=bare).strip()
    assert version == "lean-prover 0.1.0"
    passed["Native startup with an empty executable search path"] = version

    command("init", "--demo", environment=bare)
    tasks = payload("project", "prover-demo/Demo", "--plan")["tasks"]
    assert len(tasks) == 2 and tasks[1]["depends_on"] == [tasks[0]["id"]]
    assert not (work / "prover-project.json").exists()
    passed["Demo dependency plan"] = len(tasks)
    command("init", "--dir", "pinned", environment=bare)
    for original in (bundle / "lean").rglob("*"):
        if original.is_file():
            assert digest(
                work / "pinned" / original.relative_to(bundle / "lean")
            ) == digest(original)
    passed["Pinned project initialization"] = (
        (work / "pinned/lean-toolchain").read_text().strip()
    )

    tools = payload("capabilities", "--json")["tools"]
    names = {row["name"] for row in tools}
    assert len(tools) == len(names) == 22
    assert all(row["inputSchema"]["additionalProperties"] is False for row in tools)
    passed["Tool catalog"] = len(tools)

    expected = json.loads((bundle / "benchmark/problems.json").read_text())
    problems = payload("call", "problems", "{}")["result"]["problems"]
    pins = {path.stem for path in (bundle / "benchmark/problems").glob("*.toml")}
    assert problems == expected and pins == {row["id"] for row in problems}
    passed["Frozen benchmark and pinned definitions"] = len(problems)

    providers = payload("providers", "--offline", "--json")["providers"]
    assert len({p["name"] for p in providers}) == len(providers)
    assert all(set(p) == {"name", "kind", "origin"} for p in providers)
    passed["Provider discovery without credentials"] = len(providers)

    mcp = payload("connect", "mcp", "--test", "--offline")
    assert mcp["ok"] and set(mcp["tools"]) == names
    passed["MCP handshake"] = mcp["protocol"]
    acp = payload("connect", "acp", "--test", "--offline")
    assert acp["ok"] and "prove" in acp["modes"]
    passed["ACP handshake"] = acp["protocol"]

    tag = f"λ-{iteration}"
    batch = (
        "invalid\n"
        + json.dumps({"type": "get_state", "id": tag}, ensure_ascii=False)
        + "\n"
    )
    bad, state = map(
        json.loads, command("rpc", "--offline", "--no-model", data=batch).splitlines()
    )
    assert not bad["success"] and state["success"] and state["id"] == tag
    assert state["state"]["sessions"] == []
    passed["RPC recovery and Unicode IDs"] = tag

    tier = ("trivial", "easy", "medium", "hard")[(iteration - 1) % 4]
    eligible = [row for row in problems if row["difficulty"] == tier]
    script = f'rows = tool("problems", {{"difficulty":"{tier}"}})["problems"]\n[row["id"] for row in rows]'
    output = payload("codemode", "--offline", "--no-model", data=script)
    assert output["ok"] and output["result"]["value"] == [row["id"] for row in eligible]
    passed["Code Mode comprehension"] = tier

    steps = [
        {"name": "problems", "arguments": {"difficulty": tier}},
        {
            "name": "problems",
            "arguments": {"difficulty": {"$ref": "0.problems.0.difficulty"}},
        },
    ]
    workflow = payload("call", "workflow", json.dumps({"steps": steps}))
    assert workflow["ok"] and [v["problems"] for v in workflow["result"]["value"]] == [
        eligible,
        eligible,
    ]
    passed["Workflow references"] = len(eligible)

    extension = run(
        binary,
        "tui",
        "--extensions",
        bundle / "data/examples/extensions/hello_tool.py",
        env=env,
        cwd=work,
        data='/hello\n/tool hello {"who":"Blood"}\n/quit\n',
    )
    assert (
        "Hello, Blood!" in extension.stdout
        and "Hello from the hello-tool extension!" in extension.stdout
    )
    assert "session_start" in extension.stderr and "session_end" in extension.stderr
    assert "Error:" not in extension.stdout and "Traceback" not in extension.stderr
    passed["Python extension lifecycle"] = True
    return passed


def verify(iteration):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PROVER_")
        or k in {"PROVER_PYTHON_CLI", "PROVER_REFERENCE_PYTHON"}
    }
    env.update(
        BLOOD_NO_VERDICT_CACHE="1",
        PROVER_BINARY=str(BINARY),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONHASHSEED=str(iteration),
    )
    blood = env.get("BLOOD", "blood")
    passed = {}
    run(blood, "check", "--all-errors", env=env)
    passed["Blood type checking"] = True
    lint = run(blood, "lint", env=env)
    assert "0 lint findings" in lint.stdout + lint.stderr
    passed["Blood lint"] = True
    release = run(blood, "test", "--release", env=env)
    summary = dict(re.findall(r"(\w+)=(\d+)", release.stdout + release.stderr))
    assert (
        int(summary["passed"]) > 0
        and summary["passed"] == summary["executed"] == summary["picked"]
    )
    assert all(summary[k] == "0" for k in ("skipped", "failed", "refused"))
    passed["Uncached Blood release tests"] = int(summary["passed"])

    with tempfile.TemporaryDirectory(prefix="prover-release-") as temp:
        work = Path(temp)
        env.update(HOME=str(work))
        run(sys.executable, "tests/sdk_test.py", "--run-only", env=env, clean=True)
        passed["Blood SDK, snapshot edits and language server sessions"] = True
        with ThreadPoolExecutor(max_workers=2) as pool:
            processes = pool.submit(
                run, sys.executable, "tests/cli_test.py", "-v", env=env
            )
            reference = pool.submit(
                run, sys.executable, "tests/compatibility.py", env=env
            )
            portable = portable_checks(work, iteration)
            node_env = dict(env, PROVER_BINARY=str(work / BUNDLE / "bin/prover"))
            run("node", "tests/node_client.mjs", env=node_env, clean=True)
            fixtures = processes.result().stderr
            match = re.search(r"Ran (\d+) tests", fixtures)
            assert match and int(match[1]) > 0 and fixtures.strip().endswith("\nOK")
            passed["CLI process fixtures"] = int(match[1])
            comparison = reference.result().stdout.splitlines()
            assert len(comparison) == 11, comparison
            passed["Python compatibility"] = comparison
            passed["TypeScript stdio client"] = True
            passed.update(portable)
    assert len(passed) == CHECKS
    return passed


def save(report):
    rows = report["passes"]
    total = report["requested_passes"]
    summary = [
        "# Blood release verification",
        "",
        f"**{len(rows)} of {total} offline passes completed** on {BUNDLE}.",
        "",
        "Every pass checks the same executable, external Blood SDK consumer and both release archives. Blood test verdict caching is disabled. Each pass uses an isolated directory, a different Python hash seed and a fresh bundle extraction.",
        "",
        "The CLI and SDK tests use controlled stand-ins for Lean, Lake, network services, provider sign-in and package installers. The checks do not certify Lean proofs, live credentials, model endpoints or the strict sandbox on this machine.",
        "",
        "## SHA-256 digests",
        "",
    ]
    summary.extend(
        f"- {name.replace('_', ' ').capitalize()} `{value}`"
        for name, value in report["sha256"].items()
    )
    if rows:
        checks = rows[0]["checks"]
        summary.extend(["", "## Checks per pass", ""])
        summary.extend(f"{i}. {name}" for i, name in enumerate(checks, 1))
        summary.extend(["", "## Comparison with Python", ""])
        summary.extend(f"- {item}" for item in checks["Python compatibility"])
        summary.extend(
            [
                "",
                "## Results",
                "",
                "| Pass | Finished in UTC | Blood tests | CLI tests | Checks |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for i, row in enumerate(rows, 1):
            check = row["checks"]
            summary.append(
                f"| {i} | {row['finished']} | {check['Uncached Blood release tests']} | {check['CLI process fixtures']} | {len(check)}/{CHECKS} |"
            )
    for suffix, data in [
        ("json", json.dumps(report, ensure_ascii=False, indent=2)),
        ("md", "\n".join(summary)),
    ]:
        path = TARGET / f"verification.{suffix}"
        temp = path.with_suffix(f".{suffix}.tmp")
        temp.write_text(data + "\n", encoding="utf-8")
        temp.replace(path)


def main():
    if not __debug__ or os.environ.get("PYTHONOPTIMIZE"):
        raise SystemExit("Use Python with assertions enabled.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        choices=range(1, 9),
        help="passes to run at once, each in its own directory",
    )
    jobs = parser.parse_args().jobs
    subprocess.run(
        [sys.executable, "tests/sdk_test.py", "--build-only"],
        cwd=ROOT,
        check=True,
        timeout=620,
    )
    consumer = TARGET / "sdk-check"
    consumer_hash = digest(consumer)
    report = {
        "started": now(),
        "requested_passes": PASSES,
        "sha256": artifacts(),
        "passes": [],
    }
    save(report)

    def timed(iteration):
        start = time.monotonic()
        checks = verify(iteration)
        return {
            "finished": now(),
            "seconds": round(time.monotonic() - start, 2),
            "checks": checks,
        }

    # Results are read in pass order. The first failure stops the run.
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(timed, i) for i in range(1, PASSES + 1)]
        try:
            for i, future in enumerate(futures, 1):
                row = future.result()
                if artifacts() != report["sha256"] or digest(consumer) != consumer_hash:
                    raise RuntimeError(
                        "Sources, tests or release files changed during verification."
                    )
                report["passes"].append(row)
                save(report)
                print(
                    f"Pass {i:02d}/{PASSES} completed in {row['seconds']}s with all {len(row['checks'])} checks passing",
                    flush=True,
                )
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    print("Saved target/verification.json and target/verification.md")


if __name__ == "__main__":
    main()
