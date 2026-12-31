"""Self-updater — Tau updater.py port (Tau 37a9e43 src/tau_coding/updater.py), lean-adapted.

Installs the latest ``lean-prover`` (or a pinned version) by upgrading the
package with whichever Python tool is available (uv > pipx > pip). The
updater never restarts the process; it prints the command the user ran and
reports the exit code.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass

from .version import current_version

DEFAULT_PACKAGE_NAME = "lean-prover"
# Nobody owns this name on PyPI yet, so anyone could register it and have this
# command install their code. Set to True only once the project publishes there.
PUBLISHED_ON_PYPI = False
_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.+-]*$")


@dataclass(frozen=True, slots=True)
class UpdateResult:
    ok: bool
    command: str
    returncode: int
    output: str


def _detect_installer() -> list[str]:
    """Prefer uv > pipx > pip; return the base command to upgrade with."""
    if shutil.which("uv"):
        return ["uv", "pip", "install", "--python", sys.executable, "--upgrade"]
    if shutil.which("pipx"):
        return ["pipx", "upgrade"]
    return [sys.executable, "-m", "pip", "install", "--upgrade"]


def run_updater(
    package: str = DEFAULT_PACKAGE_NAME,
    *,
    version: str | None = None,
    dry_run: bool = False,
) -> UpdateResult:
    """Upgrade (or pin) the package; never raises.

    ``dry_run`` shows the command without running it.
    """
    if not _PACKAGE_RE.match(package):
        return UpdateResult(ok=False, command="", returncode=2, output=f"invalid package name: {package!r}")
    if version is not None and not _VERSION_RE.match(version):
        return UpdateResult(ok=False, command="", returncode=2, output=f"invalid version spec: {version!r}")

    target = package if version is None else f"{package}=={version}"
    installer = _detect_installer()

    # pipx upgrades by package name only; version pinning requires `pipx install --force`
    if installer[0] == "pipx":
        command = [*installer, package] if version is None else ["pipx", "install", "--force", target]
    else:
        command = [*installer, target]

    cmd_str = shlex.join(command)
    if dry_run:
        return UpdateResult(ok=True, command=cmd_str, returncode=0, output="(dry run)")

    if not PUBLISHED_ON_PYPI:
        return UpdateResult(ok=False, command="", returncode=2,
                            output="lean-prover is not published on PyPI. Update your checkout with git pull instead.")

    from .provider_config import offline

    if offline():
        return UpdateResult(ok=False, command="", returncode=2, output="offline mode")
    current = current_version()
    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, timeout=300, check=False
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return UpdateResult(ok=False, command=cmd_str, returncode=-1, output=str(exc))

    after = current_version()
    changed = after != current
    out_lines = (proc.stdout or "").strip().splitlines()
    err_text = (proc.stderr or "").strip()
    if proc.returncode != 0 and err_text:
        output = err_text if not out_lines else "\n".join(out_lines[-3:]) + "\n" + err_text
    else:
        output = "\n".join(out_lines[-5:]) if out_lines else err_text
    return UpdateResult(
        ok=proc.returncode == 0,
        command=cmd_str,
        returncode=proc.returncode,
        output=output or f"ran as {'upgrade' if changed else 'no-op'}: {current} -> {after}",
    )
