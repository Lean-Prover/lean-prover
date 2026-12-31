"""Prover CLI dispatcher + argparse builder.

``cli()`` and ``_build_parser()`` are the (formerly god-class) dispatcher.
They read every command handler through the ``agent.main`` facade at call time
so tests that monkeypatch ``agent.main.cmd_tui`` etc. keep working.
"""

from __future__ import annotations

import argparse
import os
import sys
from contextlib import contextmanager

from ..cli_coding import add_chat_options
from .common import _lazy_main

_m = _lazy_main()


def cli(argv: list[str] | None = None) -> None:
    ap = _build_parser()

    args = ap.parse_args(argv)
    if getattr(args, "problems", None) == "benchmark/problems.json" and not os.path.isfile(args.problems):
        from ..bundled import ROOT

        args.problems = str(ROOT / args.problems)
    try:
        if args.cmd is None:
            return _m.cmd_tui(argparse.Namespace(parallel=1))
        with _run_options(args):
            rc = args.fn(args)
        sys.stdout.flush()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())   # `prover usage | head`
        rc = 0
    except (OSError, ValueError) as exc:      # JSONDecodeError and UnicodeDecodeError are ValueErrors
        print(f"prover {args.cmd}: {exc}", file=sys.stderr)
        rc = 2
    sys.exit(rc)


@contextmanager
def _run_options(args):
    """Set process defaults once at the CLI boundary, including worker threads."""
    if args.cmd == "login":
        from ..provider_config import offline

        if offline():
            raise ValueError("login unavailable offline")
    if not getattr(args, "ai_options", False):
        yield
        return
    selected = {"PROVER_PROVIDER": getattr(args, "provider", None),
                "PROVER_MODEL": getattr(args, "model", None),
                "PROVER_OFFLINE": "1" if args.offline else None,
                "PROVER_NO_MODEL": "1" if getattr(args, "no_model", False) else None}
    if args.cmd in ("mcp", "rpc", "acp"):
        from ..provider_config import models_disabled

        granted = getattr(args, "use_model", False) or selected["PROVER_MODEL"] or selected["PROVER_PROVIDER"]
        if granted and (selected["PROVER_NO_MODEL"] or models_disabled()):
            raise ValueError("agent model access conflicts with --no-model or PROVER_NO_MODEL")
        if not granted:
            # A provider configured for an interactive CLI is not consent for an agent.
            selected.update(PROVER_NO_MODEL="1", PROVER_OFFLINE="1")
    updates = {k: v for k, v in selected.items() if v}
    previous = {k: os.environ.get(k) for k in updates}
    workspace = getattr(args, "workspace", None) if args.cmd in ("mcp", "rpc", "acp", "call", "codemode") else None
    cwd = os.getcwd()
    try:
        if workspace:
            os.chdir(workspace)
        os.environ.update(updates)
        if selected["PROVER_PROVIDER"]:
            from ..provider_config import require_provider

            require_provider(selected["PROVER_PROVIDER"])
        yield
    finally:
        if workspace:
            os.chdir(cwd)
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _build_parser() -> argparse.ArgumentParser:
    """Build the argument parser; resolved settings set option defaults.

    Defaults come from :func:`agent.settings.get`, the single documented
    precedence chain (env > project settings > user settings > .prover.json
    repo defaults > built-in). Split out from ``cli`` so tests can inspect the
    parsed defaults without running a command (which needs a live endpoint).
    """
    from .. import settings

    proj_max_steps = int(settings.get("max_steps"))
    proj_workers = int(settings.get("workers"))

    ap = argparse.ArgumentParser(
        prog="prover",
        description="Lean 4 proof agent. Run `prover` with no arguments to open the interactive TUI.",
    )
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("prove", help="prove a single theorem")
    p.add_argument("statement", help="Lean theorem statement (with proof or sorry)")
    p.add_argument("--max-steps", type=int, default=proj_max_steps)
    p.add_argument("--n-attempts", type=int, default=1,
                   help="best-of-N: run up to N independent attempts (temperature ramp)")
    p.add_argument("--full-file", action="store_true",
                   help="let the model write the whole Lean file (helpers/imports); "
                        "the theorem statement is still enforced")
    p.add_argument("--adaptive", action="store_true",
                   help="extend the step budget when the last step made progress")
    p.add_argument("--no-goal-feedback", action="store_true",
                   help="disable LSP goal-state feedback")
    p.add_argument("--no-record", action="store_true",
                   help="disable JSONL session recording")
    p.add_argument("--output", choices=["text", "json", "transcript"], default="text",
                   help="output mode: text (default summary), json event stream, or transcript")
    p.add_argument("--hint", default="", help="advice for the model, such as 'use induction on n'")
    p.add_argument("--context", action="append", metavar="FILE",
                   help="file the model should read first, such as a paper proof (repeatable)")
    choice = p.add_mutually_exclusive_group()
    choice.add_argument("--model", help="single model ID")
    choice.add_argument("--models", default=None, metavar="A,B",
                   help="use this model; with several, all of them work at once and the first proof wins")
    p.add_argument("--link", action="store_true", help="also print a link that opens the proof in Lean's web editor")
    p.set_defaults(fn=_m.cmd_prove)

    a = sub.add_parser("ask", help="single theorem request, JSON on stdout (script-friendly)")
    a.add_argument("statement", help="Lean theorem statement (with proof or sorry)")
    a.add_argument("--max-steps", type=int, default=proj_max_steps)
    a.add_argument("--full-file", action="store_true")
    a.add_argument("--adaptive", action="store_true")
    a.add_argument("--no-goal-feedback", action="store_true")
    a.add_argument("--no-record", action="store_true")
    a.add_argument("--hint", default="", help="advice for the model, such as 'use induction on n'")
    a.add_argument("--context", action="append", metavar="FILE",
                   help="file the model should read first, such as a paper proof (repeatable)")
    choice = a.add_mutually_exclusive_group()
    choice.add_argument("--model", help="single model ID")
    choice.add_argument("--models", default=None, metavar="A,B",
                   help="use this model; with several, all of them work at once and the first proof wins")
    a.set_defaults(fn=_m.cmd_ask)

    fl = sub.add_parser("fill", help="fill the `sorry` gaps in a Lean file of your own project")
    fl.add_argument("target", help="File.lean, File.lean:theorem or File.lean:LINE")
    fl.add_argument("--no-model", action="store_true", help="use Lean's own automation only (free)")
    fl.add_argument("--model", default=None, help="model to use (default: PROVER_MODEL)")
    fl.add_argument("--max-steps", type=int, default=8, help="model attempts per gap (default 8)")
    fl.add_argument("--hint", default="", help="advice for the model, such as 'use induction on n'")
    fl.add_argument("--context", action="append", metavar="FILE",
                    help="file the model should read first, such as a paper proof (repeatable)")
    fl.add_argument("-p", "--parallel", type=int, default=4, help="gaps to work on at once (default 4)")
    fl.add_argument("--dry-run", action="store_true", help="show the change without writing it")
    fl.add_argument("-o", "--output", default=None, metavar="FILE", help="write the result to another file")
    fl.add_argument("--json", action="store_true", help="machine-readable result on stdout")
    fl.set_defaults(fn=_m.cmd_fill)

    ck = sub.add_parser("check", help="verify a finished Lean file: no gaps, no added axioms, same statements")
    ck.add_argument("files", nargs="+", metavar="File.lean")
    ck.add_argument("--against", default=None, metavar="Spec.lean",
                    help="file with the statements that must be proved, each ending in `sorry`")
    ck.add_argument("--no-replay", action="store_true", help="skip the second run through Lean's kernel")
    ck.add_argument("--timeout", type=int, default=600, help="seconds per step (default 600)")
    ck.add_argument("--github", action="store_true", help="print GitHub Actions annotations")
    ck.add_argument("--json", action="store_true", help="machine-readable result on stdout")
    ck.set_defaults(fn=_m.cmd_check)

    dp = sub.add_parser("disprove", help="look for a counterexample to a statement")
    dp.add_argument("target", help="a Lean statement, or File.lean[:theorem|:LINE] to test its gaps")
    dp.add_argument("--cases", type=int, default=2000, help="how many cases to test (default 2000)")
    dp.add_argument("--max-steps", type=int, default=0,
                    help="if no counterexample turns up, let the model try to prove the opposite")
    dp.add_argument("--json", action="store_true", help="machine-readable result on stdout")
    dp.set_defaults(fn=_m.cmd_disprove)

    sh = sub.add_parser("shorten", help="shorten the proofs in a Lean file")
    sh.add_argument("target", help="File.lean or File.lean:theorem")
    sh.add_argument("--seconds", type=int, default=300, help="time to spend looking (default 300)")
    sh.add_argument("--dry-run", action="store_true", help="show the change without writing it")
    sh.add_argument("-o", "--output", default=None, metavar="FILE", help="write the result to another file")
    sh.add_argument("--json", action="store_true", help="machine-readable result on stdout")
    sh.set_defaults(fn=_m.cmd_shorten)

    st = sub.add_parser("status", help="what a project still has to prove, the most needed gaps first")
    st.add_argument("path", nargs="?", default=".", help="the project, or a file in it (default: this folder)")
    st.add_argument("--map", default=None, metavar="FILE.html", help="draw a map: what is proved, what is missing, what waits for it")
    st.add_argument("--json", action="store_true", help="machine-readable result on stdout")
    st.set_defaults(fn=_m.cmd_status)

    wt = sub.add_parser("steps", help="show what is left to prove after every line of a proof")
    wt.add_argument("target", help="File.lean, File.lean:theorem or File.lean:LINE")
    wt.add_argument("--json", action="store_true", help="machine-readable result on stdout")
    wt.set_defaults(fn=_m.cmd_steps)

    b = sub.add_parser("bench", help="run the benchmark suite")
    b.add_argument("--problems", default="benchmark/problems.json")
    b.add_argument("--set", default=None,
                   help="frozen set to drift-check against (benchmark/sets/<name>.toml); "
                        "defaults to 'core' only when running the core benchmark")
    b.add_argument("--max-steps", type=int, default=proj_max_steps)
    b.add_argument("--start", type=int, default=1, help="start at N (1-indexed). Only use trusted local reports, saved proofs execute again")
    b.add_argument("--report", default=None)
    b.add_argument("--parallel", type=int, default=proj_workers, help="number of parallel workers (default: repo/1, sequential)")
    b.add_argument("--no-goal-feedback", action="store_true",
                   help="disable LSP goal-state feedback")
    b.add_argument("--no-hammers", action="store_true",
                   help="skip the hammer pre-pass (for retries of known failures)")
    b.add_argument("--n-attempts", type=int, default=1,
                   help="best-of-N: up to N independent attempts per problem")
    b.add_argument("--full-file", action="store_true",
                   help="let the model write whole files (helpers/imports) per problem")
    b.add_argument("--adaptive", action="store_true",
                   help="extend the step budget when the last step made progress")
    b.add_argument("--validate", action="store_true",
                   help="Comparator-style validation: check proofs for axiom injection + statement match")
    b.add_argument("--no-record", action="store_true",
                   help="disable JSONL session recording")
    b.add_argument("--results", default=None,
                   help="write a compact per-problem results JSON to this path "
                        "(web-friendly: no trace/attempts bloat)")
    b.set_defaults(fn=_m.cmd_bench)

    m = sub.add_parser("mcp", help="run the MCP (Model Context Protocol) stdio server")
    m.set_defaults(fn=_m.cmd_mcp)

    a = sub.add_parser("acp", help="run the ACP (Agent Client Protocol) stdio server for editors")
    a.set_defaults(fn=_m.cmd_acp)

    f = sub.add_parser("formalize", help="autoformalize a natural-language statement to Lean")
    f.add_argument("statement", nargs="?", help="natural-language passage to formalize or compare")
    f.add_argument("--review", metavar="FILE", help="review one Lean declaration or formalization JSON offline, - for stdin")
    f.add_argument("--json", action="store_true", help="emit a structured review without model history")
    f.add_argument("--save-project", metavar="NEW.json", help="save a reviewed declaration for prover project")
    f.add_argument("--confirm", metavar="REVIEW_SHA256", help="confirm the passage and statement shown by --review")
    f.add_argument("--max-attempts", type=int, default=4,
                   help="max formalization+compile attempts (default 4)")
    f.add_argument("--model", default=None, help="model to use (default: PROVER_MODEL)")
    f.set_defaults(fn=_m.cmd_formalize)

    sy = sub.add_parser("synth-data", help="generate synthetic proof data (JSONL corpus)")
    sy.add_argument("--out", default="synth.jsonl", help="output JSONL (train file derived)")
    sy.add_argument("--count", type=int, default=20, help="number of seed statements")
    sy.add_argument("--seeds", default=None, help="file with one statement per line")
    sy.add_argument("--problems", default="benchmark/problems.json", help="seed problems JSON")
    sy.add_argument("--max-steps", type=int, default=15)
    sy.add_argument("--model", default=None, help="model name (default: PROVER_MODEL)")
    sy.add_argument("--no-hammers", action="store_true", help="skip hammer pre-pass")
    sy.set_defaults(fn=_m.cmd_synth)

    lbn = sub.add_parser("lean-baseline",
                         help="no-LLM baseline: how many problems need no model")
    lbn.add_argument("--problems", default="benchmark/problems.json")
    lbn.add_argument("--out", default=None,
                     help="JSON report (default benchmark/automation_baseline.json, or "
                          "benchmark/lean_baseline.json for the native tactics)")
    lbn.add_argument("--tactic", default="automation",
                     help="automation (what `prove` tries before it asks a model, default) | "
                          "prover_finish (hammers of ProverSupport) | prover_search (its bounded search)")
    lbn.add_argument("--parallel", type=int, default=1,
                     help="problems at the same time (each needs about 4 GB with Mathlib)")
    lbn.add_argument("--timeout", type=int, default=120)
    lbn.add_argument("--search-budget", type=int, default=1000,
                     help="prover_search node budget (default 1000)")
    lbn.add_argument("--search-depth", type=int, default=3,
                     help="prover_search depth (default 3)")
    lbn.add_argument("--start", type=int, default=1, help="start at N (1-indexed). Only use trusted local reports, saved proofs execute again")
    lbn.add_argument("--resume", action="store_true", help="replay a trusted local report and try the remaining problems")
    lbn.add_argument("--results", default=None, metavar="FILE", help="also write a short version for the website")
    lbn.add_argument("--report-only", metavar="REPORT_JSON", default=None,
                     help="load a finished report and print summary/breakdown")
    lbn.add_argument("--validate", action="store_true",
                     help="kept for old scripts: every result is audited now")
    lbn.set_defaults(fn=_m.cmd_lean_baseline)

    sl = sub.add_parser("synth-lean",
                        help="write a Lean-proved corpus JSONL (from a baseline "
                             "report or from verified templates)")
    sl.add_argument("--report", default="benchmark/lean_baseline.json")
    sl.add_argument("--out", default="corpus/lean_proved.jsonl")
    sl.add_argument("--templates", action="store_true",
                    help="compile template statements with the hammer chain "
                         "and keep only the ones Lean proves")
    sl.add_argument("--timeout", type=int, default=120)
    sl.set_defaults(fn=_m.cmd_lean_synth)

    dg = sub.add_parser("datagen",
                        help="generate (statement, tactic) expert data for SFT/RL "
                             "from the Lean-verified corpus + baseline reports")
    dg.add_argument("--corpus", default="corpus/lean_proved.jsonl")
    dg.add_argument("--report", action="append", default=[],
                    help="JSON report (repeatable); default: all committed baseline "
                         "reports under benchmark/")
    dg.add_argument("--out", default="benchmark/train_sft.jsonl")
    dg.set_defaults(fn=_m.cmd_datagen)

    rd = sub.add_parser("rl-data",
                        help="generate GRPO-ready verifier-reward rollouts "
                             "(prompt + per-attempt completions + binary Lean reward)")
    rd.add_argument("--problems", default="benchmark/problems.json")
    rd.add_argument("--out", default="benchmark/train_grpo.jsonl")
    rd.add_argument("--n-attempts", type=int, default=3,
                    help="rollouts (attempts) per problem")
    rd.add_argument("--max-steps", type=int, default=20)
    rd.add_argument("--limit", type=int, default=None,
                    help="only process first N problems")
    rd.set_defaults(fn=_m.cmd_rldata)

    sr = sub.add_parser("search",
                        help="beam/tree search over the repair loop (progress-pruned frontier)")
    sr.add_argument("--problems", default="benchmark/problems.json")
    sr.add_argument("--beam", type=int, default=3, help="attempts kept, and model replies per round")
    sr.add_argument("--max-steps", type=int, default=20, help="rounds")
    sr.add_argument("--limit", type=int, default=None)
    sr.add_argument("--out", default="benchmark/search_report.json")
    sr.set_defaults(fn=_m.cmd_search)

    ft = sub.add_parser("finetune",
                        help="LoRA data prep (--prepare, default) or Lean fidelity "
                             "certification of training data (--fidelity)")
    ft.add_argument("--prepare", action="store_true",
                    help="normalize SFT JSONL to chat format + LoRA launcher (default)")
    ft.add_argument("--fidelity", action="store_true",
                    help="re-prove every training entry with real Lean; "
                         "write certified subset + report")
    ft.add_argument("--sft", default="benchmark/train_sft.jsonl")
    ft.add_argument("--chat", default="benchmark/train_chat.jsonl")
    ft.add_argument("--chat-out", default="benchmark/train_chat_fidelity.jsonl")
    ft.add_argument("--report", default="benchmark/fidelity_report.json")
    ft.add_argument("--launcher", default="benchmark/finetune_lora.sh")
    ft.add_argument("--timeout", type=int, default=120)
    ft.set_defaults(fn=_m.cmd_finetune)

    t = sub.add_parser("tui", help="interactive terminal UI (browse problems, watch proofs)")
    t.add_argument("-p", "--parallel", type=int, default=proj_workers,
                   help="number of parallel proof workers (default: repo/1)")
    t.add_argument("--extensions", action="append", default=[],
                   help="extension path (file or dir), repeatable (Tau --extensions parity)")
    t.set_defaults(fn=_m.cmd_tui)

    lg = sub.add_parser("login", help="sign in to a provider (openai-codex|anthropic|github-copilot)")
    lg.add_argument("provider", choices=["openai-codex", "anthropic", "github-copilot"])
    lg.set_defaults(fn=_m.cmd_login)

    up = sub.add_parser("update", help="check for a newer lean-prover release")
    up.add_argument("--install", action="store_true")
    up.add_argument("--check", action="store_true", help="force a fresh PyPI check")
    up.add_argument("--version", default=None, help="pin a specific version")
    up.set_defaults(fn=_m.cmd_update)

    vr = sub.add_parser("version", help="print the current version")
    vr.set_defaults(fn=_m.cmd_version)

    rp = sub.add_parser("rpc", help="run the native RPC JSONL stdio loop")
    rp.set_defaults(fn=_m.cmd_rpc)

    ch = sub.add_parser("chat", help="talk with a model that can read, prove and change files of a Lean project")
    add_chat_options(ch)
    ch.set_defaults(fn=_m.cmd_chat)

    ex = sub.add_parser("export", help="export a recorded session transcript")
    ex.add_argument("session")
    ex.add_argument("--output", default=None)
    ex.add_argument("--format", default=None, choices=["html", "jsonl", "md", "markdown"])
    ex.set_defaults(fn=_m.cmd_export)

    s = sub.add_parser("sessions", help="list/inspect recorded proof sessions (~/.prover/sessions)")
    s.add_argument("id", nargs="?", default=None,
                   help="session id (filename stem) to show in detail")
    s.add_argument("--limit", type=int, default=20, help="max sessions to list")
    s.add_argument("--raw", action="store_true", help="also dump raw JSON records")
    s.set_defaults(fn=_m.cmd_sessions)

    u = sub.add_parser("usage", help="token/cost dashboard for one or all sessions (/usage parity)")
    u.add_argument("id", nargs="?", default=None,
                   help="session id (or 'all' / empty for all sessions)")
    u.set_defaults(fn=_m.cmd_usage)

    lb = sub.add_parser("leaderboard", help="record a benchmark score / show the board")
    lb.add_argument("--run", action="store_true",
                    help="run the benchmark first, then record the score")
    lb.add_argument("--problems", default="benchmark/problems.json")
    lb.add_argument("--set", default=None,
                    help="frozen set to drift-check against (benchmark/sets/<name>.toml); "
                         "defaults to 'core' only when running the core benchmark")
    lb.add_argument("--max-steps", type=int, default=proj_max_steps)
    lb.add_argument("--name", default=None, help="entry label, separate from recorded model use")
    lb.add_argument("--results", default=None,
                    help="with --run, also write a compact per-problem results JSON "
                         "(web-friendly: no trace/attempts bloat)")
    lb.add_argument("--show", action="store_true", help="only show current leaderboard")
    lb.set_defaults(fn=_m.cmd_leaderboard)

    lc = sub.add_parser("local", help="configure/discover/doctor the llama.cpp local backend")
    lc.add_argument("action", nargs="?", default="status",
                    choices=["status", "configure", "doctor", "reset", "use"],
                    help="status (default) | configure | doctor | reset | use")
    lc.add_argument("--url", default=None, help="llama.cpp server URL (configure)")
    lc.add_argument("--key", default=None, help="optional API key (configure)")
    lc.add_argument("--model", default=None, help="model id (configure/use)")
    lc.set_defaults(fn=_m.cmd_local)

    from .. import pilots, research, search_eval, service
    from ..cli_coding import add_code_options, cmd_code
    from .integrations import add_commands
    from .providers import add_provider_commands

    pilots.add_commands(sub)
    research.add_commands(sub)
    search_eval.add_commands(sub)
    service.add_commands(sub)
    add_commands(sub)
    add_provider_commands(sub)
    code = sub.add_parser("code", help="one coding task or interactive chat")
    add_code_options(code)
    code.set_defaults(fn=cmd_code)

    for name in ("prove", "ask", "bench", "tui", "formalize", "fill", "synth-data", "search",
                 "rl-data", "disprove", "leaderboard", "chat", "code", "mcp", "rpc", "acp",
                 "call", "codemode", "connect", "doctor", "project"):
        command = sub.choices[name]
        command.set_defaults(ai_options=True)
        if name not in ("chat", "code", "doctor"):
            command.add_argument("--provider", help="named provider (default: PROVER_PROVIDER)")
        if name not in ("prove", "ask", "chat", "code", "formalize", "fill", "synth-data", "doctor"):
            command.add_argument("--model", help="model ID (default: PROVER_MODEL)")
        command.add_argument("--offline", action="store_true", help="disable remote model, search and update calls")
        if name in ("mcp", "rpc", "acp"):
            command.add_argument("--use-model", action="store_true", help="allow model use by this agent session")
        if name in ("mcp", "rpc", "acp", "call", "codemode"):
            command.add_argument("--workspace", help="run in this Lean project directory")
        if name in ("prove", "ask", "mcp", "rpc", "call", "codemode", "bench", "leaderboard", "acp", "project", "tui"):
            command.add_argument("--no-model", action="store_true", help="Lean automation only")
    return ap
