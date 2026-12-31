"""Build and verify local artifacts from sibling prover and web checkouts."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "clients/typescript"
EDITOR = ROOT / "editors/vscode"
REPORT_SCHEMA = Path("agent/proofkit/verification-report.schema.json")

if not __package__:
    sys.path.insert(0, str(ROOT))

from agent.proofkit.report import matches_theorem_reply


def run(*args, cwd=ROOT, capture=False):
    process = subprocess.run(args, cwd=cwd, check=True, text=True, stdout=subprocess.PIPE if capture else None)
    return process.stdout


def cli_json(*args, cwd):
    """CLI smoke checks must emit one JSON value and keep stderr clean."""
    proc = subprocess.run(["prover", *args], cwd=cwd, text=True, capture_output=True, check=True)
    if proc.stderr:
        raise ValueError(f"Unexpected stderr from prover {args[0]}: {proc.stderr[-1000:]}")
    return json.loads(proc.stdout)


def stage_sources(root, dest):
    """Build from source only. A previous setuptools build can retain deleted modules."""
    files = ["pyproject.toml", "setup.py", "MANIFEST.in"]
    for line in (root / "MANIFEST.in").read_text().splitlines():
        if not line.startswith("include "):
            raise ValueError("Expected explicit includes in MANIFEST.in")
        files.extend(line.split()[1:])
    extensions = {".py", ".lean", ".html", ".tcss", ".typed"}
    # The schema is a package resource. Never sweep in arbitrary JSON files,
    # which may contain local endpoint settings, credentials or proof data.
    files.extend(p.relative_to(root) for p in (root / "agent").rglob("*")
                 if (p.suffix in extensions or p == root / REPORT_SCHEMA) and p.is_file())
    for name in files:
        source = root / name
        if not source.resolve().is_relative_to(root) or ".." in Path(name).parts or Path(name).is_absolute():
            raise ValueError(f"Invalid build input {name}")
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def build_wheel(work, packages, flags):
    source = work / "source"
    stage_sources(ROOT, source)
    options = []
    try:
        if int(importlib.metadata.version("setuptools").split(".")[0]) >= 75:
            # Prepared developer environment. No need for a writable global cache or index.
            options = ["--no-cache", "--no-build-isolation"]
    except importlib.metadata.PackageNotFoundError:
        pass
    run("uv", "build", "--wheel", "--python", sys.executable, "--out-dir", packages, "--quiet",
        *[opt for opt in options if opt not in flags], *flags, source, cwd=work)
    wheel, = packages.glob("*.whl")
    check_wheel_schema(ROOT, wheel)
    check_sdk_notice(wheel)
    print(f"Built {wheel.name}", flush=True)
    return wheel


def check_sdk_notice(package):
    """Verify shipped bytes. A manifest field alone cannot replace the license text."""
    notice = (ROOT / "LICENSE").read_bytes()
    if package.suffix == ".whl":
        with zipfile.ZipFile(package) as archive:
            paths = [name for name in archive.namelist()
                     if name.endswith((".dist-info/LICENSE", ".dist-info/licenses/LICENSE"))]
            if len(paths) == 1 and archive.read(paths[0]) == notice:
                return
    elif package.suffix == ".tgz":
        with tarfile.open(package, "r:gz") as tar:
            entries = [item for item in tar if item.name == "package/LICENSE"]
            if len(entries) == 1 and entries[0].isfile() and entries[0].size == len(notice):
                with tar.extractfile(entries[0]) as stream:
                    if stream.read() == notice:
                        return
    raise ValueError(f"Missing or stale Lean-Prover license in {package.name}")


def check_wheel_schema(root, wheel):
    with zipfile.ZipFile(wheel) as archive:
        entry = REPORT_SCHEMA.as_posix()
        if (archive.namelist().count(entry) != 1
                or archive.read(entry) != (root / REPORT_SCHEMA).read_bytes()):
            raise ValueError("Packaged proof report schema is missing or stale")


def use_wheel(work, wheel):
    """Give the wheel its own executable. Reuse the prepared environment's dependencies."""
    env = work / "env"
    run(sys.executable, "-m", "venv", "--without-pip", env, cwd=work)
    python = env / "bin/python"
    run("uv", "pip", "install", "--python", python, "--no-cache", "--no-deps", "--offline", wheel, cwd=work)
    site = Path(run(python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))", cwd=work,
                    capture=True).strip())
    # Adding these directories after the wheel does not activate editable-install .pth hooks.
    deps = dict.fromkeys(sysconfig.get_path(key) for key in ("purelib", "platlib"))
    (site / "build-dependencies.pth").write_text("".join(f"{path}\n" for path in deps))
    os.environ.update(PATH=str(env / "bin") + os.pathsep + os.environ["PATH"],
                      PROVER_CONFIG_DIR=str(work / "config"), PROVER_SESSIONS_DIR=str(work / "sessions"),
                      PROVER_NO_MODEL="1", PROVER_OFFLINE="1", PROVER_CORPUS_GROW="0",
                      npm_config_cache=str(work / "npm-cache"))
    os.environ.pop("PYTHONPATH", None)
    installed = run(python, "-c", "import agent; from agent.tui import ProverApp; print(agent.__file__)", cwd=work, capture=True)
    if not Path(installed.strip()).is_relative_to(site):
        raise ValueError("Python imported a different prover installation")
    run("prover", "init", "--dir", "starter", cwd=work, capture=True)
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "src/Prover.lean",
                 "src/ProverSupport/ProverSupport.lean", "src/Physics/Dimension.lean"):
        if (work / "starter" / name).read_bytes() != (ROOT / "lean" / name).read_bytes():
            raise ValueError(f"Installed starter differs from {name}")


def check_clients(work, packages):
    run("node", "--test", EDITOR / "extension.test.js")
    run("python", "generate.py", "--check", cwd=CLIENT)
    run("npm", "run", "build", cwd=CLIENT)
    run("npm", "test", cwd=CLIENT)
    check_packages(work, packages)


def check_packages(work, packages):
    run("npm", "pack", "--offline", "--ignore-scripts", "--loglevel=error", "--pack-destination", packages, cwd=CLIENT)
    tarball, = packages.glob("*.tgz")
    check_sdk_notice(tarball)
    run("npm", "install", "--prefix", work, "--offline", "--no-audit", "--no-fund", "--ignore-scripts",
        tarball, cwd=work)
    run("prover", "init", "--demo", cwd=work, capture=True)
    demo = work / "prover-demo"
    run("lake", "build", cwd=demo, capture=True)
    acp = cli_json("connect", "acp", "--offline", "--test", cwd=demo)
    if not (acp["ok"] and acp["closed"]):
        raise ValueError("ACP smoke check failed")
    mcp = cli_json("connect", "mcp", "--offline", "--check-file", "Ready.lean", cwd=demo)
    node = json.loads(run("node", work / "node_modules/lean-prover-client/check.mjs", "Ready.lean",
                          cwd=demo, capture=True))
    verify_replays(demo / "Ready.lean", mcp, node)
    print(f"ACP passed. MCP and Node verified Ready.lean and agreed on {len(mcp['tools'])} tools.", flush=True)


def verify_replays(source, mcp, node):
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    for result in (mcp, node):
        check = result["check"]
        if check.get("receipt", {}).get("sha256") != {str(source): digest}:
            raise ValueError("Client checked a different source")
        if not (result.get("verified") is True and result.get("scope") == "file_snapshot"
                and matches_theorem_reply(check, digest, digest)):
            raise ValueError("Installed client failed kernel replay")
    if (not mcp["tools"] or len(set(mcp["tools"])) != len(mcp["tools"])
            or sorted(mcp["tools"]) != sorted(node["tools"])):
        raise ValueError("MCP and Node tool registries differ")


def archive(path, files):
    """Stable order and timestamps, including when checkout times differ."""
    with zipfile.ZipFile(path, "w") as output:
        for name, source in sorted(files.items()):
            if source.is_symlink() or Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError(f"Unexpected archive entry {name}")
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o100644 << 16
            output.writestr(info, source.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(path) as check:
        if corrupt := check.testzip():
            raise ValueError(f"Corrupt archive member {corrupt}")


def checksums(paths):
    return "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in sorted(paths))


def package(web, packages):
    dist = web / "dist"
    for page in ("index.html", "workspace/index.html", "docs/index.html", "tools/index.html", "capabilities.json"):
        if not (dist / page).is_file():
            raise ValueError(f"Missing website file {page}")
    assets = {f"lean-prover-web/dist/{p.relative_to(dist).as_posix()}": p for p in dist.rglob("*") if p.is_file()}
    for name in ("workspace.py", "proof_replies.py"):
        assets[f"lean-prover-web/scripts/{name}"] = web / "scripts" / name
    assets["lean-prover-web/README.md"] = web / "docs/LOCAL-WORKSPACE.md"
    assets["lean-prover-web/LICENSE"] = web / "LICENSE"
    archive(packages / "lean-prover-web.zip", assets)
    extension = {f"lean-prover/{name}": EDITOR / name for name in ("README.md", "package.json", "extension.js")}
    extension["lean-prover/LICENSE"] = ROOT / "LICENSE"
    archive(packages / "lean-prover-vscode.zip", extension)
    wheel, = packages.glob("*.whl")
    client, = packages.glob("*.tgz")
    items = [wheel, client, packages / "lean-prover-web.zip", packages / "lean-prover-vscode.zip"]
    sums = packages / "SHA256SUMS"
    sums.write_text(checksums(items))
    files = {f"lean-prover-local/dist/{path.name}": path for path in [*items, sums]}
    files["lean-prover-local/README.md"] = ROOT / "docs/LOCAL-BUILD.md"
    files["lean-prover-local/LICENSE"] = ROOT / "LICENSE"
    bundle = packages / "lean-prover-local.zip"
    archive(bundle, files)
    sums.write_text(checksums([*items, bundle]))
    return [*items, bundle, sums]


def check_workspace(work, packages):
    """Run the actual launcher from the ZIP, including its packaged site and schemas."""
    with zipfile.ZipFile(packages / "lean-prover-web.zip") as viewer:
        viewer.extractall(work / "viewer")
    folder = work / "viewer/lean-prover-web"
    report = json.loads(run("python", "-I", "-B", "scripts/workspace.py", work / "prover-demo", "Demo",
                            "--check-setup", cwd=folder, capture=True))
    if not report["ok"] or report["tasks"] != 2 or report["files"] != 2:
        raise ValueError("Packaged workspace did not recognize both demo files")
    print(f"Packaged workspace validated both demo files and {report['tools']} tools.", flush=True)


def write_outputs(paths, output):
    """Keep the previous build intact until all checks and copies succeed."""
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        for path in paths:
            shutil.copyfile(path, Path(temp) / path.name)
        for path in paths:
            (Path(temp) / path.name).replace(output / path.name)
    print(f"Local build verified. Extract {output / 'lean-prover-local.zip'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("web", type=Path)
    parser.add_argument("-o", "--out-dir", type=Path, default=ROOT / "dist")
    args, flags = parser.parse_known_args()
    output = args.out_dir.resolve()
    web = args.web.resolve()
    os.environ.setdefault("SOURCE_DATE_EPOCH", "315532800")
    run("ruff", "check", "agent", "tests", "benchmark", "clients", "scripts")
    run("lake", *(["--no-cache"] if "--offline" in flags else []), "build", "Prover", "ProverSupport", "Physics",
        cwd=ROOT / "lean")
    (ROOT / "build").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="local-", dir=ROOT / "build") as folder:
        work = Path(folder)
        packages = work / "packages"
        packages.mkdir()
        wheel = build_wheel(work, packages, flags)
        use_wheel(work, wheel)
        check_clients(work, packages)
        run("npm", "run", "check:tools", "--", work / "env/bin/prover", cwd=web)
        run("npm", "test", cwd=web)
        run("npm", "run", "check", cwd=web)
        run("npm", "run", "build", cwd=web)
        run("python", "-B", "scripts/check-docs.py", cwd=web)
        artifacts = package(web, packages)
        check_workspace(work, packages)
        write_outputs(artifacts, output)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as exc:
        sys.exit(f"Local build stopped. {exc}")
    except subprocess.CalledProcessError as exc:
        if exc.stderr:
            print(exc.stderr, file=sys.stderr)
        if exc.stdout:
            print(exc.stdout, file=sys.stderr)
        sys.exit(f"Local build stopped at {exc.cmd[0]} (exit {exc.returncode}).")
