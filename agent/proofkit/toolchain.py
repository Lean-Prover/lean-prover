"""Resolve a private installation using the Blood installer's release markers.

This module never downloads, runs or implicitly trusts a project. The marker
identifies the approved distribution. It cannot authenticate later file edits.
The native verifier still has to check the toolchain and the actual proof.
"""

from __future__ import annotations

import os
import platform
from collections.abc import Mapping, MutableMapping
from pathlib import Path

PIN = "leanprover/lean4:v4.33.0"
# Tests compare every row with blood/toolchain.blood and the repository pin.
RELEASES = {
    ("Darwin", "arm64"): (
        "lean-4.33.0-darwin_aarch64",
        "127a31b34c29bb9891ff93ffa22589f40e1732518ee5dbd2b2b6c1d62ad4f920",
    ),
    ("Linux", "aarch64"): (
        "lean-4.33.0-linux_aarch64",
        "f961a417cba10b6ea0a9d136712d5952813817ffd6680041f09a233526f803a9",
    ),
    ("Linux", "x86_64"): (
        "lean-4.33.0-linux",
        "4b3fb03c29a1e0a253fb1d11f9bae3725f19a0dc6fc09b3ea16d2c9df3349e2c",
    ),
}
TOOLS = ("lean", "lake", "leanchecker")
LIBRARIES = ("Init.olean", "Std.olean")


def archive_for(host: tuple[str, str]) -> tuple[str, str] | None:
    """Match the exact distribution selected by the native installer."""
    release = RELEASES.get(host)
    if release is None:
        return None
    folder, sha256 = release
    suffix = ".zip" if host[0] == "Darwin" else ".tar.zst"
    return folder + suffix, sha256


def layout_files(binary: Path) -> tuple[Path, ...]:
    library = binary.parent / "lib/lean"
    return (*(binary / name for name in TOOLS), *(library / name for name in LIBRARIES))


def complete_layout(binary: Path) -> bool:
    """Inspect one installed tree without running its tools or an Elan proxy.

    A complete layout only establishes availability. Version, provenance and
    actual replay must be checked by the caller before accepting a result.
    """
    if not binary.is_absolute():
        return False
    files = layout_files(binary)
    try:
        if any(
            not path.is_file() or path.resolve(strict=True) != path for path in files
        ):
            return False
        if not all(os.access(binary / name, os.X_OK) for name in TOOLS):
            return False
        records = [path.stat() for path in files]
        return all(item.st_size > 0 for item in records) and len(
            {(item.st_dev, item.st_ino) for item in records}
        ) == len(records)
    except (OSError, RuntimeError, ValueError):
        return False


def read_pin(root: Path) -> str:
    path = root / "lean-toolchain"
    try:
        if not path.is_symlink() and path.is_file() and path.stat().st_size <= 512:
            return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        pass
    return ""


def managed_bin(
    pin: str, env: Mapping[str, str] | None = None, host: tuple[str, str] | None = None
) -> Path | None:
    """Return a directory only for a complete, matching private release."""
    env = os.environ if env is None else env
    release = RELEASES.get(host or (platform.system(), platform.machine()))
    if pin != PIN or not release:
        return None
    location = env.get("PROVER_CONFIG_DIR")
    if not location:
        if not env.get("HOME"):
            return None
        location = str(Path(env["HOME"]) / ".prover")
    base = Path(location)
    if not base.is_absolute() or any(
        char in location for char in (":", "\n", "\r", "\0")
    ):
        return None
    folder, sha = release
    home = base / "toolchains" / folder
    binary = home / "bin"
    stamp = home / "PROVER-ARCHIVE"
    try:
        if binary.resolve(strict=True) != binary or stamp.is_symlink():
            return None
        if (
            not stamp.is_file()
            or stamp.stat().st_size > 128
            or stamp.read_text(encoding="ascii").strip() != sha
        ):
            return None
    except (OSError, RuntimeError, UnicodeError):
        return None
    return binary if complete_layout(binary) else None


def prepend_private(env: MutableMapping[str, str], pin: str) -> bool:
    """Modify only the supplied child environment. Keep system PATH as fallback."""
    private = managed_bin(pin, env)
    if private is None:
        return False
    entries = [
        p for p in env.get("PATH", "").split(os.pathsep) if p and p != str(private)
    ]
    env["PATH"] = os.pathsep.join([str(private), *entries])
    return True
