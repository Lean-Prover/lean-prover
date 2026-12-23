"""A tiny Lake project without Mathlib, for tests that run the real Lean.

Tests using it are skipped when the pinned toolchain is not installed: they
never download one.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

TOOLCHAIN = (Path(__file__).resolve().parent.parent / "lean" / "lean-toolchain").read_text().strip()


def _elan_home() -> Path:
    import pwd

    # HOME may point at a scratch folder during tests; elan lives in the real one.
    return Path(os.environ.get("ELAN_HOME") or Path(pwd.getpwuid(os.getuid()).pw_dir) / ".elan")


def lean_available() -> bool:
    folder = TOOLCHAIN.replace("/", "--").replace(":", "---")
    return shutil.which("lake") is not None and (_elan_home() / "toolchains" / folder).is_dir()


needs_lean = pytest.mark.skipif(not lean_available(), reason=f"{TOOLCHAIN} is not installed")


def make_project(root: Path) -> Path:
    """A built project with one library file, `Demo.Basic`."""
    os.environ["ELAN_HOME"] = str(_elan_home())
    (root / "Demo").mkdir(parents=True)
    (root / "lakefile.toml").write_text(
        'name = "demo"\ndefaultTargets = ["Demo"]\n\n[leanOptions]\nautoImplicit = false\n\n'
        '[[lean_lib]]\nname = "Demo"\n')
    (root / "lean-toolchain").write_text(TOOLCHAIN + "\n")
    (root / "Demo" / "Basic.lean").write_text("def Demo.twice (n : Nat) : Nat := n + n\n")
    (root / "Demo.lean").write_text("import Demo.Basic\n")
    subprocess.run(["lake", "build"], cwd=root, check=True, capture_output=True, timeout=300)
    return root
