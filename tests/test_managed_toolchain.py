"""Private discovery and project setup use disposable layouts and a Lake stub."""

import os
import re
from pathlib import Path

import pytest

from agent.proofkit.toolchain import (
    PIN,
    RELEASES,
    TOOLS,
    archive_for,
    managed_bin,
    prepend_private,
    read_pin,
)

CORE = Path(__file__).resolve().parents[1]


def test_matches_blood_installer():
    assert PIN == read_pin(CORE / "lean")
    source = (CORE / "blood/toolchain.blood").read_text()
    pairs = re.findall(
        r'if os == "(\w+)" && arch == "(\w+)" \{\s*'
        r'return LeanRelease \{ folder:"([^"]+)",archive:"([^"]+)",\s*sha256:"([0-9a-f]{64})"',
        source,
    )
    assert len(pairs) == len(RELEASES)
    assert {
        (system, arch): (name, marker) for system, arch, name, _, marker in pairs
    } == RELEASES
    for system, arch, _, archive, marker in pairs:
        assert archive_for((system, arch)) == (archive, marker)
    assert archive_for(("Unknown", "system")) is None


def private_fixture(base, host):
    folder, sha = RELEASES[host]
    root = base / "toolchains" / folder
    dest = root / "bin"
    dest.mkdir(parents=True)
    for tool in TOOLS:
        path = dest / tool
        path.write_text("layout test only")
        path.chmod(0o700)
    library = root / "lib/lean"
    library.mkdir(parents=True)
    for name in ("Init.olean", "Std.olean"):
        (library / name).write_bytes(b"library layout test only")
    (root / "PROVER-ARCHIVE").write_text(sha + "\n")
    return dest


@pytest.mark.parametrize("host", list(RELEASES))
def test_requires_complete_pinned_layout(tmp_path, host):
    directory = tmp_path.resolve()
    binary = private_fixture(directory, host)
    env = {"PROVER_CONFIG_DIR": str(directory)}
    assert managed_bin(PIN, env, host) == binary
    assert managed_bin("leanprover/lean4:v4.31.0", env, host) is None
    assert managed_bin(PIN, env, ("Unknown", "system")) is None
    checker = binary / "leanchecker"
    if os.name == "posix":
        checker.chmod(0o600)
        assert managed_bin(PIN, env, host) is None
        checker.chmod(0o700)
    marker = binary.parent / "PROVER-ARCHIVE"
    marker.write_text("other release")
    assert managed_bin(PIN, env, host) is None
    marker.write_bytes(b"\xff")
    assert managed_bin(PIN, env, host) is None
    marker.unlink()
    assert managed_bin(PIN, env, host) is None
    marker.write_text(RELEASES[host][1])
    checker.unlink()
    assert managed_bin(PIN, env, host) is None


@pytest.mark.parametrize("host", list(RELEASES))
def test_incomplete_private_toolchain_is_not_selected(tmp_path, host):
    base = tmp_path.resolve()
    env = {"PROVER_CONFIG_DIR": str(base)}
    binary = private_fixture(base, host)
    library = binary.parent / "lib/lean"
    for path in [binary / name for name in TOOLS] + [
        library / "Init.olean",
        library / "Std.olean",
    ]:
        old = path.with_name(path.name + ".old")
        path.rename(old)
        assert managed_bin(PIN, env, host) is None
        path.touch(mode=0o700)
        assert managed_bin(PIN, env, host) is None
        path.unlink()
        path.symlink_to(old)
        assert managed_bin(PIN, env, host) is None
        path.unlink()
        path.hardlink_to(binary / ("lake" if path.name == "lean" else "lean"))
        assert managed_bin(PIN, env, host) is None
        path.unlink()
        old.rename(path)
        assert managed_bin(PIN, env, host) == binary


def test_child_path_and_symlinks(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    env = {"HOME": str(base), "PATH": "/usr/bin"}
    original = os.environ.get("PATH")
    host = ("Linux", "x86_64")
    monkeypatch.setattr("platform.system", lambda: host[0])
    monkeypatch.setattr("platform.machine", lambda: host[1])
    assert not prepend_private(env, PIN)
    binary = private_fixture(base / ".prover", host)
    assert prepend_private(env, PIN)
    assert prepend_private(env, PIN)
    assert env["PATH"] == os.pathsep.join([str(binary), "/usr/bin"])
    assert os.environ.get("PATH") == original
    assert not managed_bin(PIN, {"PROVER_CONFIG_DIR": "relative"})
    checker = binary / "leanchecker"
    checker.unlink()
    checker.symlink_to(Path("/bin/sh"))
    assert managed_bin(PIN, env) is None


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """Only the controlled Lake stub runs. No Lean, network or shell profile."""
    if os.name != "posix":
        pytest.skip("This fixture uses a POSIX script")
    host = ("Linux", "x86_64")
    monkeypatch.setattr("platform.system", lambda: host[0])
    monkeypatch.setattr("platform.machine", lambda: host[1])
    root = tmp_path.resolve()
    (root / "lean-toolchain").write_text(PIN + "\n")
    (root / "lakefile.toml").write_text('name = "demo"\n')
    (root / "Main.lean").write_text("import Init\n")
    config = root / "settings"
    binary = private_fixture(config, host)
    (binary / "lake").write_text(
        "#!/bin/sh\n"
        'test "$1" = env || exit 32\n'
        'test -z "$PROVER_CONFIG_DIR$SYNTHETIC_PRIVATE_SETTING" || exit 33\n'
        'printf "LEAN=%s/lean\\nPATH=%s\\n" "${0%/*}" "$PATH"\n'
    )
    monkeypatch.setenv("PROVER_LEAN_DIR", str(root))
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(config))
    monkeypatch.setenv("SYNTHETIC_PRIVATE_SETTING", "test-only")
    monkeypatch.setenv("PATH", str(root / "empty"))
    monkeypatch.delenv("PROVER_SANDBOX", raising=False)
    return root, binary


def test_python_setup_and_checker_share_the_private_installation(installed):
    from agent import lean, leantool
    from agent.cli.providers import _lean_checks

    root, binary = installed
    original = os.environ["PATH"]
    tools = _lean_checks()
    assert tools["lean"] == str(binary / "lean") and tools["lake"] == str(
        binary / "lake"
    )
    code, out, err = lean.run_group(["lake", "env"], root, 5)
    assert code == 0 and not err and f"LEAN={binary}/lean\n" in out
    project = leantool.open_project(root / "Main.lean")
    assert project.lean == str(binary / "lean")
    assert project.env["PATH"].split(os.pathsep) == [str(binary), original]
    assert os.environ["PATH"] == original


def test_an_explicit_child_environment_and_a_different_pin_keep_their_path(installed):
    from agent import lean
    from agent.cli.providers import _lean_checks

    root, _ = installed
    child = {"PATH": os.environ["PATH"]}
    assert lean.run_group(["lake", "env"], root, 5, env=child)[0] == -1
    assert child == {"PATH": os.environ["PATH"]}
    (root / "lean-toolchain").write_text("leanprover/lean4:v4.31.0\n")
    assert _lean_checks()["lake"] is None
    assert lean.run_group(["lake", "env"], root, 5)[0] == -1


def test_strict_child_environment_does_not_add_private_tools(installed, monkeypatch):
    from agent import lean

    root, binary = installed
    before = lean.child_env()
    assert str(binary) not in before["PATH"]
    assert lean.project_env(root, " strict ") == before
    monkeypatch.setenv("PROVER_SANDBOX", "strict")
    assert lean.project_env(root) == before
    assert lean.project_env(root, "off") == before


@pytest.mark.parametrize(
    "replace", [False, True], ids=["other-compiler", "changed-checker"]
)
def test_project_setup_cannot_mix_private_toolchains(installed, monkeypatch, replace):
    from agent import leantool

    root, binary = installed
    file = root / "Main.lean"

    def setup(command, directory, timeout):
        assert command == ["lake", "env"] and directory == root
        compiler = root / "elsewhere" / "lean"
        if replace:
            (binary / "leanchecker").write_text("changed during setup")
            compiler = binary / "lean"
        return 0, f"LEAN={compiler}\n", ""

    with monkeypatch.context() as context:
        context.setattr(leantool, "run_group", setup)
        message = "toolchain changed" if replace else "different compiler"
        with pytest.raises(leantool.LeanToolError, match=message):
            leantool.open_project(file)
    assert leantool.open_project(file).lean == str(binary / "lean")


def test_project_cache_invalidates_on_private_runtime_change(installed, monkeypatch):
    from agent import leantool

    root, binary = installed
    file = root / "Main.lean"
    project = leantool.open_project(file)
    assert leantool.open_project(file) is project
    for name in (
        "bin/lake",
        "bin/lean",
        "bin/leanchecker",
        "lib/lean/Init.olean",
        "lib/lean/Std.olean",
        "PROVER-ARCHIVE",
    ):
        before = leantool.build_state(root)
        item = binary.parent / name
        copy = item.with_name(name.split("/")[-1] + ".new")
        copy.write_bytes(item.read_bytes())
        copy.chmod(item.stat().st_mode)
        copy.replace(item)
        assert leantool.build_state(root) != before
        newer = leantool.open_project(file)
        assert newer is not project
        project = newer
    before = leantool.build_state(root)
    monkeypatch.setenv("PROVER_CONFIG_DIR", str(root / "empty-config"))
    assert leantool.build_state(root) != before
    with pytest.raises(leantool.LeanToolError):
        leantool.open_project(file)


def test_changed_runtime_gets_a_different_inspection_cache(installed, monkeypatch):
    from agent import leantool

    root, binary = installed
    project = leantool.open_project(root / "Main.lean")
    monkeypatch.setattr(leantool, "_compile_tool", lambda _, home: home)
    home = leantool._tool_dir(project)
    assert home == leantool._tool_dir(project)
    for path in (binary / "lean", binary.parent / "lib/lean/Init.olean"):
        path.write_text("updated fixture")
        project = leantool.open_project(root / "Main.lean")
        updated = leantool._tool_dir(project)
        assert updated != home
        home = updated


def test_lsp_selects_the_same_private_tools_without_changing_process_path(
    installed, monkeypatch
):
    from agent import lsp

    root, binary = installed
    previous = os.environ["PATH"]
    launches = []

    def record(command, **options):
        launches.append((command, options["env"]))
        raise OSError("preview only")

    monkeypatch.setattr(lsp.subprocess, "Popen", record)
    server = lsp.LeanLSP(root, root / "Main.lean")
    assert not server.open_file()
    [(command, env)] = launches
    assert command == ["lake", "env", "lean", "--server"]
    assert env["PATH"].split(os.pathsep) == [str(binary), previous]
    assert "PROVER_CONFIG_DIR" not in env and "SYNTHETIC_PRIVATE_SETTING" not in env
    assert os.environ["PATH"] == previous


def test_skip_untrusted_or_malformed_pins(tmp_path):
    pin = tmp_path / "lean-toolchain"
    assert read_pin(tmp_path) == ""
    pin.write_bytes(b"\xff")
    assert read_pin(tmp_path) == ""
    pin.write_text(PIN + " " * 600)
    assert read_pin(tmp_path) == ""
    pin.unlink()
    pin.symlink_to(CORE / "lean/lean-toolchain")
    assert read_pin(tmp_path) == ""
