"""Lean 4 toolchain interface: build + diagnostic parsing."""

from __future__ import annotations

import os
import re
import signal
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .proofkit.toolchain import TOOLS, prepend_private, read_pin

DIAG_RE = re.compile(
    r"^(?P<file>.+?\.lean):(?P<line>\d+):(?P<col>\d+):\s*(?P<sev>\w+)(?:\([\w.]+\))?:\s*(?P<msg>.*)$"
)

# Lean quotes the marker differently across versions ('sorry' vs `sorry`).
SORRY_WARNING_RE = re.compile(r"declaration uses [`']sorry[`']")


def has_sorry_warning(output: str) -> bool:
    """True when the output reports an unproven `sorry` declaration."""
    return bool(SORRY_WARNING_RE.search(output))


_CODE_TOKEN_RE = re.compile(
    r'''r(?P<raw>#+)"[\s\S]*?"(?P=raw)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])'|«[^»]*»|--[^\n]*|/-''')
_BLOCK_COMMENT_RE = re.compile(r"/-|-/")


def mask_comments(text: str, *, literals: bool = False) -> str:
    """Blank comments and optionally literals and quoted names, preserving offsets."""
    out, i, depth, opened = list(text), 0, 0, 0

    def blank(start: int, stop: int) -> None:
        out[start:stop] = [c if c == "\n" else " " for c in text[start:stop]]

    while m := (_BLOCK_COMMENT_RE if depth else _CODE_TOKEN_RE).search(text, i):
        i = m.end()
        if m[0] == "/-":
            opened = opened if depth else m.start()
            depth += 1
        elif m[0] == "-/":
            depth -= 1
            if not depth:
                blank(opened, i)
        elif m[0].startswith("--") or literals:
            blank(m.start(), i)
    if depth:
        blank(opened, len(text))
    return "".join(out)


def has_gap(text: str) -> bool:
    """Is there a `sorry` in the code itself?"""
    return re.search(r"(?<![\w.])sorry(?![\w'.])", mask_comments(text, literals=True)) is not None


_THEOREM = re.compile(r"(?<![\w.'])(?:theorem|lemma|example)(?![\w'])")
_ASSIGNMENT = re.compile(r"(?<![\w.'])(?:letI?|haveI?)(?![\w'])|:=|[(){}\[\]⦃⦄⟨⟩]")


def declaration_assignment(text: str, start: int = 0) -> int | None:
    """Find the target's assignment, leaving binder defaults and local bindings in its type.

    This is only a source selection helper. Lean independently elaborates the
    selected signature and the candidate before any proof can be accepted.
    """
    code = mask_comments(text, literals=True)
    depth = bindings = 0
    for token in _ASSIGNMENT.finditer(code, start):
        word = token[0]
        if word in "([{⦃⟨":
            depth += 1
        elif word in ")]}⦄⟩":
            depth -= 1
            if depth < 0:
                return None
        elif depth == 0:
            if word != ":=":
                bindings += 1
            elif bindings:
                bindings -= 1
            else:
                return token.start()
    return None


def split_signature(statement: str) -> str:
    """Keep the full scaffold and target type, dropping only the target proof."""
    source = statement.strip()
    start = 0
    for declaration in _THEOREM.finditer(mask_comments(source, literals=True)):
        start = declaration.end()
    end = declaration_assignment(source, start)
    # An appended proof must never become part of a trailing line comment.
    end = len(mask_comments(source[:end]).rstrip())
    return source[:end] + " := by"


# ---- sandboxing (leanprover/comparator + lean-workbench pattern) ----
# LLM-generated Lean is arbitrary code the harness executes. PROVER_SANDBOX
# wraps every compile in a restricted profile: filesystem read-only except
# the project .lake dir, no network (bwrap), private /tmp. Opt-in because it
# needs bubblewrap or landrun installed. Strict mode requires bubblewrap.

_warned_missing: set[str] = set()


def child_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Pass toolchain paths and locale to project code, keeping credentials out.

    Providers may read keys from arbitrary environment variables, so a list of
    key names to strip would not suffice.
    """
    safe = {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LC_ALL", "LC_CTYPE",
        "TEMP", "TMP", "TMPDIR", "SystemRoot", "WINDIR", "PATHEXT", "COMSPEC", "USERPROFILE",
        "ELAN_HOME", "ELAN_TOOLCHAIN", "ELAN_RECURSION_COUNT", "LEAN", "LEAN_PATH",
        "LEAN_SRC_PATH", "LEAN_SYSROOT", "LEAN_AR", "LEAN_CC", "LEAN_NUM_THREADS",
        "LAKE", "LAKE_HOME", "LAKE_PKG_URL_MAP", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
    }
    source = os.environ if env is None else env
    return {key: value for key, value in source.items() if key in safe}


def strict_sandbox() -> bool:
    return os.environ.get("PROVER_SANDBOX", "").strip().lower() == "strict"


def project_env(root: Path, sandbox: str | None = None) -> dict[str, str]:
    """Select the installed tools for this project in the child's filtered PATH.

    The strict profile has its own visible toolchain. Keep its mounts and
    selection unchanged. Never change the parent environment.
    """
    if strict_sandbox() or (sandbox or "").strip().lower() == "strict":
        return child_env()
    env = dict(os.environ)
    prepend_private(env, read_pin(root))
    return child_env(env)


def _strict_command(cmd: list[str], cwd: Path) -> list[str]:
    """An offline namespace with a read-only project and writable build areas."""
    import shutil

    executable = shutil.which("bwrap")
    if not executable:
        raise OSError("PROVER_SANDBOX=strict requires bubblewrap (bwrap). No command was run.")
    root = cwd.resolve(strict=True)
    if root in (Path("/"), Path.home().resolve()):
        raise OSError("strict sandbox needs a project directory below the filesystem or home root")
    wrapper = [executable, "--unshare-all", "--new-session", "--die-with-parent", "--cap-drop", "ALL",
               "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--setenv", "TMPDIR", "/tmp"]
    elan = Path(os.environ.get("ELAN_HOME") or Path.home() / ".elan").absolute()
    for folder in (Path("/usr"), Path("/bin"), Path("/sbin"), Path("/lib"), Path("/lib64"),
                   Path("/etc/ld.so.cache"), elan, Path(__file__).resolve().parent / "leantools", root):
        if folder.exists():
            wrapper += ["--ro-bind", str(folder), str(folder)]
    for name in (".lake", "tmp"):
        folder = root / name
        if folder.is_symlink():
            raise OSError(f"strict sandbox refuses a symlink for {folder}")
        folder.mkdir(exist_ok=True)
        wrapper += ["--bind", str(folder), str(folder)]
    return [*wrapper, "--chdir", str(root), "--", *cmd]


def _warn_once(tool: str) -> None:
    if tool not in _warned_missing:
        _warned_missing.add(tool)
        import sys

        print(f"[sandbox warn] PROVER_SANDBOX={tool} requested but `{tool}` "
              "is not installed — running unsandboxed.", file=sys.stderr)


def sandbox_cmd(cmd: list[str], cwd: Path, mode: str | None = None) -> list[str]:
    """Prefix cmd with the configured sandbox wrapper (plain list transform).

    Strict mode never falls back, even when a helper requests a bypass.
    """
    mode = (mode if mode is not None else os.environ.get("PROVER_SANDBOX", "")).strip().lower()
    if mode == "strict" or strict_sandbox():
        return _strict_command(cmd, cwd)
    if not mode or mode in ("off", "0", "none"):
        return cmd
    import shutil

    lake_dir = cwd / ".lake"
    if mode == "bwrap" or (mode == "auto" and shutil.which("bwrap")):
        if not shutil.which("bwrap"):
            _warn_once("bwrap")
            return cmd
        tmp_dir = cwd / "tmp"
        if cwd.is_dir():
            lake_dir.mkdir(exist_ok=True)
            tmp_dir.mkdir(exist_ok=True)
        binds = [
            "--bind", str(lake_dir), str(lake_dir),
            "--bind", str(tmp_dir), str(tmp_dir),
        ]
        return [
            "bwrap",
            # Later mounts win: the root goes first or it hides /dev and /proc.
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--ro-bind", str(cwd), str(cwd),
            # writes: build artifacts + our tmp probe files only
            *binds,
            "--unshare-net",
            "--die-with-parent",
            *cmd,
        ]
    if mode == "landrun" or (mode == "auto" and shutil.which("landrun")):
        if not shutil.which("landrun"):
            _warn_once("landrun")
            return cmd
        return [
            "landrun",
            "--allow-read", "/",
            "--allow-write", str(lake_dir),
            "--allow-write", str(cwd / "tmp"),
            "--",
            *cmd,
        ]
    else:
        # auto requested but neither bwrap nor landrun is installed: degrade
        # to direct execution, but say so — never silently run unsandboxed.
        import sys

        if "auto" not in _warned_missing:
            _warned_missing.add("auto")
            print("[sandbox warn] PROVER_SANDBOX=auto but neither `bwrap` nor "
                  "`landrun` is installed — running unsandboxed.",
                  file=sys.stderr)
    return cmd


@dataclass
class Diagnostic:
    file: str
    line: int
    col: int
    severity: str
    message: str
    detail: str = ""  # the lines below it: types, goal state


_patience = 3.0


def busy() -> float:
    """How much longer work may take while other programs use the processor.

    Limits in seconds are meant for the work itself. Without this, what can be
    proved would depend on what else the machine is doing. Somebody is usually
    waiting, so it is 3 at most; see :func:`patient`."""
    try:
        return min(_patience, max(1.0, os.getloadavg()[0] / (os.cpu_count() or 1)))
    except (OSError, AttributeError):       # not on this system
        return 1.0


@contextmanager
def patient(limit: float = 12.0) -> Iterator[None]:
    """For benchmarks: nobody waits for one proof, and the score must not depend on the load."""
    global _patience
    before, _patience = _patience, limit
    try:
        yield
    finally:
        _patience = before


def run_group(cmd: list[str], cwd: Path, timeout: float, env: dict[str, str] | None = None,
              sandbox: str | None = None) -> tuple[int, str, str]:
    """Run cmd in a new process group; on timeout KILL the whole group.

    subprocess.run(timeout=...) only kills the direct child — grandchildren
    (lake spawns lean) keep stdout open, so its internal drain hangs forever.
    Running in its own session and using killpg() avoids that. The timeout
    grows while the machine is busy.
    Returns (exit code, stdout, stderr); the code is -1 when cmd never
    started or ran out of time.
    """
    timeout *= busy()
    child = project_env(cwd, sandbox) if env is None and cmd and cmd[0] in TOOLS else child_env(env)
    try:
        proc = subprocess.Popen(
            sandbox_cmd(cmd, cwd, sandbox),
            cwd=cwd,
            env=child,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        if strict_sandbox() or sandbox == "strict":
            return -1, "", f"(strict sandbox failed: {exc})"
        # Missing `lake`/sandbox wrapper (or the sandbox refused to launch):
        # degrade to a failure result instead of killing the whole run.
        return -1, "", f"(failed to launch: {exc})"
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return (proc.returncode, (stdout or b"").decode(errors="replace"),
                (stderr or b"").decode(errors="replace"))
    except subprocess.TimeoutExpired:
        kill_group(proc)
        try:
            proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            proc.wait()
        return -1, "", f"(process group killed: timeout after {timeout:.0f}s)"
    except BaseException:
        # Ctrl-C reaches only our own group, so Lean would keep running.
        kill_group(proc)
        raise


def kill_group(proc: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(proc.pid)
        if pgid > 0 and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _run_group(cmd: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    """Like run_group, with both output streams joined."""
    code, stdout, stderr = run_group(cmd, cwd, timeout)
    return code, stdout + stderr


def build(lean_dir: Path, timeout: int = 120) -> tuple[bool, str]:
    """Run `lake build` in lean_dir.

    Returns (proved, raw_output). proved means: exit code 0 AND no
    declaration uses 'sorry' (lake treats sorry as a warning, not an error,
    so exit code alone is not enough).
    """
    returncode, output = _run_group(["lake", "build"], lean_dir, timeout)
    proved = returncode == 0 and not has_sorry_warning(output)
    return proved, output


def check_file(lean_file: Path, lean_dir: Path, timeout: int = 60) -> tuple[bool, str]:
    """Run `lake env lean` on a single file for fast, isolated verification.

    Uses `lake env` to set up the correct package environment (Mathlib, etc.).
    Returns (proved, raw_output). proved means: exit code 0 AND no
    declaration uses 'sorry'.
    """
    returncode, output = _run_group(["lake", "env", "lean", str(lean_file)], lean_dir, timeout)
    proved = returncode == 0 and not has_sorry_warning(output)
    return proved, output


def compile_only(lean_file: Path, lean_dir: Path, timeout: int = 60) -> tuple[int, str]:
    """Check a file is well-formed without requiring the proof to close.

    Unlike check_file, a trailing 'sorry' is tolerated (exit code 0): we only
    care that the file parses and the declaration type-checks.
    Returns (returncode, output).
    """
    return _run_group(["lake", "env", "lean", str(lean_file)], lean_dir, timeout)


def parse_diagnostics(output: str) -> list[Diagnostic]:
    diags = []
    for line in output.splitlines():
        m = DIAG_RE.match(line.strip())
        if m:
            diags.append(
                Diagnostic(
                    file=m.group("file"),
                    line=int(m.group("line")),
                    col=int(m.group("col")),
                    severity=m.group("sev"),
                    message=m.group("msg").strip(),
                )
            )
        elif diags and len(diags[-1].detail) < 1500:
            diags[-1].detail += line.rstrip() + "\n"
    return diags


def _diag_priority(d: Diagnostic) -> int:
    """Fix-order rank (leanprover/skills lean-proof convention):
    0 syntax, 1 other errors, 2 unsolved goals, 3 warnings."""
    if d.severity != "error":
        return 3
    msg = d.message.lower()
    if "unsolved goals" in msg:
        return 2
    if "syntax" in msg or "expected" in msg:
        return 0
    return 1


def error_report(lean_dir: Path, output: str, max_diags: int = 8, context: int = 4) -> str:
    """Human/LLM-readable error report with surrounding source context.

    Diagnostics are shown in fix-priority order (syntax first, warnings last)
    so the model sees the root cause before the cascade it produced.
    """
    diags = [d for d in parse_diagnostics(output) if d.severity in ("error", "warning")]
    if not diags:
        return output.strip()[-4000:]  # fallback: raw tail

    diags.sort(key=_diag_priority)  # stable: original order kept within a rank
    lines_out = []
    for d in diags[:max_diags]:
        lines_out.append(f"{d.file}:{d.line}:{d.col}: {d.severity}: {d.message}")
        if d.detail.strip():
            lines_out.append(d.detail.rstrip())
        src = lean_dir / d.file
        if src.exists():
            try:
                src_lines = src.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                src_lines = []
            if src_lines:
                lo = max(0, d.line - 1 - context)
                hi = min(len(src_lines), d.line + context)
                for i in range(lo, hi):
                    marker = ">" if i == d.line - 1 else " "
                    lines_out.append(f"{marker} {i + 1:4d} | {src_lines[i]}")
        lines_out.append("")
    return "\n".join(lines_out)
