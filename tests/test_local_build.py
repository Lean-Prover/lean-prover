"""Build checks should exercise shipped bytes and keep user files out of the archive."""

import hashlib
import io
import shutil
import subprocess
import tarfile
import zipfile

import pytest

from scripts import build_local as build


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("dirname"), reason="Needs Bash and dirname")
def test_offline_build_reports_all_missing_executables_before_setup(tmp_path):
    root = tmp_path / "lean-prover-cli"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    launcher = scripts / "build-local.sh"
    shutil.copyfile(build.ROOT / "scripts/build-local.sh", launcher)
    web = tmp_path / "lean-prover-org-web/scripts"
    web.mkdir(parents=True)
    (web / "check-docs.py").touch()
    commands = tmp_path / "bin"
    commands.mkdir()
    (commands / "dirname").symlink_to(shutil.which("dirname"))
    for args in (["--offline"], ["--setup", "--offline"]):
        run = subprocess.run([shutil.which("bash"), launcher, *args], env={"PATH": str(commands)}, cwd=tmp_path,
                             capture_output=True, text=True, timeout=10, check=False)
        assert run.returncode == 1 and not run.stdout
        assert run.stderr.splitlines() == [f"Missing {exe}. See README.md." for exe in ("uv", "lake", "node", "npm")]
        assert not (root / ".venv").exists()


def test_wheel_staging_ignores_old_build_and_local_config(tmp_path):
    root = tmp_path / "source"
    dest = tmp_path / "fresh build"
    for name in ("setup.py", "pyproject.toml", "agent/file.py", "agent/assets.css", "agent/py.typed",
                 "agent/tui/app.tcss", "agent/.env", "build/lib/agent/stale.py", "lean/src/Sample.lean",
                 "agent/proofkit/verification-report.schema.json", "agent/proofkit/private.schema.json",
                 "agent/proofkit/preferences.json"):
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(name)
    (root / "MANIFEST.in").write_text("include lean/src/Sample.lean\n")
    build.stage_sources(root, dest)
    assert {str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file()} == {
        "setup.py", "pyproject.toml", "MANIFEST.in", "agent/file.py", "agent/py.typed",
        "agent/tui/app.tcss", "lean/src/Sample.lean", "agent/proofkit/verification-report.schema.json",
    }
    (root / "MANIFEST.in").write_text("include ../outside\n")
    with pytest.raises(ValueError, match="Invalid build input"):
        build.stage_sources(root, dest)


def test_wheel_requires_the_exact_public_report_schema(tmp_path):
    schema = tmp_path / build.REPORT_SCHEMA
    schema.parent.mkdir(parents=True)
    schema.write_bytes(b'{"version": 1}')
    wheel = tmp_path / "example.whl"
    for payload in [None, b'{"version": 0}', schema.read_bytes()]:
        with zipfile.ZipFile(wheel, "w") as package:
            if payload is not None:
                package.writestr(build.REPORT_SCHEMA.as_posix(), payload)
        if payload == schema.read_bytes():
            build.check_wheel_schema(tmp_path, wheel)
        else:
            with pytest.raises(ValueError, match="missing or stale"):
                build.check_wheel_schema(tmp_path, wheel)


def test_replay_must_match_the_installed_input_and_catalog(tmp_path, scripted_report):
    source = tmp_path / "Ready.lean"
    source.write_text("theorem ready : True := trivial\n")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    check = scripted_report(digest, digest, "ready").as_dict()
    check["receipt"] = {"sha256": {str(source): digest}}
    mcp = {"verified": True, "scope": "file_snapshot", "tools": ["check_file", "try_proofs"], "check": check}
    node = {**mcp, "tools": list(reversed(mcp["tools"]))}
    build.verify_replays(source, mcp, node)
    with pytest.raises(ValueError, match="registries"):
        build.verify_replays(source, mcp, {**node, "tools": ["check_file"]})
    for change in ({"replayed": False}, {"toolchain": {}}, {"targets": []},
                   {"allowed_axioms": ["unreviewed"]}, {"state": "stale"}):
        with pytest.raises(ValueError, match="kernel"):
            build.verify_replays(source, {**mcp, "check": {**check, **change}}, node)
    source.write_text("theorem ready : True := by sorry\n")
    with pytest.raises(ValueError, match="different source"):
        build.verify_replays(source, mcp, node)


@pytest.mark.parametrize("kind", ["whl", "tgz"])
@pytest.mark.parametrize("value", [None, b"an old license", (build.ROOT / "LICENSE").read_bytes()])
def test_a_distributed_client_needs_the_exact_license(tmp_path, kind, value):
    path = tmp_path / f"client.{kind}"
    if kind == "whl":
        with zipfile.ZipFile(path, "w") as output:
            if value:
                output.writestr("client.dist-info/licenses/LICENSE", value)
    else:
        with tarfile.open(path, "w:gz") as tar:
            if value:
                member = tarfile.TarInfo("package/LICENSE")
                member.size = len(value)
                tar.addfile(member, io.BytesIO(value))
    if value == (build.ROOT / "LICENSE").read_bytes():
        build.check_sdk_notice(path)
    else:
        with pytest.raises(ValueError, match="license"):
            build.check_sdk_notice(path)


def test_bundle_contains_installable_files_and_matches_manifest(tmp_path):
    web, output = tmp_path / "site", tmp_path / "out"
    for name in ("dist/index.html", "dist/workspace/index.html", "dist/docs/index.html", "dist/tools/index.html",
                 "dist/capabilities.json", "scripts/workspace.py", "scripts/proof_replies.py",
                 "docs/LOCAL-WORKSPACE.md", "LICENSE", ".env"):
        file = web / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(name)
    archive = output / "lean-prover-local.zip"
    for folder in ("one", "two"):
        packages = tmp_path / folder
        packages.mkdir()
        for name in ("lean_prover.whl", "client.tgz", ".gitignore"):
            (packages / name).write_text(name)
        build.write_outputs(build.package(web, packages), output)
        if folder == "one":
            before = archive.read_bytes()
        else:
            assert before == archive.read_bytes()
    with zipfile.ZipFile(archive) as bundle:
        prefix = "lean-prover-local/dist/"
        sums = bundle.read(prefix + "SHA256SUMS").decode().splitlines()
        assert len(sums) == 4
        for line in sums:
            digest, file = line.split("  ")
            data = bundle.read(prefix + file)
            assert hashlib.sha256(data).hexdigest() == digest
            assert (output / file).read_bytes() == data
        assert bundle.read("lean-prover-local/LICENSE") == (build.ROOT / "LICENSE").read_bytes()
        with zipfile.ZipFile(io.BytesIO(bundle.read(prefix + "lean-prover-vscode.zip"))) as extension:
            assert extension.read("lean-prover/LICENSE") == (build.ROOT / "LICENSE").read_bytes()
        with zipfile.ZipFile(io.BytesIO(bundle.read(prefix + "lean-prover-web.zip"))) as site:
            assert site.read("lean-prover-web/LICENSE") == (web / "LICENSE").read_bytes()
            assert "lean-prover-web/scripts/workspace.py" in site.namelist()
            assert site.read("lean-prover-web/scripts/proof_replies.py") == (web / "scripts/proof_replies.py").read_bytes()
            assert "lean-prover-web/dist/workspace/index.html" in site.namelist()
            assert not any(".env" in name for name in site.namelist())
    assert build.checksums([p for p in output.iterdir() if p.name != "SHA256SUMS"]) == (output / "SHA256SUMS").read_text()
    (web / "dist/index.html").unlink()
    with pytest.raises(ValueError, match="Missing website"):
        build.package(web, tmp_path / "two")
    assert before == archive.read_bytes()


def test_archives_reject_links_and_parent_paths(tmp_path):
    source = tmp_path / "source"
    source.write_text("data")
    link = tmp_path / "link"
    link.symlink_to(source)
    with pytest.raises(ValueError):
        build.archive(tmp_path / "bad.zip", {"linked": link})
    with pytest.raises(ValueError):
        build.archive(tmp_path / "bad.zip", {"../outside": source})
