"""Build checks should exercise shipped bytes and keep user files out of the archive."""

import hashlib
import io
import zipfile

import pytest

from scripts import build_local as build


def test_wheel_staging_ignores_old_build_and_local_config(tmp_path):
    root = tmp_path / "source"
    dest = tmp_path / "fresh build"
    for name in ("setup.py", "pyproject.toml", "agent/file.py", "agent/assets.css", "agent/py.typed",
                 "agent/tui/app.tcss", "agent/.env", "build/lib/agent/stale.py", "lean/src/Sample.lean"):
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(name)
    (root / "MANIFEST.in").write_text("include lean/src/Sample.lean\n")
    build.stage_sources(root, dest)
    assert {str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file()} == {
        "setup.py", "pyproject.toml", "MANIFEST.in", "agent/file.py", "agent/py.typed",
        "agent/tui/app.tcss", "lean/src/Sample.lean",
    }
    (root / "MANIFEST.in").write_text("include ../outside\n")
    with pytest.raises(ValueError, match="Invalid build input"):
        build.stage_sources(root, dest)


def test_replay_must_match_the_installed_input_and_catalog(tmp_path):
    source = tmp_path / "Ready.lean"
    source.write_text("theorem ready : True := trivial\n")
    check = {"ok": True, "replayed": True, "findings": [],
             "receipt": {"sha256": {str(source): hashlib.sha256(source.read_bytes()).hexdigest()}}}
    mcp = {"verified": True, "tools": ["check_file", "try_proofs"], "check": check}
    node = {**mcp, "tools": list(reversed(mcp["tools"]))}
    build.verify_replays(source, mcp, node)
    with pytest.raises(ValueError, match="registries"):
        build.verify_replays(source, mcp, {**node, "tools": ["check_file"]})
    with pytest.raises(ValueError, match="kernel"):
        build.verify_replays(source, {**mcp, "check": {**check, "replayed": False}}, node)
    source.write_text("theorem ready : True := by sorry\n")
    with pytest.raises(ValueError, match="different source"):
        build.verify_replays(source, mcp, node)


def test_bundle_contains_installable_files_and_matches_manifest(tmp_path):
    web, output = tmp_path / "site", tmp_path / "out"
    for name in ("dist/index.html", "dist/workspace/index.html", "dist/docs/index.html", "dist/tools/index.html",
                 "dist/capabilities.json", "scripts/workspace.py", "docs/LOCAL-WORKSPACE.md", ".env"):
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
        with zipfile.ZipFile(io.BytesIO(bundle.read(prefix + "lean-prover-web.zip"))) as site:
            assert "lean-prover-web/scripts/workspace.py" in site.namelist()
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
