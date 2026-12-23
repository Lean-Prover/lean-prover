#!/usr/bin/env python3
"""Import standard theorem-proving benchmarks into prover format.

Supported sources:

* **MiniF2F** Lean 4 port (https://github.com/yangky11/miniF2F-lean4):
  ``theorem ... := by sorry`` with a uniform preamble
  (``set_option maxHeartbeats 0`` + ``open BigOperators ...``).
* **PutnamBench** (https://github.com/trishullab/PutnamBench): 672 Putnam
  problems in ``lean4/src/putnam_<year>_<a|b><n>.lean``. 346 of them ask for a
  value: ``abbrev putnam_*_solution := sorry``, with the official answer in the
  comment below. We fill that answer in: nothing can be proved about a ``sorry``.
* **FormalQualBench** (https://github.com/math-inc/FormalQualBench): 23
  graduate-qualifying theorems, one ``theorem MainTheorem`` per
  ``FormalQualBench/<Name>/Main.lean`` with expert scaffolding definitions
  (namespaces preserved; theorem renamed to ``prover_MainTheorem``).

Every imported statement is re-checked against the *pinned* Mathlib in
``../lean`` (our toolchain, Lean v4.33.0 — PutnamBench pins v4.27.0 and
FormalQualBench pins v4.28.0), so a statement that no longer type-checks on
our stack is flagged ``"compiles": false`` with the first diagnostics, instead
of being silently dropped. That keeps the benchmark honest: scores are only
meaningful over the subset that compiles on our pinned Mathlib. Our file header
opens `Nat` and `Finset`, which the originals do not always do, so Lean also
confirms that both versions of a statement mean the same.

Usage::

    python benchmark/import_standard.py minif2f \
        --src <dir containing MiniF2F/> --split test --verify
    python benchmark/import_standard.py putnam \
        --src <PutnamBench checkout> --verify
    python benchmark/import_standard.py formalqual \
        --src <FormalQualBench checkout> --verify
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import fill, lean, leantool
from agent.loop import HEADER, LEAN_DIR

SORRY = " := by\n  sorry"
# As in the projects the problems come from: a name that no longer exists is an
# error, and not silently a new variable.
STRICT = "set_option autoImplicit false\n"
NAME_RE = re.compile(r"^theorem\s+([A-Za-z0-9_']+)")
VERIFY_TAG = "minif2f_import"


def _strip_block_comment_delta(line: str, depth: int) -> tuple[bool, int]:
    """Track nested Lean ``/- ... -/`` block comments; return (skip_line, new_depth)."""
    i = 0
    n = len(line)
    started_in_comment = depth > 0
    saw_code = False
    while i < n:
        if line[i:i + 2] == "/-":
            depth += 1
            i += 2
            continue
        if depth > 0 and line[i:i + 2] == "-/":
            depth -= 1
            i += 2
            continue
        if depth == 0 and not line[i].isspace():
            saw_code = True
        i += 1
    skip = (started_in_comment and not saw_code) or (depth > 0 and not saw_code) or (
        not saw_code and ("/-" in line or "-/" in line)
    )
    return skip, depth


def parse_problem_file(path: Path) -> dict:
    """Parse one MiniF2F problem file into prover-format problem dict.

    Keeps the preamble (set_option / open) so the statement type-checks with
    our header; drops ``import`` lines (re-added by the agent header) and any
    comment lines. Renames the theorem with the ``prover_`` prefix to mirror
    gen_problems.py and guarantee no collision with a Mathlib declaration.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    th_idx = [i for i, ln in enumerate(lines) if ln.strip().startswith("theorem ")]
    if len(th_idx) != 1:
        raise ValueError(f"{path.name}: expected exactly one theorem, found {len(th_idx)}")
    th_idx = th_idx[0]

    preamble = []
    comment_depth = 0
    for ln in lines[:th_idx]:
        skip, comment_depth = _strip_block_comment_delta(ln, comment_depth)
        if skip:
            continue
        s = ln.strip()
        if not s or s.startswith(("import ", "--")):
            continue
        preamble.append(s)

    sig_lines = [ln.rstrip() for ln in lines[th_idx:]]

    m = NAME_RE.match(sig_lines[0].strip())
    if not m:
        raise ValueError(f"{path.name}: cannot parse theorem name from {sig_lines[0]!r}")
    name = m.group(1)

    sig = "\n".join(sig_lines)
    if ":=" not in sig:
        raise ValueError(f"{path.name}: theorem signature missing ':='")
    sig = _cut_at_proof(sig)
    sig = sig.replace(f"theorem {name}", f"theorem prover_{name}", 1)

    parts = []
    if preamble:
        parts.append("\n".join(preamble))
    parts.append(sig + SORRY)

    return {
        "id": f"minif2f_{name}",
        "difficulty": "",  # filled in by import_minif2f
        "statement": "\n\n".join(parts),
        "source": "minif2f",
        "source_name": name,
    }


def import_minif2f(src_dir: Path, split: str, limit: int | None = None) -> list[dict]:
    """Import every problem in ``<src_dir>/MiniF2F/<Split>/*.lean``."""
    subdir = src_dir / "MiniF2F" / split.capitalize()
    if not subdir.is_dir():
        raise FileNotFoundError(f"expected split directory at {subdir}")
    files = sorted(subdir.glob("*.lean"))
    if limit is not None:
        files = files[:limit]
    problems = []
    for f in files:
        p = parse_problem_file(f)
        p["difficulty"] = f"minif2f_{split}"
        problems.append(p)
    return problems


# ---------------------------------------------------------------- PutnamBench

PUTNAM_FILE_RE = re.compile(r"^putnam_(\d{4})_[ab](\d+)$")


def _cut_at_proof(text: str) -> str:
    """Text before the ``:=`` that opens the ``sorry`` proof; a ``let x := …`` inside the statement is not it."""
    m = re.search(r":=\s*(?:by\b\s*)?sorry\b", text)
    return text[: m.start() if m else text.rindex(":=")].rstrip()


# ``abbrev x : T := sorry`` with the answer in a comment on the next line.
ANSWER_RE = re.compile(r":=\s*sorry[ \t]*\n[ \t]*--[ \t]*(\S[^\n]*)")
# Only with the answer does it matter whether Lean can compute it.
ABBREV_RE = re.compile(r"^abbrev (?=putnam_)", re.MULTILINE)


def parse_putnam_file(path: Path) -> dict:
    """Parse one PutnamBench problem file into prover-format problem dict.

    Upstream layout: imports, an optional ``abbrev putnam_*_solution := sorry``
    with the answer in a comment, an informal-statement docstring, and exactly
    one theorem. We drop imports (re-added by the agent header) and the
    docstring, fill in the answer, keep ``open``/``set_option`` lines, rename
    the theorem with the ``prover_`` prefix, and append the canonical sorry.
    """
    text = ANSWER_RE.sub(r":= \1", path.read_text(encoding="utf-8"))
    lines = ABBREV_RE.sub("noncomputable abbrev ", text).splitlines()
    th_idx = [i for i, ln in enumerate(lines) if ln.strip().startswith("theorem ")]
    if len(th_idx) != 1:
        raise ValueError(f"{path.name}: expected exactly one theorem, found {len(th_idx)}")
    th_idx = th_idx[0]

    preamble = []
    comment_depth = 0
    for ln in lines[:th_idx]:
        skip, comment_depth = _strip_block_comment_delta(ln, comment_depth)
        if skip:
            continue
        s = ln.strip()
        if not s or s.startswith(("import ", "--")) or re.match(r"#[a-z]", s):       # not `#{k | ...}`
            continue
        if re.match(r"^(theorem|lemma|example)\s", s):
            raise ValueError(f"{path.name}: unexpected declaration before theorem: {s!r}")
        preamble.append(ln.rstrip())

    sig_lines = [ln.rstrip() for ln in lines[th_idx:]]

    m = NAME_RE.match(sig_lines[0].strip())
    if not m:
        raise ValueError(f"{path.name}: cannot parse theorem name from {sig_lines[0]!r}")
    name = m.group(1)
    if not PUTNAM_FILE_RE.match(name):
        raise ValueError(f"{path.name}: unexpected theorem name {name!r}")

    sig = "\n".join(sig_lines)
    if ":=" not in sig:
        raise ValueError(f"{path.name}: theorem signature missing ':='")
    sig = _cut_at_proof(sig)
    sig = sig.replace(f"theorem {name}", f"theorem prover_{name}", 1)

    parts = []
    if preamble:
        parts.append("\n".join(preamble).strip("\n"))
    parts.append(sig + SORRY)

    year = PUTNAM_FILE_RE.match(name).group(1)
    return {
        "id": name,  # already namespaced: putnam_1962_a2
        "difficulty": f"putnam_{year}",
        "statement": "\n\n".join(parts),
        "source": "putnambench",
        "source_name": name,
    }


def import_putnam(src_dir: Path, limit: int | None = None) -> list[dict]:
    """Import every problem in ``<src_dir>/lean4/src/putnam_*.lean``."""
    subdir = src_dir / "lean4" / "src"
    if not subdir.is_dir():
        raise FileNotFoundError(f"expected lean4/src directory at {subdir}")
    files = sorted(f for f in subdir.glob("putnam_*.lean") if PUTNAM_FILE_RE.match(f.stem))
    if not files:
        raise FileNotFoundError(f"no putnam_*.lean problems found in {subdir}")
    if limit is not None:
        files = files[:limit]
    return [parse_putnam_file(f) for f in files]


# ----------------------------------------------------------- FormalQualBench

FQ_NAME_RE = re.compile(r"^theorem\s+MainTheorem\b")


def parse_formalqual_file(path: Path) -> dict:
    """Parse one FormalQualBench problem into prover-format problem dict.

    Upstream layout: ``FormalQualBench/<Name>/Main.lean`` with scaffolding
    definitions inside ``namespace <Name>`` and exactly one
    ``theorem MainTheorem ... := by sorry``. We drop only ``import`` lines,
    keep every definition in its namespace (the signature references them),
    rename ``MainTheorem`` to ``prover_MainTheorem``, and append the
    canonical sorry.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    th_idx = [i for i, l in enumerate(lines) if FQ_NAME_RE.match(l.strip())]
    if len(th_idx) != 1:
        raise ValueError(f"{path.name}: expected exactly one MainTheorem, found {len(th_idx)}")
    th_idx = th_idx[0]

    preamble = [
        l.rstrip() for l in lines[:th_idx]
        if not l.strip().startswith("import ")
    ]
    while preamble and not preamble[0].strip():
        preamble.pop(0)
    while preamble and not preamble[-1].strip():
        preamble.pop()

    sig_lines = [ln.rstrip() for ln in lines[th_idx:]]

    sig = "\n".join(sig_lines)
    if ":=" not in sig:
        raise ValueError(f"{path.name}: theorem signature missing ':='")
    sig = _cut_at_proof(sig)
    sig = sig.replace("theorem MainTheorem", "theorem prover_MainTheorem", 1)

    parts = []
    if preamble:
        parts.append("\n".join(preamble))
    parts.append(sig + SORRY)

    name = path.parent.name
    if not name or name in (".", ".."):
        raise ValueError(f"{path}: problem dir name not derivable")
    return {
        "id": f"formalqual_{name}",
        "difficulty": "formalqual",
        "statement": "\n\n".join(parts),
        "source": "formalqualbench",
        "source_name": name,
    }


def import_formalqual(src_dir: Path, limit: int | None = None) -> list[dict]:
    """Import every problem in ``<src_dir>/FormalQualBench/<Name>/Main.lean``."""
    subdir = src_dir / "FormalQualBench"
    if not subdir.is_dir():
        raise FileNotFoundError(f"expected FormalQualBench directory at {subdir}")
    files = sorted(subdir.glob("*/Main.lean"))
    if not files:
        raise FileNotFoundError(f"no <Name>/Main.lean problems found in {subdir}")
    if limit is not None:
        files = files[:limit]
    return [parse_formalqual_file(f) for f in files]


# What each of the words means at this point of the file, one line per word.
MEANINGS = """run_cmd do
  for word in [WORDS] do
    let found ← Lean.resolveGlobalName word
    Lean.logInfo s!"means {found.map fun (name, fields) => fields.foldl Lean.Name.str name}"
"""

# Fails unless the theorem says the same in both namespaces, and so does every definition it needs.
SAME = """open Lean Meta in
run_meta do
  let env ← getEnv
  let swap (n : Name) : Name :=      -- some helpers, such as `match_1`, serve both and exist once
    let other := n.replacePrefix `Original `Imported
    if env.contains other then other else n
  let some (theorem_, _) := env.constants.map₂.toList.find? fun (n, _) =>
    (`Original).isPrefixOf n && n.componentsRev.head? == some `NAME | throwError "there is no NAME"
  let mut todo := [theorem_]
  let mut seen : NameSet := {}
  while !todo.isEmpty do
    let n := todo.head!
    todo := todo.tail!
    if seen.contains n then continue
    seen := seen.insert n
    let a ← getConstInfo n
    let b ← getConstInfo (swap n)
    let mut pairs := [(a.type, b.type)]
    match a, b with
    | .defnInfo x, .defnInfo y => pairs := (x.value, y.value) :: pairs
    | .inductInfo x, .inductInfo y =>
      unless x.ctors.map swap == y.ctors do throwError "{n} has other constructors"
      todo := x.ctors ++ todo
    | _, _ => pure ()
    for (x, y) in pairs do
      let renamed ← Core.transform x (post := fun e => return .done <| match e with
        | .const c us => .const (swap c) us
        | .proj s i e => .proj (swap s) i e
        | e => e)
      let y := y.instantiateLevelParams b.levelParams (a.levelParams.map mkLevelParam)
      unless renamed == y || (← isDefEq renamed y) do throwError "{n}:{indentExpr x}\nis now{indentExpr y}"
      todo := x.getUsedConstants.toList.filter (`Original).isPrefixOf ++ todo
"""


def _still_open(text: str) -> str:
    """The `end`s that a text leaves to the end of its file."""
    names: list[str] = []
    for kind, name in re.findall(r"^\s*(?:noncomputable\s+)?(namespace|section|mutual|end)\b[ \t]*([^\s\-]*)",
                                 lean.mask_comments(text), re.MULTILINE):
        if kind != "end":
            names.append(name)
        elif names:
            names.pop()
    return "".join(f"end {name}\n" for name in reversed(names))


def _in_both(original: str, imported: str, program: str = "") -> str:
    """The original as it was, then the imported text below our header, each in its own namespace."""
    imports, _, opened = HEADER.partition("\n\n")
    return (f"{imports}\n\n{STRICT}\nnamespace Original\n{original}\n{program}\n{_still_open(original)}end Original\n\n"
            f"namespace Imported\n{opened}{imported}\n{program}\n{_still_open(imported)}end Imported\n\n")


def _both(original: str, imported: str) -> str:
    """A file that Lean accepts only when both statements mean the same."""
    return _in_both(original, imported) + SAME.replace("NAME", re.findall(r"^theorem\s+([\w']+)", original, re.MULTILINE)[-1])


def spelled_out(statement: str, messages: Callable[[str], list[str]]) -> str:
    """The statement with full names where our header gives a name another meaning, such
    as `range` in a problem that opens `Set`."""
    words = sorted(set(re.findall(r"(?<![\w.'«])[^\W\d][\w']*(?:\.[^\W\d][\w']*)*", lean.mask_comments(statement))))
    program = MEANINGS.replace("WORDS", ", ".join(f"`«{'».«'.join(word.split('.'))}»" for word in words))
    found = [m for m in messages(_in_both(statement, statement, program)) if m.startswith("means ")]
    for word, meant, now in zip(words, found, found[len(words):], strict=False):
        full = re.findall(r"[^\s,\[\]]+", meant)[1:]
        if len(full) == 1 and now != meant and not full[0].startswith("Original."):     # not defined here
            name = full[0] if full[0] != word else f"_root_.{word}"
            statement = "\n".join(line if line.lstrip().startswith("open ") else
                                  re.sub(rf"(?<![\w.']){re.escape(word)}(?![\w'])", name, line)
                                  for line in statement.splitlines())
    if not re.search(r"^open\b.*\bNat\b", statement, re.MULTILINE):      # there `φ` is Euler's function
        statement = re.sub(r"(?<![\w.'«])φ(?![\w'»])", "«φ»", statement)
    return statement


def settle(statement: str, messages: Callable[..., list[str]]) -> tuple[str, str]:
    """The statement, changed where that keeps its meaning below our header, and the errors that are left."""
    def errors(text: str) -> str:
        if error := "\n".join(messages(f"{HEADER}{STRICT}{text}\n", "error")):
            return error
        left = "\n".join(messages(_both(statement, text), "error"))
        return f"not the same as the original: {left}" if left else ""

    if not (error := errors(statement)):
        return statement, ""
    changed = spelled_out(statement, messages)
    if changed == statement or (left := errors(changed)):
        return (statement, error) if changed == statement else (changed, left)
    return changed, ""


def verify(problems: list[dict], lean_dir: Path, timeout: int = 180, parallel: int = 1) -> list[dict]:
    """Type-check every statement against our pinned Mathlib.

    Tolerates ``sorry``: ``compiles`` is true iff Lean reports no error and agrees
    that the statement still means what the original does. Non-compiling entries
    keep their first diagnostics so nothing is silently dropped. Returns a new
    list; input is not mutated.
    """
    # compile_only runs `lake env lean <file>` with cwd=lean_dir, so the
    # per-problem temp file must be absolute (or resolved) — a relative
    # lean_dir otherwise yields a path that doesn't exist from that cwd.
    lean_dir = Path(lean_dir).resolve()
    numbers, stop = itertools.count(1), threading.Event()

    def check(part: list[dict]) -> list[dict]:
        checked = []
        with _loaded_lean(lean_dir, timeout) as messages:
            for p in itertools.takewhile(lambda _: not stop.is_set(), part):
                statement, error = settle(p["statement"], messages)
                first = re.split(r"\n(?=[^\n]*\.lean:\d+)", error)[:3]
                checked.append({**p, "statement": statement, "compiles": not error, "error": "\n".join(first)})
                if (n := next(numbers)) % 25 == 0:
                    print(f"checked {n} of {len(problems)}", flush=True)
        return checked

    pool = ThreadPoolExecutor(parallel)
    checked = list(problems)
    try:
        for i, part in enumerate(pool.map(check, [problems[i::parallel] for i in range(parallel)])):
            checked[i::parallel] = part
    finally:                                # Ctrl-C ends it after the statements in progress
        stop.set()
        pool.shutdown(wait=False)
    return checked


@contextmanager
def _loaded_lean(lean_dir: Path, timeout: int) -> Iterator[Callable[..., list[str]]]:
    """The messages of a text, `info` or `error`. One Lean keeps Mathlib loaded for all
    texts where that is possible, because loading takes longer than most checks."""
    file = lean_dir / "Problem.lean"

    def alone(text: str, severity: str = "info") -> list[str]:
        tmp = lean_dir / "tmp" / f"{VERIFY_TAG}_{threading.get_ident()}.lean"
        tmp.parent.mkdir(exist_ok=True)
        try:
            tmp.write_text(text, encoding="utf-8")
            rc, out = lean.compile_only(tmp, lean_dir, timeout=timeout)
        finally:
            tmp.unlink(missing_ok=True)
        if severity == "error":
            return [] if rc == 0 else [lean.error_report(lean_dir, out)]
        return [re.sub(r"^\S+: info: ", "", line) for line in out.splitlines()]

    try:
        project = leantool.open_project(file) if leantool.find_root(file) == lean_dir else None
    except leantool.LeanToolError:
        project = None
    if project is None:
        yield alone
        return
    with project.workdir() as workdir:
        session = fill.Session(project, dict(leantool.PLAIN_SETUP), workdir, file.name, timeout=timeout)

        def loaded(text: str, severity: str = "info") -> list[str]:
            try:
                found = [m for m in session.scan(text)["messages"] if m["severity"] == severity]
            except leantool.LeanToolError:
                return alone(text, severity)
            return [f"{file.name}:{m['line']}: error: {m['text']}" if severity == "error" else m["text"] for m in found]

        yield loaded


def _write(path: Path, problems: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(json.dumps(problems, indent=2, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save(problems: list[dict], what: str, args: argparse.Namespace) -> int:
    """Check the statements if that was asked for, say how it went, and write them."""
    print(f"parsed {len(problems)} problems ({what})", flush=True)
    if args.verify:
        problems = verify(problems, Path(args.lean_dir), timeout=args.timeout, parallel=args.parallel)
        bad = [p["id"] for p in problems if not p["compiles"]]
        print(f"compile check: {len(problems) - len(bad)}/{len(problems)} type-check on our Mathlib")
        if bad:
            print(f"non-compiling ({len(bad)}): {', '.join(bad[:10])}{' ...' if len(bad) > 10 else ''}")
    _write(Path(args.dest), problems)
    print(f"wrote {args.dest}")
    return 0


def cmd_minif2f(args: argparse.Namespace) -> int:
    return _save(import_minif2f(Path(args.src), args.split, limit=args.limit), args.split, args)


def cmd_putnam(args: argparse.Namespace) -> int:
    return _save(import_putnam(Path(args.src), limit=args.limit), "putnambench", args)


def cmd_formalqual(args: argparse.Namespace) -> int:
    return _save(import_formalqual(Path(args.src), limit=args.limit), "formalqualbench", args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def source(name: str, about: str, src: str, dest: str | None, fn: Callable) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=f"import {about}")
        p.add_argument("--src", required=True, help=src)
        p.add_argument("--limit", type=int, default=None, help="only import first N problems")
        p.add_argument("--dest", default=dest and str(Path(__file__).parent / dest),
                       help=f"output JSON (default benchmark/{dest or 'minif2f_<split>.json'})")
        p.add_argument("--verify", action="store_true", help="type-check against our pinned Mathlib")
        p.add_argument("--lean-dir", default=str(LEAN_DIR), help="lean project dir")
        p.add_argument("--timeout", type=int, default=180, help="per-file lean timeout (s)")
        p.add_argument("--parallel", type=int, choices=range(1, 4), default=1, metavar="N",
                       help="check with N Lean processes at once, 1 to 3 (each takes about 5 GB)")
        p.set_defaults(fn=fn)
        return p

    source("minif2f", "MiniF2F Lean4 port", "directory containing MiniF2F/", None, cmd_minif2f).add_argument(
        "--split", choices=["test", "valid"], default="test")
    source("putnam", "PutnamBench (trishullab/PutnamBench)", "PutnamBench checkout (containing lean4/src)",
           "putnam.json", cmd_putnam)
    source("formalqual", "FormalQualBench (math-inc/FormalQualBench)",
           "FormalQualBench checkout (containing FormalQualBench/)", "formalqual.json", cmd_formalqual)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "minif2f" and args.dest is None:
        args.dest = str(Path(__file__).parent / f"minif2f_{args.split}.json")
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
