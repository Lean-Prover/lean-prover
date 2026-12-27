"""Locate bundled data in a checkout or installed distribution."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .paths import ProverPaths

_package = Path(__file__).resolve().parent
ROOT = _package / "_bundled" if (_package / "_bundled").is_dir() else _package.parent


def lean_workspace() -> Path:
    if ROOT == _package.parent:
        return ROOT / "lean"
    version = (ROOT / "lean/lean-toolchain").read_text().strip().split(":")[-1]
    return ProverPaths().config_dir / "lean" / version


def initialize(destination: Path | None = None) -> Path:
    """Install a fresh project. Never overwrite an existing checkout."""
    root = (destination or lean_workspace()).absolute()
    if root.exists():
        if destination or not (root / "lakefile.toml").is_file():
            raise ValueError(f"destination exists: {root}")
        return root
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json",
                     "src/Prover.lean", "src/ProverSupport/ProverSupport.lean", "src/Physics/Dimension.lean"):
            target = Path(tmp, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / "lean" / name, target)
        Path(tmp).rename(root)
    return root


def demo(destination: Path) -> Path:
    """A dependency-free Lake workspace for human and agent handoff."""
    root = destination.absolute()
    if root.exists() or root.is_symlink():
        raise ValueError(f"destination exists: {root}")
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        folder = Path(tmp)
        shutil.copyfile(ROOT / "lean/lean-toolchain", folder / "lean-toolchain")
        (folder / "lakefile.toml").write_text(
            'name = "prover_example"\ndefaultTargets = ["Demo"]\n\n[[lean_lib]]\nname = "Demo"\n', encoding="utf-8")
        (folder / "Ready.lean").write_text("theorem ready : True := by trivial\n", encoding="utf-8")
        (folder / "Demo.lean").write_text("import Demo.Second\n", encoding="utf-8")
        for name in ("Demo", "Spec"):
            library = folder / name
            library.mkdir()
            (library / "First.lean").write_text(
                "theorem leftSide (n : Nat) : 0 + n = n := by\n  sorry\n", encoding="utf-8")
            (library / "Second.lean").write_text(
                "import Demo.First\n\ntheorem rightSide (n : Nat) : 0 + n + 0 = n := by\n  sorry\n", encoding="utf-8")
        (folder / "AGENTS.md").write_text("""# Prover example

Run `lake build` first. The two warnings about missing proofs are expected.
Test your connection with `prover connect mcp --check-file Ready.lean --offline`.
Use `prover capabilities --json` to discover tools. Inspect each gap under Demo,
try tactics, then propose changes with `prover project Demo --fill --no-model --offline`.
Use `--resume` if a checkpoint already exists. Leave Spec unchanged.

Review the proposed changes together with `prover review --project prover-project.json`.
Wait for human approval before applying them. After approval use the same command
with `--apply`, then run `lake build`. Check both files against Spec with
`prover connect mcp --check-file Demo/First.lean --against Spec/First.lean --offline`
and the corresponding command for Second. Only report the proofs as verified
when the file checks return verified and the kernel replay succeeded.
""", encoding="utf-8")
        (folder / ".gitignore").write_text(".lake/\nprover-project.json\n", encoding="utf-8")
        folder.rename(root)
    return root
