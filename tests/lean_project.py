"""A tiny Lake project without Mathlib, for tests that run the real Lean.

Tests using it are skipped when the pinned toolchain is not installed: they
never download one.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from agent.proofkit.toolchain import TOOLS, managed_bin

TOOLCHAIN = (Path(__file__).resolve().parent.parent / "lean" / "lean-toolchain").read_text().strip()


def _elan_home() -> Path:
    import pwd

    # HOME may point at a scratch folder during tests; elan lives in the real one.
    return Path(os.environ.get("ELAN_HOME") or Path(pwd.getpwuid(os.getuid()).pw_dir) / ".elan")


def _installed() -> Path | None:
    """Choose only a complete, already installed release. Never execute Elan proxies."""
    folder = TOOLCHAIN.replace("/", "--").replace(":", "---")
    candidates = [managed_bin(TOOLCHAIN), _elan_home() / "toolchains" / folder / "bin"]
    if lean := shutil.which("lean"):
        candidates.append(Path(lean).resolve().parent)
    elan = shutil.which("elan")
    for binary in candidates:
        if not binary or not all((binary / name).is_file() and os.access(binary / name, os.X_OK) for name in TOOLS):
            continue
        try:
            if any((binary / name).resolve().name == "elan" or
                   (elan and (binary / name).samefile(elan)) for name in TOOLS):
                continue
            version = subprocess.run([binary / "lean", "--version"], check=True, capture_output=True,
                                     text=True, timeout=10).stdout
            if re.search(r"\bversion " + re.escape(TOOLCHAIN.split(":v")[-1]) + r"[, )]", version):
                return binary
        except (OSError, subprocess.SubprocessError):
            continue
    return None


_BINARY = _installed()


def lean_available() -> bool:
    return _BINARY is not None


needs_lean = pytest.mark.skipif(not lean_available(), reason=f"{TOOLCHAIN} needs lean, lake and leanchecker")


def make_project(root: Path) -> Path:
    """A built project with one library file, `Demo.Basic`."""
    if _BINARY is None:
        raise RuntimeError(f"{TOOLCHAIN} needs lean, lake and leanchecker")
    os.environ["ELAN_HOME"] = str(_elan_home())
    entries = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p != str(_BINARY)]
    os.environ["PATH"] = os.pathsep.join([str(_BINARY), *entries])
    (root / "Demo").mkdir(parents=True)
    (root / "lakefile.toml").write_text(
        'name = "demo"\ndefaultTargets = ["Demo"]\n\n[leanOptions]\nautoImplicit = false\n\n'
        '[[lean_lib]]\nname = "Demo"\n')
    (root / "lean-toolchain").write_text(TOOLCHAIN + "\n")
    (root / "Demo" / "Basic.lean").write_text("def Demo.twice (n : Nat) : Nat := n + n\n")
    (root / "Demo.lean").write_text("import Demo.Basic\n")
    subprocess.run(["lake", "build"], cwd=root, check=True, capture_output=True, timeout=300)
    return root
