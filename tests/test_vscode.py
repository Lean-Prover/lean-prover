"""The VS Code extension in editors/vscode, tested by Node with a stand-in for the editor."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

EXTENSION = Path(__file__).parents[1] / "editors" / "vscode"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")
def test_extension() -> None:
    done = subprocess.run(["node", "--test", "extension.test.js"], cwd=EXTENSION, capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stdout[-6000:]
