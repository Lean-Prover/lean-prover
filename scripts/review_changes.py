"""Free, local review of a trusted proof-only Git change in a built Lake project.

Run this script from an independently reviewed tooling checkout. By default
it reads Git objects and files only. Approval runs the native batch checker,
including built dependents. It never checks out or applies proposed changes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from proofkit import Engine, EngineError, digest
from proofkit.report import _evidence_matches, matches_dependent_reply
from proofkit.toolchain import prepend_private

CONFIG = {"lean-toolchain", "lakefile.lean", "lakefile.toml", "lake-manifest.json"}
POLICY = {".prover.json", ".prover/settings.json", ".prover/permissions.json"}
DEFAULT = ROOT / "blood/target" / ("prover.exe" if os.name == "nt" else "prover")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(repo, *command):
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "HOME", "LANG", "LC_ALL")
        if k in os.environ
    }
    env.update(GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    process = subprocess.run(
        ["git", "--no-lazy-fetch", "--no-replace-objects", "-C", str(repo), *command],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=60,
        env=env,
    )
    require(
        process.returncode == 0,
        "Read failed. Check Git support for --no-lazy-fetch and both local commits.",
    )
    return process.stdout


def tree(repo, commit):
    require(
        re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", commit)
        and git(repo, "cat-file", "-t", commit) == b"commit\n",
        "Supply full local Git commit object IDs.",
    )
    files = {}
    for item in git(repo, "ls-tree", "--full-tree", "-r", "-z", commit).split(b"\0"):
        if not item:
            continue
        attrs, raw = item.split(b"\t", 1)
        name = raw.decode("utf-8")
        require(
            not any(ord(c) < 32 for c in name)
            and "\\" not in name
            and all(part not in ("", ".", "..") for part in name.split("/")),
            "This checkout contains a nonportable path.",
        )
        mode, kind, oid = attrs.decode().split()
        files[name] = mode, kind, oid
    return files


def relevant(name):
    return name in CONFIG | POLICY or name.endswith(".lean")


def original(repo, name, entry):
    path = repo / name
    mode, kind, oid = entry
    require(
        kind == "blob"
        and mode in ("100644", "100755")
        and path.resolve() == path
        and path.is_file(),
        "A source is absent or linked.",
    )
    data = path.read_bytes()
    # Compare actual bytes, independent of working tree timestamp and Git filters.
    hash_object = hashlib.new(
        "sha1" if len(oid) == 40 else "sha256", f"blob {len(data)}\0".encode()
    )
    hash_object.update(data)
    require(
        hash_object.hexdigest() == oid,
        "A checked-out input differs from the base commit.",
    )
    return data


def collect(repo, base, head, binary):
    require(
        not git(repo, "rev-parse", "--show-prefix").strip()
        and Path(
            git(repo, "rev-parse", "--show-toplevel").decode().rstrip("\n")
        ).resolve()
        == repo,
        "Select the project repository root.",
    )
    require(len(base) == len(head), "Supply full commit IDs from the same repository.")
    before, after = tree(repo, base), tree(repo, head)
    require(
        git(repo, "rev-parse", "HEAD").decode().strip() == base,
        "Use a separate clean checkout of the trusted base.",
    )
    require(
        "lean-toolchain" in before
        and ("lakefile.toml" in before or "lakefile.lean" in before),
        "A pinned Lake project at the repository root is required.",
    )
    changes = sorted(
        k for k in before.keys() | after.keys() if before.get(k) != after.get(k)
    )
    require(
        changes
        and all(
            name.endswith(".lean")
            and name not in CONFIG
            and name in before
            and name in after
            and before[name][:2] == after[name][:2]
            and before[name][2] != after[name][2]
            for name in changes
        ),
        "Expected only edits to existing Lean modules. Review additions, removals and configuration separately.",
    )
    watched = {k for k in before if relevant(k)}
    for folder, dirs, files in os.walk(repo, onerror=walk_error):
        root = Path(folder)
        dirs[:] = [name for name in dirs if name not in (".git", ".lake")]
        for name in files:
            relative = (root / name).relative_to(repo).as_posix()
            require(
                not relevant(relative) or relative in watched,
                "An untracked Lean input or configuration is present.",
            )
    hashes, tasks, pins = {}, [], {}
    toolchain = ""
    for name in sorted(watched):
        data = original(repo, name, before[name])
        hashes[name] = digest(data)
        if name == "lean-toolchain":
            toolchain = data.decode().strip()
            require(
                re.fullmatch(r"leanprover/lean4:v4\.\d+\.\d+(?:-rc\d+)?", toolchain),
                "Pin the project to a Lean release.",
            )
        if name in CONFIG:
            pins[name] = hashes[name]
        if before[name] == after[name]:
            continue
        require(
            not any(part.startswith(".") for part in name.split("/"))
            and Path(name).name != "lakefile.lean",
            "Unsupported module path.",
        )
        new = git(repo, "cat-file", "blob", after[name][2]).decode("utf8")
        require("\0" not in new and new.strip(), "Expected nonempty Lean source.")
        tasks.append(
            {
                "id": name,
                "path": name,
                "path_sha256": hashes[name],
                "candidate": {"base_sha256": hashes[name], "source": new},
            }
        )
    with binary.open("rb") as stream:
        verifier = hashlib.file_digest(stream, "sha256").hexdigest()
    manifest = {
        "schema": "lean-prover-git-review/v1",
        "base": base,
        "head": head,
        "toolchain": toolchain,
        "configuration_sha256": pins,
        "prover_sha256": verifier,
        "reviewer_sha256": digest(Path(__file__).read_bytes()),
        "base_inputs_sha256": digest(json.dumps(hashes, sort_keys=True)),
        "files": [
            {
                "path": item["path"],
                "spec_sha256": item["path_sha256"],
                "source_sha256": digest(item["candidate"]["source"]),
            }
            for item in tasks
        ],
    }
    return manifest, {"schema_version": "1", "tasks": tasks}, before


def walk_error(error):
    raise error


def approval(manifest):
    return digest(json.dumps(manifest, sort_keys=True))


def check_rows(repo, result, manifest, batch, before):
    require(
        result["ok"] is True
        and result["written"] is False
        and result["scope"] == "built_dependents"
        and result["receipt"]["lean"] == manifest["toolchain"],
        "Expected a read-only native review of the changed and dependent modules.",
    )
    selected = {item["path"]: item["candidate"]["source"] for item in batch["tasks"]}
    seen = set()
    reports = []
    for item in result["files"]:
        path = item["path"]
        require(
            path in before
            and path.endswith(".lean")
            and path not in seen
            and item["dependent"] is (path not in selected),
            "Unexpected module in batch.",
        )
        seen.add(path)
        spec = original(repo, path, before[path]).decode()
        source = selected.get(path, spec)
        raw = item["check"]
        cert = raw["certificate"]
        env = cert["environment"]
        require(
            item["sha256"] == digest(source)
            and env["project_sha256"] == manifest["configuration_sha256"]
            and env["lean"] == manifest["toolchain"],
            "Checked file or project identity differs.",
        )
        valid = (
            matches_dependent_reply(raw, source)
            if item["dependent"]
            else _evidence_matches(raw, source, spec, frozenset())
        )
        require(valid, "A module lacks matching declaration, audit or kernel evidence.")
        reports.append(
            {
                "path": path,
                "module": item["module"],
                "dependent": item["dependent"],
                "source_sha256": item["sha256"],
                "diff": item["diff"],
                "certificate": cert,
                "replayed": raw["replayed"],
                "checkers": raw["checkers"],
            }
        )
    require(selected.keys() <= seen, "The reviewer omitted a changed module.")
    return reports


def child_environment(toolchain):
    keep = {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "SYSTEMROOT",
        "LD_LIBRARY_PATH",
        "LEAN_SYSROOT",
        "ELAN_HOME",
        "PROVER_CONFIG_DIR",
        "PROVER_COMPARATOR",
        "PROVER_SANDBOX",
        "PROVER_SPEC_SHA256",
    }
    env = {k: os.environ[k] for k in keep if k in os.environ}
    prepend_private(env, toolchain)
    env.update(
        PROVER_OFFLINE="1",
        PROVER_NO_MODEL="1",
        PROVER_NO_SESSIONS="1",
        PROVER_CORPUS_GROW="0",
        GIT_ALLOW_PROTOCOL="file",
    )
    return env


def execute(repo, binary, manifest, batch, before):
    engine = Engine(
        repo,
        str(binary),
        trusted=True,
        timeout=1200,
        env=child_environment(manifest["toolchain"]),
    )
    with tempfile.TemporaryDirectory(prefix="prover-review-") as directory:
        task = Path(directory) / "review.json"
        task.write_bytes(json.dumps(batch, ensure_ascii=False).encode())
        status, result = engine.command(
            ["review", "--project", str(task), "--dependents", "--json"]
        )
    after = collect(repo, manifest["base"], manifest["head"], binary)
    require(
        after == (manifest, batch, before),
        "Inputs changed during review. Discarding the result.",
    )
    if status != 0:
        failed = result.get("check", {})
        return {
            "state": "failed",
            "error": str(result.get("error", "Native review did not pass."))[:2048],
            "module": result.get("failed_path"),
            "findings": failed.get("findings", []),
            "checkers": failed.get("checkers", []),
        }
    check_toolchain(repo, engine.env, manifest["toolchain"])
    files = check_rows(repo, result, manifest, batch, before)
    return {
        "state": "reviewed",
        "scope": "changed_files_and_built_dependents",
        "modules": files,
    }


def check_toolchain(repo, env, toolchain):
    version = subprocess.run(
        ["lean", "--version"],
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
        check=False,
    )
    label = version.stdout.decode().strip()
    pin = toolchain.split(":v")[1]
    require(
        version.returncode == 0
        and "fixture" not in label.casefold()
        and re.search(r"\bversion " + re.escape(pin) + r"(?:[, )]|$)", label),
        "The project's actual Lean version must match the selected release.",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo", type=Path, required=True, help="Trusted base checkout at a Lake root"
    )
    parser.add_argument(
        "--base", required=True, help="Full commit ID of the checked-out original"
    )
    parser.add_argument(
        "--head", required=True, help="Full candidate commit ID already present locally"
    )
    parser.add_argument(
        "--prover",
        type=Path,
        default=DEFAULT,
        help="Native prover from the trusted tooling checkout",
    )
    parser.add_argument(
        "--approve",
        help="After separately reviewing the actual change, authorize its approval digest",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Private report in a new JSON file. Output defaults to stdout.",
    )
    args = parser.parse_args()
    try:
        if args.out:
            require(
                args.out.suffix == ".json"
                and not args.out.is_symlink()
                and not args.out.exists(),
                "Choose a new JSON output file.",
            )
        repo = args.repo.resolve(strict=True)
        binary = args.prover.resolve(strict=True)
        manifest, batch, before = collect(repo, args.base, args.head, binary)
        expected = approval(manifest)
        result = {"manifest": manifest, "approval_sha256": expected, "state": "planned"}
        if args.approve is not None:
            require(
                args.approve == expected,
                "Review this exact change and verifier before authorizing execution.",
            )
            result.update(execute(repo, binary, manifest, batch, before))
        data = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        if args.out:
            fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data.encode())
            print(result["state"])
        else:
            print(data, end="")
        return int(args.approve is not None and result["state"] != "reviewed")
    except (OSError, subprocess.SubprocessError):
        print(
            "Check Git, build the native CLI and choose readable inputs and a new destination.",
            file=sys.stderr,
        )
    except (ValueError, EngineError) as exc:
        print(f"Review stopped. {exc}", file=sys.stderr)
    except (KeyError, TypeError, AttributeError, RecursionError):
        print("Review stopped. Native evidence is incomplete.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
