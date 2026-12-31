"""Commands that work on your own Lean files: status, fill, check, disprove, shorten, steps.

Exit codes: 0 when the job is done (every chosen gap filled, file verified,
statement refuted), 1 when it is not, 2 when Lean or the arguments are at fault.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .. import check, disprove, fill, llm, shorten, status, status_map, steps
from ..leantool import LeanToolError
from .common import _lazy_main, user_notes

_m = _lazy_main()


def _say(text: str = "") -> None:
    """Progress goes to stderr, so stdout stays usable in scripts."""
    print(text, file=sys.stderr, flush=True)


def _fail(exc: Exception) -> int:
    _say(f"prover: {exc}")
    return 2


def _colored(text: str, colors: dict[str, str]) -> str:
    """Lines that begin with one of the keys get its color, in a terminal."""
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return text
    found = ((line, next((c for k, c in colors.items() if line.startswith(k)), None)) for line in text.splitlines())
    return "\n".join(f"\x1b[{c}m{line}\x1b[0m" if c else line for line, c in found)


def _diff(path: Path, old: str, new: str) -> str:
    here = Path.cwd()
    name = path.resolve().relative_to(here) if path.resolve().is_relative_to(here) else path
    return _colored(fill.diff(str(name).lstrip("/"), old, new).rstrip("\n"), {"+": "32", "-": "31", "@": "36"})


def _save(args: argparse.Namespace, path: Path, old: str, new: str) -> str:
    """Show the change and write it where the user asked. Returns what happened."""
    if new == old:
        return "Nothing changed."
    if not args.json:
        print(_diff(path, old, new))
        print()
    if args.dry_run:
        return f"Dry run: {path} was not changed."
    target = Path(args.output) if args.output else path
    if target == path and path.read_bytes().decode("utf-8") != old:
        return f"{path} was edited in the meantime, so it was not overwritten. Use --output to save the result."
    fill.write_file(target, new)
    return f"Wrote {target}."


# ---- fill ----

def _gap_lines(gaps: list[fill.Gap]) -> str:
    """One line for each gap: where it is, and what became of it."""
    width = max(len(g.decl or "-") for g in gaps)
    return "\n".join(f"  line {g.line:<{len(str(gaps[-1].line))}}  {g.decl or '-':<{width}}  {g.status:<6}  {_result(g)}" for g in gaps)


def _result(gap: fill.Gap) -> str:
    return {
        "filled": lambda: (gap.solution or "").splitlines()[0] + (" ..." if "\n" in (gap.solution or "") else ""),
        "counterexample": lambda: disprove.Verdict(gap).values or "possible refutation of this local goal",
        "data": lambda: f"a value is missing here ({gap.goals[0].splitlines()[-1] if gap.goals else 'unknown type'}): "
                        "only you can choose it",
        "open": lambda: gap.error or (f"still open after {len(gap.failures)} attempts" if gap.failures else "still open"),
    }[gap.status]()


def cmd_fill(args: argparse.Namespace) -> int:
    """Fill the `sorry`s of a file."""
    try:
        path, line, name = fill.parse_target(args.target)
        ask = None if args.no_model else fill.model_asker(args.model)
        if ask and (problem := llm.missing_key(args.model)):
            _say(f"{problem[0].upper()}{problem[1:]}. Until then only Lean's own automation is used.")
            ask = None

        def progress(event: str, gap: fill.Gap) -> None:
            if event == "tried" and not args.json:
                _say(f"  line {gap.line}: attempt {len(gap.failures)} did not work")

        if not args.json:
            _say(f"Checking {path} with Lean...")
        outcome = fill.fill_file(path, line, name, ask=ask, rounds=args.max_steps, notes=user_notes(args),
                                 workers=args.parallel, on_event=progress)
        if not outcome.gaps:
            where = f" at {args.target}" if line or name else f" in {path}"
            print(json.dumps({"ok": True, "gaps": []}) if args.json else f"No `sorry`{where}.")
            return 0
        saved = _save(args, path, outcome.original, outcome.text)
    except (LeanToolError, ValueError, OSError) as exc:
        return _fail(exc)
    if args.json:
        print(json.dumps({"ok": outcome.done, "file": str(path), "gaps": [g.as_dict() for g in outcome.gaps],
                          "check": outcome.report and outcome.report.as_dict(),
                          "text": outcome.text if args.dry_run else None}, ensure_ascii=False, indent=2))
        return 0 if outcome.done else 1
    print(_gap_lines(outcome.gaps))
    for gap in outcome.gaps:
        if gap.status == "open":
            print(f"\nOpen goal at line {gap.line}:\n" + "\n\n".join(gap.goals))
            if gap.sketch:
                print(f"\nBest attempt (its `sorry` steps are open):\n{gap.sketch}")
    filled = sum(g.solution is not None for g in outcome.gaps)
    print(f"\n{filled} of {len(outcome.gaps)} filled. {saved}")
    if outcome.report:
        print("Checked: same statements, standard axioms only, accepted again by Lean's kernel."
              if outcome.report.replayed else "Checked: same statements, standard axioms only.")
    return 0 if outcome.done else 1


# ---- check ----

def cmd_check(args: argparse.Namespace) -> int:
    """Verify finished files independently."""
    reports = []
    for name in args.files:
        try:
            if not Path(name).is_file():
                raise ValueError(f"no such file: {name}")
            report = check.check_path(Path(name), Path(args.against) if args.against else None,
                                      replay=not args.no_replay, timeout=args.timeout)
        except (LeanToolError, ValueError, OSError) as exc:
            return _fail(exc)
        reports.append(report)
        if not args.json:
            print(check.render_github(report) if args.github else check.render(report))
    if args.json:
        data = [r.as_dict() for r in reports]
        print(json.dumps(data[0] if len(data) == 1 else data, ensure_ascii=False, indent=2))
    return 0 if all(r.ok for r in reports) else 1


# ---- disprove ----

def cmd_disprove(args: argparse.Namespace) -> int:
    """Look for counterexamples."""
    is_file = ".lean" in args.target and "\n" not in args.target and " " not in args.target.strip()
    try:
        if is_file:
            verdicts = disprove.disprove_file(*fill.parse_target(args.target), cases=args.cases)
        else:
            verdicts = [disprove.disprove_statement(args.target, cases=args.cases)]
    except (LeanToolError, ValueError, OSError) as exc:
        return _fail(exc)
    if args.max_steps > 0 and not is_file:
        for v in verdicts:
            goal = disprove.negation(v) if not v.checked and not v.gap.refutation and not v.gap.solution else None
            if goal:
                _say(f"Trying to prove the opposite: {v.gap.statement}")
                result = _m.prove(goal, max_steps=args.max_steps, verbose=False)
                if result.proved:
                    from .. import leantool

                    try:
                        v.checked = disprove.replay(leantool.bundled_root(), args.target, {"statement": v.gap.statement},
                                                   disprove.HEADER, candidate=result.proof)
                    except (LeanToolError, ValueError, OSError) as exc:
                        return _fail(exc)
    refuted = any(v.checked for v in verdicts)
    if args.json:
        print(json.dumps([v.as_dict() for v in verdicts], ensure_ascii=False, indent=2))
        return 0 if refuted else 1
    if not verdicts:
        print("No `sorry` to test.")
        return 1
    for v in verdicts:
        where = f"line {v.gap.line} {v.gap.decl}: " if len(verdicts) > 1 or is_file else ""
        if v.checked:
            print(f"{where}refuted by kernel replay.\n\n{v.checked['lean']}")
        elif v.gap.refutation:
            print(f"{where}possible counterexample to this goal. The whole theorem remains unchecked.\n{v.lean_proof()}")
        elif v.gap.solution:
            print(f"{where}goal closed by `{v.gap.solution}`. Run a full file check.")
            if v.gap.contradiction:
                print("Its assumptions contradict each other.")
        else:
            print(f"{where}no counterexample found. That does not make it true.")
    return 0 if refuted else 1


# ---- shorten ----

def cmd_shorten(args: argparse.Namespace) -> int:
    """Shorten the proofs of a file."""
    try:
        path, line, name = fill.parse_target(args.target)
        if line is not None:
            raise ValueError("shorten works on a file or a theorem: File.lean or File.lean:theorem")
        if not args.json:
            _say(f"Trying shorter proofs in {path}...")
        outcome = shorten.shorten_file(path, name, seconds=args.seconds)
        saved = _save(args, path, outcome.original, outcome.text)
    except (LeanToolError, ValueError, OSError) as exc:
        return _fail(exc)
    if args.json:
        print(json.dumps({"changes": outcome.changes, "finished": outcome.finished,
                          "text": outcome.text if args.dry_run else None}, ensure_ascii=False, indent=2))
        return 0
    for change in outcome.changes:
        print(f"  {', '.join(change['declarations'])}: {'; '.join(change['steps'])}")
    total = sum(c["saved"] for c in outcome.changes)
    print(f"{len(outcome.changes)} shorter, {total} characters saved. {saved}" if outcome.changes
          else f"No shorter proof found. {saved}")
    if not outcome.finished:
        print(f"Stopped after {args.seconds} s. Run it again, or raise --seconds, to go on.")
    return 0


# ---- steps ----

def cmd_steps(args: argparse.Namespace) -> int:
    """Show what is left to prove after every line of a proof."""
    try:
        proofs = steps.steps_of_file(*fill.parse_target(args.target))
    except (LeanToolError, ValueError, OSError) as exc:
        return _fail(exc)
    if args.json:
        print(json.dumps([p.as_dict() for p in proofs], ensure_ascii=False, indent=2))
    else:
        print("\n\n".join(_colored(steps.render(p), {steps.GOAL: "34", steps.PROBLEM: "31"}) for p in proofs))
    return 0 if all(p.finished for p in proofs) else 1


# ---- status ----

def cmd_status(args: argparse.Namespace) -> int:
    """Show what a project still has to prove."""
    try:
        found = status.project_status(Path(args.path))
        if args.map:
            Path(args.map).write_text(status_map.page(found), encoding="utf-8")
            _say(f"Wrote {args.map}. Open it in a browser.")
    except (LeanToolError, ValueError, OSError) as exc:
        return _fail(exc)
    print(json.dumps(found.as_dict(), ensure_ascii=False, indent=2) if args.json else status.render(found))
    return 0 if found.ok else 1
