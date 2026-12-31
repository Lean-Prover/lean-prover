"""Core agent loop: draft → compile → parse errors → patch → repeat.

Architecture: the agent NEVER lets the model rewrite the whole file. We own
the theorem statement; the model only supplies the proof body (the tactics
after `:= by`). This makes "prove a different theorem" structurally
impossible — the statement is assembled by us, not the model.
"""

from __future__ import annotations

import hashlib
import os
import re
import textwrap
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import events, lean, llm, lsp
from .automation import Automation, Look
from .bundled import lean_workspace
from .compaction import compact_history
from .context_window import (
    auto_compaction_threshold_for_context_window,
    estimate_context_tokens,
)
from .diagnostics import (
    ProofCallDiagnosticContext,
    ProofCallDiagnosticLogger,
    new_proof_call_run_id,
)
from .fill import so_far
from .provider_retry import is_final_error
from .session import Session, read_session
from .session_manager import SessionManager, SessionRecord, history_from_records

LEAN_DIR = lean_workspace()


def _resolve_lean_dir() -> Path:
    """Workspace override for hermetic runs/tests (PROVER_LEAN_DIR)."""
    return Path(os.environ["PROVER_LEAN_DIR"]) if os.environ.get("PROVER_LEAN_DIR") else LEAN_DIR

# Prepended to every agent-written file so tactics/theorems are in scope.
HEADER = "import Mathlib\n\nopen BigOperators Nat Finset\n\n"
# The same with our own tactics. Only for `prover_finish` and `prover_search`:
# a proof should not need anything but Mathlib.
SUPPORT_HEADER = HEADER.replace("import Mathlib\n", "import Mathlib\nimport ProverSupport\n")


def strict(statement: str) -> str:
    """A file to judge a statement by. Lean would take a word it does not know for a
    variable, so `n ∈ Primess` would be about any set. Here it is an error, except for
    single letters such as `α`, as in projects that use Mathlib. No line moves."""
    return f"{HEADER[:-1]}set_option relaxedAutoImplicit false\n{statement}\n"


# Without the automation of agent/automation.py, hammers run as ONE Lean
# invocation of the native `prover_finish` tactic (ProverSupport.hammerNames),
# or one by one from this list when ProverSupport is not built.
HAMMERS = [
    "ring",
    "omega",
    "linarith",
    "nlinarith",
    "simp",
    "norm_num",
    "decide",
    "aesop",
    "tauto",
    "positivity",
    "bv_decide",
    "trivial",
]

SYSTEM = """You are an expert Lean 4 theorem prover.
You are given a theorem SIGNATURE (everything up to and including `:= by`)
and, after each attempt, the compiler diagnostics from `lake build`.
Respond with ONLY the tactic proof body — the lines that go after `:= by`,
indented two spaces, in a single ```lean code block. Rules:
- Do NOT restate, rename, or change the theorem. Only write the proof body.
- Do NOT include the theorem signature in your reply, only the tactics.
- Prefer hammers first: `ring`, `omega`, `linarith`, `nlinarith`, `simp`,
  `norm_num`, `positivity`, `aesop`, `bv_decide` (Bool/BitVec goals). Only
  write manual induction/case analysis if hammers cannot close the goal.
- Use only core Lean 4 / Mathlib tactics available in the project.
- If OPEN GOALS are shown, your proof must close every one.
- If several goals remain, close the hardest one first.
- Fix diagnostics in priority order: syntax errors first, then type errors,
  then unsolved goals. Ignore linter warnings unless they block the build.
- Never resubmit a proof you already tried: if a tactic failed once it will
  fail again unchanged. Change something — a different hammer (`simp`,
  `aesop`, `norm_num`), an explicit `induction`, or a helper `have`.
- If the goal is universally quantified over ℕ or ℤ and algebraic tactics
  keep failing, use `induction n` with explicit `simp [Nat.succ_mul]`-style
  arithmetic rewriting.
- Prefer compact proofs: combine chained rewrites (`rw [a, b]`, not one
  `rw` per lemma) and drop redundant steps.
- No `sorry`. The proof must fully type-check.
- If diagnostics are shown, fix exactly those errors."""

# Added when Lean's automation can work on the open steps of a reply.
SKETCH_RULE = """
- Exception to the `sorry` rule: when you cannot prove a step yet, state it as a
  `have` and leave its proof as `sorry`. Automation (simp, omega, linarith,
  nlinarith, grind, aesop, exact? and more) tries every such step, and you are
  told which ones are closed, still open, or false. A sketch with small steps is
  better than a long proof you are not sure about."""

REPLAN = (
    "Your last attempts made no progress. Stop repairing this proof. Say in one "
    "comment line why the approach fails, then choose a different idea (another "
    "induction variable, a stronger statement, a contradiction, a key lemma) and "
    "write it from the start."
)
STALLED_STEPS = 4            # attempts without progress before the model has to replan
STATEMENT_CASES = 2000       # cases tested for a counterexample before the model starts

# Lean messages no proof can fix: the project is not ready.
_SETUP_PROBLEMS = (
    (re.compile(r"\(failed to launch: (.*)\)"), "Lean could not be started ({}). Install it with elan: https://lean-lang.org/install/"),
    (re.compile(r"^\(strict sandbox failed: (.*)\)$"), "The selected sandbox could not start ({})."),
    (re.compile(r"unknown module prefix 'Mathlib'|of module Mathlib does not exist"),
     "Mathlib is not built. Run `lake exe cache get` and `lake build` in {dir}"),
    (re.compile(r"the audit could not run: (.*)", re.DOTALL), "the finished proof could not be checked: {}"),
)


def _setup_problem(output: str, lean_dir: Path) -> str | None:
    for pattern, advice in _SETUP_PROBLEMS:
        if m := pattern.search(output):
            return advice.format(m[1].strip() if m.groups() else "", dir=lean_dir)
    return None


def _execution_failure(output: str, lean_dir: Path) -> tuple[str, str] | None:
    """Recognize the local runner's failure diagnostics before spending a repair step."""
    if timeout := re.fullmatch(r"\(process group killed: timeout after (\d+)s\)", output.strip()):
        return "timed_out", f"Lean timed out after {timeout[1]} seconds."
    if problem := _setup_problem(output, lean_dir):
        return "unavailable", problem
    return None


# Full-file mode (--full-file): the model owns the whole file — imports,
# helper lemmas, definitions — and must prove the given theorem. The repair
# loop still enforces the canonical statement (see _extract_full_file).
SYSTEM_FULL = """You are an expert Lean 4 / Mathlib developer.
You are given a theorem SIGNATURE that MUST be proven, and the compiler
diagnostics from `lake build` of your previous file.
Respond with ONE complete ```lean code block containing an entire self-
contained Lean file that proves the theorem. Rules:
- The file MUST declare `theorem prover_<id>` with EXACTLY the given
  signature and prove it (no `sorry`).
- You may add any helper lemmas, definitions, `section`, `open`, or
  `import` lines you need ABOVE the theorem to make the proof work.
- Do NOT change the theorem's statement or binders in any way.
- Use only core Lean 4 / Mathlib definitions.
- Fix diagnostics in priority order: syntax errors first, then type errors,
  then unsolved goals. Ignore linter warnings unless they block the build.
- Never resubmit a proof you already tried: change something — a different
  tactic, an `induction`, or a helper lemma — instead of repeating a failure.
- Prefer compact proofs: combine chained rewrites and drop redundant steps.
- If diagnostics are shown, fix exactly those errors in the file.
- Output the whole file every time (not a diff)."""


@dataclass
class Result:
    statement: str
    proved: bool
    steps: int
    seconds: float
    proof: str = ""
    history: list[str] = field(default_factory=list)
    # Token/cost tracking
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float | None = 0.0
    # Proof trace (event records — see agent/events.py)
    trace: list[dict] = field(default_factory=list)
    # True when the run was aborted by should_stop (e.g. TUI Stop)
    stopped: bool = False
    # JSONL session log for this run (None if recording disabled)
    session_path: str | None = None
    # File the proof was checked in (not the usual Prover_<id>.lean when another run held that one)
    lean_file: str | None = None
    # Why the run could not do its work: Lean or Mathlib missing, statement broken
    error: str = ""
    # Set when the statement is false: {"values": [[name, value], ...], "proof": term}
    refutation: dict | None = None
    # When not proved: the attempt that came closest, and the goals it leaves open
    best_attempt: str = ""
    open_goals: str = ""
    model: str = ""
    # Per-attempt results when run via prove_best_of (attempt 1 = index 0)
    attempts: list[Result] = field(default_factory=list)
    provider: dict[str, str] | None = None
    model_calls: int = 0
    pricing_status: str = "not_used"
    termination: str = ""
    check: dict | None = None


def proof_outcome(r: Result, statement: str | None = None) -> str:
    """Classify a fresh local result against the exact requested theorem."""
    from .disprove import is_refuted
    from .validate import matches_proof

    if getattr(r, "stopped", False):
        return "cancelled"
    if getattr(r, "error", ""):
        reason = getattr(r, "termination", "")
        return reason if reason in {"timed_out", "unavailable"} else "error"
    original = getattr(r, "statement", "")
    if not original or statement is not None and original != statement:
        return "unresolved"
    negative = getattr(r, "refutation", None)
    if r.proved:
        if not negative and matches_proof(original, r.proof, getattr(r, "check", None)):
            return "verified"
        return "unresolved"
    return "refuted" if is_refuted(original, negative) else "unresolved"


def run_metadata(r: Result) -> dict:
    """Public metadata for a run. Never serialize the provider config or client."""
    calls = getattr(r, "model_calls", 0) or int(bool(r.total_tokens))
    cost = r.estimated_cost_usd
    status = getattr(r, "pricing_status", "not_used")
    if status == "not_used" and calls:
        status = "estimated" if cost is not None else "unknown_price"
    info = {"model": getattr(r, "model", ""), "provider": getattr(r, "provider", None),
            "model_calls": calls, "pricing_status": status, "cost_usd": cost}
    if reason := getattr(r, "termination", ""):
        info["termination"] = reason
    if len(getattr(r, "attempts", ())) > 1:
        info["attempt_usage"] = [run_metadata(attempt) for attempt in r.attempts]
    return info


def attempt_totals(results: list[Result], *, incomplete: bool = False) -> dict:
    """Charge every finished attempt, including failed and stopped attempts."""
    summary = llm.cost_summary([run_metadata(r) for r in results])
    return {
        "total_prompt_tokens": sum(r.total_prompt_tokens for r in results),
        "total_completion_tokens": sum(r.total_completion_tokens for r in results),
        "total_tokens": sum(r.total_tokens for r in results),
        "estimated_cost_usd": None if incomplete else summary["total_cost_usd"],
        "pricing_status": "partial" if incomplete else summary["pricing_status"],
        "model_calls": summary["model_calls"],
    }


def _get_lean_file(problem_id: str | None = None, lean_dir: Path | None = None) -> Path:
    """Get a unique Lean file for this problem. Uses lean/tmp/ for isolation.

    Always a scratch file under lean/tmp/ — never the bundled
    ``src/Prover.lean``, which is a committed library file: a run must not
    rewrite the repo it works from (a baseline run did, once).
    """
    root = lean_dir if lean_dir is not None else _resolve_lean_dir()
    tmp_dir = root / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    # problem_id may come from an untrusted benchmark/MCP source — never
    # let it escape the tmp dir via `..`/`/` in the filename.
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", problem_id or "interactive")
    return tmp_dir / f"Prover_{safe}.lean"


def _claim_lean_file(path: Path):
    """``path`` plus a held lock, or a private sibling when another live run owns it."""
    if os.name == "nt":
        return path, None
    import fcntl
    import secrets

    tmp_dir = path.parent.parent / "tmp"        # git-ignored; also used for lean/src/Prover.lean
    tmp_dir.mkdir(parents=True, exist_ok=True)
    lock = (tmp_dir / f".{path.name}.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return path, lock
    except OSError:
        lock.close()
        return tmp_dir / f"{path.stem}.{secrets.token_hex(3)}.lean", None


def _split_signature(statement: str) -> str:
    """Select the last target declaration, preserving its type and scaffolding."""
    return lean.split_signature(statement)


_DECL_START_RE = re.compile(
    r"^[ \t]*(?:@\[[^\]]*\]\s*)?(?:(?:private|protected|noncomputable)\s+)*"
    r"(?:theorem|lemma|example)\b",
    re.MULTILINE,
)


def _indent_block(code: str) -> str:
    """Shift a tactic block to the two-space column we splice it at.

    Only the margin shared by every line changes: relative indentation decides
    which tactics belong to a nested `have`, bullet or `case`.
    """
    lines = [ln.rstrip() for ln in code.expandtabs(2).splitlines() if ln.strip()]
    return textwrap.indent(textwrap.dedent("\n".join(lines)), "  ")


def _tactic_block(code: str) -> str:
    """The tactics inside a declaration, a bare `by` block, or `code` itself.

    '' when a declaration has no `:= by` proof. Several declarations: the last
    one is the target (see lean.split_signature).
    """
    if m := re.match(r"\s*by\b[ \t]*\n?", code):
        return code[m.end():]
    decls = list(_DECL_START_RE.finditer(lean.mask_comments(code, literals=True)))
    if not decls:
        return code
    code = code[decls[-1].start():]
    at = lean.declaration_assignment(code)
    if at is None:
        return ""
    m = re.match(r":=\s*by\b[ \t]*\n?", lean.mask_comments(code[at:]))
    return code[at + m.end():] if m else ""


def _extract_body(text: str) -> str:
    """Pull the proof body out of a model reply ('' when there is none).

    Prefers a ```lean block. When the reply restates the theorem, only what
    follows its `:= by` is kept, so a signature spread over several lines never
    leaks into the proof.
    """
    code = "\n".join(ln for ln in llm.extract_lean_code(text).splitlines()
                     if not re.match(r"\s*(?:import|open)\b", ln))
    return _indent_block(_tactic_block(code))


def _proof_body(proof_text: str, cap: int = 300) -> str:
    """Bounded, indented proof body from a corpus entry's stored text.

    The stored field may be a tactic tag (`prover_search`), a full file, or
    a raw `by` block. Only real bodies are returned; tags and empty inputs
    yield ''. Used to render worked examples inside the prompt (P1-3), so the
    cap keeps the budget for prefill on slow endpoints under control.
    """
    if "prover_finish" in proof_text or "prover_search" in proof_text:
        return ""
    out = _indent_block(_tactic_block(proof_text))
    return out if len(out) <= cap else ""


def _extract_full_file(text: str, signature: str) -> str | None:
    """Extract a complete Lean file, enforcing our canonical theorem statement.

    The model writes a whole file (helpers, definitions, proof). We splice our
    canonical `signature` in place of whatever the model wrote for the target
    theorem's declaration (keeping the model's tactic body), so the model can
    add any supporting code but can never silently change the statement.

    Returns None when the reply has no code block or the target theorem is
    missing/renamed — the loop then tells the model what to fix.

    `import` lines are stripped: our header already imports Mathlib, and Lean
    rejects an `import` once any other command (e.g. our `open`) has run.
    """
    code = llm.extract_lean_code(text)
    if not code.strip():
        return None
    code = "\n".join(
        ln for ln in code.splitlines() if not ln.lstrip().startswith("import ")
    )
    name = _target_name(signature)
    if name is None:
        return code
    decl = re.compile(rf"(?m)^(?:@\[[^\]]*\]\s*)?(?:theorem|lemma)\s+{re.escape(name)}(?![\w'.])")
    mm = decl.search(lean.mask_comments(code, literals=True))
    if not mm:
        return None
    at = lean.declaration_assignment(code, mm.end())
    if at is None or not (marker := re.match(r":=\s*by\b", lean.mask_comments(code[at:]))):
        return None
    # keep anything before the decl (helpers/opens) and after `:= by` (the
    # model's tactic body); the declaration itself is replaced by ours.
    return _without_scaffold(code[: mm.start()], signature) + signature + code[at + marker.end():]


_NAMED_RE = re.compile(r"\b(?:theorem|lemma|def|abbrev|structure|inductive|class|instance)\s+([^\s:({\[]+)")


def _target_name(signature: str) -> str | None:
    """The theorem to prove: the last one declared, whatever a docstring says."""
    names = re.findall(r"^[ \t]*(?:@\[[^\]]*\]\s*)?(?:theorem|lemma)\s+([^\s:({\[]+)",
                       lean.mask_comments(signature), re.MULTILINE)
    return names[-1] if names else None


def _blocks(code: str) -> list[str]:
    """Split Lean source where a line starts in the first column."""
    masked = lean.mask_comments(code)
    starts = [m.start() for m in re.finditer(r"(?m)^(?=[^\s)|}\]])", masked)] or [0]
    return [code[a:b] for a, b in zip([0, *starts[1:]], [*starts[1:], len(code)], strict=True)]


def _without_scaffold(before: str, signature: str) -> str:
    """Drop the model's copy of definitions that `signature` already brings."""
    def names(block: str) -> set[str]:
        return set(_NAMED_RE.findall(lean.mask_comments(block)))

    ours = _blocks(signature)
    lines = {" ".join(b.split()) for b in ours}
    known = {n for b in ours for n in names(b)}
    return "".join(b for b in _blocks(before)
                   if " ".join(b.split()) not in lines and not names(b) & known)


def _session_fingerprint(statement: str, lean_dir: Path) -> dict[str, str]:
    """Pin the declaration and build inputs without logging paths or Lake file contents."""
    def stamp(identity: str, *names: str) -> str:
        value = hashlib.sha256(os.fsencode(identity))
        for name in names:
            path = lean_dir / name
            try:
                if path.is_file():
                    with path.open("rb") as stream:
                        content = hashlib.file_digest(stream, "sha256").digest()
                    value.update(name.encode() + content)
            except OSError:
                continue  # Session metadata should never prevent proof search.
        return value.hexdigest()

    return {
        "statement_sha256": hashlib.sha256(statement.strip().encode()).hexdigest(),
        "project_sha256": stamp(os.path.realpath(lean_dir), "lakefile.lean", "lakefile.toml", "lake-manifest.json"),
        "toolchain_sha256": stamp(os.getenv("ELAN_TOOLCHAIN", ""), "lean-toolchain"),
    }


def _seed_resume(manager, resume_from, branch_at, branch_summary, emit, fingerprint):
    """Seed the repair history from a recorded session (resume/branch).

    Returns (history, body). ``branch_at`` keeps only the first N user/assistant
    turns; ``branch_summary`` prepends what the rest of the previous run did.
    """
    body = None
    history = []
    records = []
    for rec in manager.list_sessions():
        if rec.id == resume_from:
            records = read_session(Path(rec.path))
            break
    if records:
        seed = history_from_records(records)
        if branch_at is not None:
            # branch_at = keep only the first N user/assistant turns,
            # discarding the rest of the recorded trajectory
            # (tau: repoint the LeafEntry at an earlier entry).
            seed = seed[: max(0, branch_at) * 2]
        if seed:
            start = next((r for r in records if r.get("event") == "start"), {})
            changed = [key.removesuffix("_sha256") for key, current in fingerprint.items()
                       if start.get(key) and start[key] != current]
            # Legacy sessions have the statement itself but no version stamps.
            old = start.get("statement")
            if (isinstance(old, str) and old.strip() and "statement" not in changed
                    and hashlib.sha256(old.strip().encode()).hexdigest() != fingerprint["statement_sha256"]):
                changed.insert(0, "statement")
            if changed:
                emit("resume_warning", session_id=resume_from, changed=changed)
            history = seed[-12:]
            if branch_summary:
                # Context for a continuation from an earlier point: what
                # the rest of the previous run already did (tau's
                # BRANCH_SUMMARY_PREAMBLE seeding).
                from .branch_summary import BRANCH_SUMMARY_PREAMBLE

                history.insert(0, {
                    "role": "user",
                    "content": f"{BRANCH_SUMMARY_PREAMBLE}\n{branch_summary}",
                })
            last_asst = next(
                (m["content"] for m in reversed(seed)
                 if m["role"] == "assistant" and m["content"].strip()
                 and m["content"] != "(no response)"),
                None,
            )
            if last_asst:
                body = _extract_body(last_asst)
            emit("resume", session_id=resume_from, seed_turns=len(seed) // 2,
                 branch_at=branch_at)
    return history, body


def hammer_settings() -> dict:
    """Effective initial tactics and search limits, also recorded by benchmarks."""
    if not os.environ.get("PROVER_SEARCH"):
        return {"tactic": "prover_finish", "automation": Automation.enabled()}
    requested = os.environ.get("PROVER_SEARCH_DEPTH", "3").split(",")
    depths = [value.strip() for value in requested if value.strip().isascii() and value.strip().isdigit()]
    budget = os.environ.get("PROVER_SEARCH_BUDGET", "1000")
    return {"tactic": "prover_search", "depths": depths or ["3"],
            "budget": budget if budget.isascii() and budget.isdigit() else "1000"}


def _hammer_prepass(*, signature, full_file, content, skip_hammers, body,
                    write_file, check_file, emit, stop_requested,
                    finish, lean_dir):
    """One-shot hammer tactics before any LLM tokens.

    Returns (body, early_result). ``early_result`` is a completed :class:`Result`
    when a hammer closed the goal (the caller must return it immediately);
    otherwise it is None and ``body`` is the initial proof body to run.
    """
    if body is None and not skip_hammers:
        plan = hammer_settings()
        prepass = plan["tactic"]
        prepass_opts = ""
        depths = plan.get("depths", ["3"])
        if prepass == "prover_search":
            budget = plan["budget"]
            prepass_opts = "set_option maxHeartbeats 0\n"
            if budget != "1000":
                prepass_opts += f"set_option prover_search.budget {budget}\n"
        # Depth ramp (PROVER_SEARCH_DEPTH="3,4,5"): retry the whole search at
        # each depth until something closes. Budget is shared per depth.
        output = ""
        for d in depths:
            if stop_requested():
                return body, finish(False, 0, stopped=True)
            tactic = f"prover_search {d}" if prepass == "prover_search" else "prover_finish"
            write_file(prepass_opts + signature + "\n  " + tactic, SUPPORT_HEADER)
            ok, output = check_file()
            if ok:
                emit("hammer", i=1, total=1, tactic=tactic, ok=True, output="")
                return body, finish(True, 1)
            if failure := _execution_failure(output, lean_dir):
                emit("hammer", i=1, total=len(depths), tactic=tactic, ok=False, output=output[-500:])
                return body, finish(False, 0, termination=failure[0], error=failure[1])
            if prepass != "prover_search":
                break
            if d != depths[-1]:
                emit("hammer", i=int(d), total=len(depths), tactic=tactic,
                     ok=False, output=output[-500:])
        if "unknown module prefix 'ProverSupport'" not in output:
            # native chain ran and failed — every hammer failed
            emit("hammer", i=1, total=1, tactic=prepass, ok=False,
                 output=output[-500:])
        else:
            # ProverSupport not built: per-hammer fallback loop
            emit("hammer", i=1, total=len(HAMMERS) + 1, tactic=prepass,
                 ok=False, output=output[-500:])
            for i, hammer in enumerate(HAMMERS, 1):
                if stop_requested():
                    break
                write_file(signature + "\n  " + hammer)
                ok, output = check_file()
                emit("hammer", i=i + 1, total=len(HAMMERS) + 1, tactic=hammer,
                     ok=ok, output="" if ok else output[-500:])
                if ok:
                    return body, finish(True, i)
                if failure := _execution_failure(output, lean_dir):
                    return body, finish(False, 0, termination=failure[0], error=failure[1])
        body = "  sorry"  # placeholder so the first build reports sorry
    if body is not None:
        write_file(signature + "\n" + body)
    elif not full_file:
        body = "  sorry"
        write_file(signature + "\n  sorry")
    else:
        write_file(content)  # full-file, no resume seed: initial `sorry` file
    return body, None


WORST = (10**9, 10**9)


def _distance(diags: list, goals: str, sketch: Look | None) -> tuple[int, int]:
    """How far an attempt is from a proof: steps that fail, then goals left open.

    An attempt that only leaves goals open is better than one that uses a lemma
    that does not exist. One that Lean never finished, or that was refused, says
    nothing about the idea behind it."""
    errors = [d.message for d in diags if d.severity == "error"]
    if not errors and not (sketch and sketch.gaps):
        return WORST
    unsolved = sum(e.startswith("unsolved goals") for e in errors)
    return len(errors) - unsolved, max(unsolved, goals.count("⊢"))


def _sketch_summary(sketch: Look | None) -> str:
    if sketch is None or sketch.errors or not sketch.gaps:
        return ""
    closed = sum(g.solution is not None for g in sketch.gaps)
    return f"sketch: {closed} of {len(sketch.gaps)} steps closed"


def _run_lemma_plan(*, signature, active_model, problem_id, plan_enabled,
                    resume_from, full_file, emit, spent):
    """Prove helper lemmas first; returns the proven-lemma bank to prepend.

    Skipped on resume (the prior run already had its chance) and in full-file
    mode (the model writes helpers itself). Only *proven* lemmas enter the
    bank — never `sorry`.
    """
    lemma_bank = ""
    if plan_enabled and not resume_from and not full_file:
        try:
            from .plan import propose_lemmas, prove_lemmas

            proposed = propose_lemmas(signature, model_name=active_model, spent=spent)
            emit("plan", proposed=[p[:80] for p in proposed])
            proven = prove_lemmas(proposed, problem_id=problem_id, max_steps=8,
                                  model_name=active_model, spent=spent)
            emit("plan_lemmas", proven=[p[:80] for p in proven])
            if proven:
                lemma_bank = "\n\n".join(proven) + "\n\n"
        except Exception:  # noqa: BLE001, S110 — planning is best-effort
            pass
    return lemma_bank


def _build_retrieval_hints(*, signature, emit, retriever):
    """Keyword/embedding hints from the local Mathlib index (PROVER_RETRIEVE=1 or PROVER_EMBED=1)."""
    retrieval_hints = ""
    if os.getenv("PROVER_RETRIEVE") == "1" or os.getenv("PROVER_EMBED") == "1":
        try:
            hits = retriever.search_lemmas(signature, k=5)
        except Exception:  # noqa: BLE001 — retrieval is best-effort
            hits = []
        if hits:
            # Corpus hits with a real proof body (LLM-verified tactics) are
            # worth showing as worked examples — that's the cheapest way to
            # teach the lemma/tactic style. Native-tag hits stay one-liners.
            examples: list[str] = []
            for h in hits:
                if h.get("file") != "corpus" or not h.get("proof"):
                    continue
                if h["proof"].strip() in ("prover_finish", "prover_search"):
                    continue
                body = _proof_body(h["proof"])
                if body:
                    examples.append(f"{h['signature']} := by\n{body}")
                if len(examples) >= 2:
                    break
            ex_block = ""
            if examples:
                ex_block = ("Worked examples of proofs this project has already "
                            "verified (Lean-checked — imitate the style/lemmas):\n"
                            + "\n\n".join(examples) + "\n\n")
            retrieval_hints = (
                "Relevant lemmas found by local keyword search "
                "(name : signature):\n"
                + "\n".join(
                    f"- {h['name']} : {h['signature']}"
                    + (f" — proven by {h['proof'].splitlines()[0].strip()}"
                       if h.get("proof") and h["proof"].strip() in
                       ("prover_finish", "prover_search") else "")
                    for h in hits
                )
                + "\n\n" + ex_block
            )
            emit("retrieve", k=len(hits),
                 lemmas=[h["name"] for h in hits],
                 corpus=sum(1 for h in hits if h.get("file") == "corpus"))
    return retrieval_hints


def prove(
    statement: str,
    max_steps: int = 20,
    verbose: bool = True,
    problem_id: str | None = None,
    goal_feedback: bool = True,
    on_event: Callable[[dict], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    record_session: bool = True,
    resume_from: str | None = None,
    branch_at: int | None = None,
    branch_summary: str | None = None,
    skip_hammers: bool = False,
    temperature: float = 0.2,
    difficulty: str | None = None,
    model_name: str | None = None,
    lemma_plan: bool | None = None,
    full_file: bool = False,
    adaptive_steps: bool = False,
    notes: str = "",
    llm_client=None,
    lean_runner=None,
    lsp_factory=None,
    retriever=None,
) -> Result:
    from .ports import (
        DefaultLeanLSPFactory,
        DefaultLeanRunner,
        DefaultLLMClient,
        DefaultRetriever,
    )

    client = llm_client or DefaultLLMClient()
    runner = lean_runner or DefaultLeanRunner()
    lsp_factory = lsp_factory or DefaultLeanLSPFactory()
    retriever = retriever or DefaultRetriever()
    t0 = time.time()
    lean_dir = _resolve_lean_dir()
    signature = _split_signature(statement)
    history: list[dict] = []
    trace: list[dict] = []
    total_prompt = 0
    total_completion = 0
    total_tokens = 0
    charges: list[dict] = []

    # Per-difficulty routing: env overrides (PROVER_MODEL_<TIER> etc.) win,
    # otherwise fall back to the caller's model/temperature/step defaults.
    from .provider_config import models_disabled

    if models_disabled() or max_steps <= 0:
        max_steps = 0
    elif difficulty is not None:
        from .router import select as router_select

        cfg = router_select(difficulty, model=model_name, temperature=temperature,
                            max_steps=max_steps)
        model_name = cfg["model"]
        temperature = cfg.get("temperature", temperature)
        max_steps = cfg.get("max_steps", max_steps)
    active_model = (model_name or client.model()) if max_steps else ""
    provider = llm.provider_for_run(active_model).public_info() if llm_client is None and max_steps > 0 else None

    session = Session(problem_id=problem_id)
    session_open = session.open() if record_session else False
    session_path = str(session.path) if session_open else None
    manager = SessionManager()

    # Structured failure log (tau AgentCallDiagnosticLogger parity): machine-
    # readable JSONL of LLM failures under the paths logs_dir, alongside the
    # human-readable llm_error event stream.
    diag = ProofCallDiagnosticLogger.from_paths()
    diag_context = ProofCallDiagnosticContext(
        model=active_model,
        cwd=lean_dir,
        session_id=session.id,
        run_id=new_proof_call_run_id(),
        problem_id=problem_id,
    )

    def emit(event: str, **payload) -> None:
        """Single emit path: trace + session JSONL + callback + CLI print."""
        rec = events.record(event, **payload)
        trace.append(rec)
        session.write(rec)
        if on_event:
            on_event(rec)
        if verbose:
            line = events.format(rec)
            if line:
                print(line)

    def stop_requested() -> bool:
        return bool(should_stop and should_stop())

    target_file, file_lock = _claim_lean_file(_get_lean_file(problem_id, lean_dir))

    # Lemma-bank: proven helper lemmas prepended above the main theorem.
    lemma_bank = ""
    plan_enabled = lemma_plan if lemma_plan is not None else (
        os.getenv("PROVER_LEMMA_PLAN") == "1"
    )

    # Full-file mode: the model owns the whole file; `content` is the text
    # after HEADER+lemma_bank (starts with our canonical signature).
    placeholder = signature + "\n  sorry"
    content = placeholder
    system_prompt = SYSTEM_FULL if full_file else SYSTEM
    if notes:
        system_prompt += f"\n\nInstructions from the user:\n{notes}"
    extract_note = ""  # fed back to the model when a reply can't be used

    automation = Automation(lean_dir)
    first: Look | None = None     # what automation says about the bare statement
    sketch: Look | None = None    # and about the reply being checked
    best: tuple[tuple[int, int], str, str] | None = None
    proof_check: dict | None = None
    plain = True                  # the file needs nothing but Mathlib

    def write_file(b: str, header: str = HEADER) -> None:
        nonlocal content, plain
        content, plain = b, header == HEADER
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_bytes((header + lemma_bank + b + "\n").encode())

    def check_file(from_model: bool = True) -> tuple[bool, str]:
        """Compile the target file, then audit it (agent/validate.py).

        A clean compile is not enough: `sorry`, a new axiom, compiled code or
        a changed statement all compile. A failed audit counts as a failed
        check: the model hears why, and the proof is never recorded.

        Automation and models use the same independent acceptance check."""
        nonlocal sketch, proof_check
        proof_check = None
        from .validate import audit_file, audit_own, runs_code

        sketch = None
        if program := runs_code(content, signature):
            return False, (f"This was not given to Lean: `{program}` runs a program while the file is "
                           "checked. Use ordinary tactics and lemmas.\n")
        if first is not None and content == placeholder:
            return False, "declaration uses `sorry`\n"
        if from_model and content != placeholder and plain:
            # Quick: Lean stays open between steps, and works on `sorry` steps too.
            sketch = automation.look(HEADER + lemma_bank + content + "\n")
        if sketch is not None:
            if sketch.errors:
                return False, sketch.report(str(target_file))
            if sketch.gaps:
                write_file(sketch.text.removeprefix(HEADER + lemma_bank).rstrip("\n"))
                if not sketch.done:
                    return False, f"The sketch is accepted. Its steps:\n{sketch.notes()}\n"
        output = ""
        if from_model and sketch is None:
            proved, output = runner.check_file(target_file, lean_dir)
            if not proved:
                return False, output
        # Otherwise Lean has just accepted it, and the audit compiles it afresh.

        res = (audit_file(target_file, lean_dir, expected_signature=statement) if from_model
               else audit_own(target_file, lean_dir, statement))
        if not res.ok:
            return False, f"{res.reason}\n"
        proof_check = res.evidence
        return True, output

    # LSP session for goal-state feedback (lazily started, may stay None).
    lsp_client: lsp.LeanLSP | None = None

    def get_goals() -> str | None:
        """The open goals: from the last look at the file, or the language server."""
        nonlocal lsp_client
        from .validate import runs_code

        if not goal_feedback:
            return None
        if first is not None and content == placeholder:
            return first.goals or None
        if sketch is not None:
            return sketch.goals or None
        if runs_code(content, signature):
            return None            # the language server would run it as well
        if lsp_client is None:
            lsp_client = lsp_factory(lean_dir, target_file)
        try:
            current_text = HEADER + lemma_bank + content
            lsp_client.update(current_text)
            goals = lsp_client.goal_at_end(current_text)
            return goals
        except Exception:  # noqa: BLE001 — LSP feedback is optional; never break the loop
            return None

    def finish(
        proved: bool, steps: int, *, stopped: bool = False,
        error: str = "", refutation: dict | None = None, termination: str = "",
    ) -> Result:
        proof = ""
        if proved:
            from .validate import matches_proof

            try:
                proof = target_file.read_bytes().decode()
            except (OSError, UnicodeError):
                proof = ""
            if stop_requested():
                proved, stopped, proof = False, True, ""
            elif not matches_proof(statement, proof, proof_check):
                proved, proof, error = False, "", "The proof changed or the audit did not bind these exact inputs."
        _, best_attempt, open_goals = best if best and not proved else (None, "", "")
        secs = time.time() - t0
        if file_lock:
            file_lock.close()
        if lsp_client:
            lsp_client.close()
        if (
            proved and not stopped
            and os.environ.get("PROVER_CORPUS_GROW", "1") == "1"
            and not resume_from
        ):
            try:
                retriever.corpus_append(lean_dir, statement, proof)
            except Exception:  # noqa: BLE001, S110 — corpus growth is best-effort
                pass
        summary = llm.cost_summary(charges)
        cost = summary["total_cost_usd"]
        emit(
            "result",
            proved=proved,
            steps=steps,
            seconds=round(secs, 2),
            prompt_tokens=total_prompt,
            completion_tokens=total_completion,
            total_tokens=total_tokens,
            cost_usd=cost,
            pricing_status=summary["pricing_status"],
            model_calls=summary["model_calls"],
            model=active_model,
            provider=provider,
            stopped=stopped,
            session_id=session.id if session_open else None,
            **({"proof": proof, "check": proof_check} if proved else {}),
            **({"error": error} if error else {}),
            **({"termination": termination} if termination else {}),
            **({"refutation": refutation} if refutation else {}),
            **({"best_attempt": best_attempt[:6000], "open_goals": open_goals[:4000]} if best_attempt else {}),
        )
        session.close()
        if session_open:
            manager.upsert(SessionRecord(
                id=session.id, path=str(session.path), problem_id=problem_id,
                model=active_model,
                status="stopped" if stopped else ("proved" if proved else "failed"),
                proved=proved, steps=steps,
                created_at=t0, updated_at=time.time(),
            ))
        return Result(
            statement=statement,
            proved=proved,
            steps=steps,
            seconds=secs,
            proof=proof,
            history=history,
            total_prompt_tokens=total_prompt,
            total_completion_tokens=total_completion,
            total_tokens=total_tokens,
            estimated_cost_usd=cost,
            pricing_status=summary["pricing_status"],
            model_calls=summary["model_calls"],
            provider=provider,
            trace=trace,
            stopped=stopped,
            session_path=session_path,
            termination=termination,
            lean_file=str(target_file),
            error=error,
            refutation=refutation,
            check=proof_check if proved else None,
            best_attempt=best_attempt,
            open_goals=open_goals,
            model=active_model,
        )

    fingerprint = _session_fingerprint(statement, lean_dir)
    emit("start", statement=statement, problem_id=problem_id,
         max_steps=max_steps, model=active_model, provider=provider, **fingerprint)
    if session_open:
        manager.upsert(SessionRecord(
            id=session.id, path=str(session.path), problem_id=problem_id,
            model=active_model, status="running",
            created_at=t0, updated_at=time.time(),
        ))

    # ---- Resume/branch: seed the repair history from a recorded session
    # (tau: replay the root→leaf path to rebuild harness messages).
    # Full-file mode is a structural rewrite; resume seeding is body-mode only.
    body = None  # initial proof body; seeded on resume
    if resume_from and not full_file:
        history, body = _seed_resume(manager, resume_from, branch_at,
                                     branch_summary, emit, fingerprint)

    # ---- Lean's own automation first. It is free, closes many goals, and finds
    # out at once when a statement is false or does not even compile.
    if body is None and not skip_hammers and not os.environ.get("PROVER_SEARCH"):
        first = automation.look(strict(placeholder), cases=STATEMENT_CASES, total=90)
    if first is not None:
        write_file(placeholder)
        if first.stopped:
            reason = first.errors[0]["text"] if first.errors else "Lean stopped before finishing the check."
            emit("hammer", i=1, total=1, tactic="automation", ok=False, output=reason)
            return finish(False, 0, termination=first.stop_reason or "unavailable", error=reason)
        elif first.errors:
            report = first.report(str(target_file))
            if failure := _execution_failure(report, lean_dir):
                return finish(False, 0, termination=failure[0], error=failure[1])
            if not full_file:      # a whole file may bring the missing `open`
                return finish(False, 0, error=f"the statement does not compile:\n{report}")
            first = None
        elif lean.has_gap(signature):
            return finish(False, 0, error=(
                "the statement itself contains `sorry`. Fill in that value first: nothing can be proved about it"))
        elif gap := first.refuted:
            from . import disprove, leantool

            try:
                evidence = disprove.replay(lean_dir, statement, gap.refutation, HEADER)
            except (OSError, leantool.LeanToolError) as exc:
                return finish(False, 0, termination="unavailable", error=f"refutation check unavailable: {exc}")
            if stop_requested():
                return finish(False, 0, stopped=True)
            if not disprove.is_refuted(statement, evidence):
                return finish(False, 0, termination="unconfirmed_counterexample")
            emit("refuted", values=evidence["values"], proof=evidence["proof"])
            return finish(False, 0, refutation=evidence)
        elif first.done:
            write_file(first.text.removeprefix(strict("").rstrip("\n")).strip("\n"))
            ok, output = check_file(from_model=False)
            emit("hammer", i=1, total=1, tactic=first.gaps[-1].solution, ok=ok, output="" if ok else output[-500:])
            if ok:
                return finish(True, 1)
            if failure := _execution_failure(output, lean_dir):
                return finish(False, 0, termination=failure[0], error=failure[1])
            write_file(placeholder)
        else:
            emit("hammer", i=1, total=1, tactic="automation", ok=False, output=first.goals[-500:])
        body = "  sorry"
    else:
        # Automation cannot run here (or our own search was asked for).
        body, early = _hammer_prepass(
            signature=signature, full_file=full_file, content=content,
            skip_hammers=skip_hammers, body=body,
            write_file=write_file, check_file=check_file, emit=emit,
            stop_requested=stop_requested, finish=finish, lean_dir=lean_dir)
        if early is not None:
            return early
    if automation.ready():
        system_prompt = system_prompt.replace("\n- If diagnostics are shown", f"{SKETCH_RULE}\n- If diagnostics are shown", 1)

    def spent(prompt: int, completion: int, total: int, charge: dict) -> None:
        """Record one model turn or the totals of a helper proof."""
        nonlocal total_prompt, total_completion, total_tokens
        total_prompt += prompt
        total_completion += completion
        total_tokens += total
        charges.append(charge)

    if stop_requested():
        return finish(False, 0, stopped=True)
    if max_steps < 1:
        return finish(False, 0)          # automation only
    emit("llm_start")

    # ---- Lemma planning: prove helper lemmas first, prepend proven ones.
    lemma_bank = _run_lemma_plan(
        signature=signature, active_model=active_model, problem_id=problem_id,
        plan_enabled=plan_enabled, resume_from=resume_from, full_file=full_file,
        emit=emit, spent=spent)
    if lemma_bank:
        # Rewrite target_file so step 1 compiles and queries LSP with the
        # proven helper lemmas already in place.
        write_file(content)

    # ---- Lemma retrieval: keyword hints from the local Mathlib index.
    retrieval_hints = _build_retrieval_hints(signature=signature, emit=emit, retriever=retriever)

    base_max_steps = max_steps
    extensions = 0
    prev_progress = WORST    # distance of the previous step
    checked: str | None = None              # what Lean saw last
    tried_bodies: set[str] = {"  sorry"}  # exact proof bodies already submitted
    stalled = 0      # attempts in a row without progress
    step = 0
    try:
        while step < max_steps:
            step += 1
            if stop_requested():
                return finish(False, step - 1, stopped=True)
            if content != checked:                # after a failed request there is nothing new
                ok, output = check_file()
                checked = content
            diags = runner.parse_diagnostics(output)
            ndiag = len(diags)
            if ok:
                emit("build", step=step, ok=True, diagnostics=0, summary="all goals solved")
                return finish(True, step)
            if failure := _execution_failure(output, lean_dir):
                # Asking the model again would only cost money.
                return finish(False, step, termination=failure[0], error=failure[1])

            report = runner.error_report(lean_dir, output)
            emit("build", step=step, ok=False, diagnostics=ndiag,
                 summary=(diags[0].message if diags else _sketch_summary(sketch) or "sorry / not proved"),
                 report=report[:4000])
            goals = get_goals()
            ngoals = goals.count("⊢") if goals else 0
            if goals:
                emit("goals", step=step, goals=goals)
            progress = _distance(diags, goals or "", sketch)
            if content != placeholder and (best is None or progress < best[0]):
                best = (progress, content, goals or "")

            # ---- Adaptive budget: if we just ran out of steps while making real
            # progress, extend the budget (bounded: ≤2 extensions, ≤4× original).
            # Placed BEFORE the LLM call (not at the loop bottom) so the extension
            # still happens when this step's LLM call fails and `continue`s — a
            # bottom placement is skipped on that path and prematurely exits.
            improving = progress < prev_progress
            prev_progress = progress
            stalled = 0 if improving else stalled + 1
            if (
                adaptive_steps
                and step == max_steps
                and extensions < 2
                and max_steps < base_max_steps * 4
                and improving
            ):
                old = max_steps
                max_steps = int(max_steps * 1.5)
                extensions += 1
                emit("extend", from_steps=old, to_steps=max_steps,
                     reason=f"progress on step {step} (diags {ndiag}, goals {ngoals})")

            lemma_hints = ""
            if lemma_bank:
                names = [
                    m.group(1)
                    for ln in lemma_bank.strip().splitlines()
                    if (m := re.match(r"^(?:theorem|lemma)\s+([A-Za-z0-9_'.]+)", ln.strip()))
                ]
                if names:
                    lemma_hints = (
                        "Helper lemmas already proven in this file (use them via "
                        f"rw/exact/simpa): {', '.join(names)}\n\n"
                    )

            if stalled >= STALLED_STEPS:
                stalled = 0
                extract_note = "\n\n".join(filter(None, [extract_note, REPLAN]))
                emit("replan", step=step)
            if first is not None and first.gaps and content == placeholder:
                gap = first.gaps[-1]
                if gap.lemmas:
                    lemma_hints += "Lemmas that may help:\n" + "\n".join(x[:300] for x in gap.lemmas) + "\n\n"
                if gap.sketch:
                    lemma_hints += f"{so_far(gap)}\n\n"
            if sketch is not None and sketch.corrections:
                lemma_hints += f"{sketch.corrections}\n\n"
            if sketch is not None and sketch.gaps and not sketch.errors:
                extract_note = "\n\n".join(filter(None, [
                    f"The proof as it stands, with the closed steps filled in:\n```lean\n{content}\n```", extract_note]))

            write_what = (
                "Write ONLY the tactic proof body."
                if not full_file else
                "Write the COMPLETE Lean file (helpers + imports allowed) proving "
                "the theorem with exactly the given signature."
            )
            user_msg = (
                f"Theorem signature:\n{signature}\n\n"
                + lemma_hints
                + retrieval_hints
                + f"Compiler diagnostics:\n{report}\n\n"
                + (f"Open goals at the end of your last proof attempt:\n{goals}\n\n"
                   if goals and not (sketch and sketch.gaps) else "")     # the steps show theirs
                + (extract_note + "\n\n" if extract_note else "")
                + write_what
            )
            extract_note = ""  # consumed
            history.append({"role": "user", "content": user_msg})
            # A small context window can overflow long before the turn count says so.
            limit = auto_compaction_threshold_for_context_window(client.context_window_tokens(active_model))
            before = len(history)
            for keep in (6, 3, 1):
                if not limit or estimate_context_tokens(system_prompt, history) < limit:
                    break
                history, _ = compact_history(history, keep_turns=keep, compact_at_turns=keep)
            if len(history) < before:
                emit("compaction", dropped=before - len(history))
            emit("llm_request", step=step)
            resp = client.chat(system_prompt, history, temperature=temperature, model_name=active_model)
            if reason := getattr(resp, "termination", ""):
                return finish(False, step - 1, stopped=reason == "cancelled", termination=reason)
            charge = llm.response_cost(resp, active_model, client.estimate_cost)
            spent(resp.prompt_tokens, resp.completion_tokens, resp.total_tokens, charge)
            if resp.content.startswith("[LLM error"):
                emit("llm_error", step=step, error=resp.content, model=active_model, provider=provider, **charge)
                diag.log_llm_error(
                    context=diag_context, phase=f"step-{step}", error=resp.content
                )
                if is_final_error(resp.content):
                    return finish(False, step, error=resp.content.strip("[]").removeprefix("LLM error: "))
                history.append({"role": "assistant", "content": "(no response)"})
                continue
            rejected_dup = False
            if full_file:
                new_content = _extract_full_file(resp.content, signature)
                if new_content is None:
                    name = _target_name(signature) or "<target>"
                    extract_note = (
                        "Your reply was not accepted: it must contain a single "
                        f"```lean block that declares `theorem {name}` with the "
                        "given signature (write the whole file, do not rename it)."
                    )
                elif new_content in tried_bodies:
                    # Duplicate of an already-tried file → same build result.
                    rejected_dup = True
                    extract_note = (
                        "Your reply duplicates a file you already submitted; "
                        "it will produce the same diagnostics. Change your "
                        "approach: different tactic, `induction`, helper lemma."
                    )
                else:
                    tried_bodies.add(new_content)
                    write_file(new_content)
                history.append({"role": "assistant", "content": resp.content})
            else:
                new_body = _extract_body(resp.content)
                if new_body:
                    if new_body in tried_bodies:
                        # Same body → same diagnostics. Don't waste a build;
                        # bounce it back with an explicit variation demand.
                        rejected_dup = True
                        extract_note = (
                            "Your reply duplicates a proof you already "
                            "submitted; it produced exactly the diagnostics "
                            "shown above and will fail identically. Change "
                            "your approach: different tactic, `induction`, "
                            "a helper `have`, or a hammer (`simp`, `aesop`)."
                        )
                    else:
                        tried_bodies.add(new_body)
                        body = new_body
                        write_file(signature + "\n" + body)
                else:
                    extract_note = (
                        "Your reply contained no tactic proof. Reply with only "
                        "the tactics that go after `:= by`, in one ```lean block."
                    )
                # Always keep the turn, even when extraction failed: dropping
                # it would put two user messages back-to-back in the history
                # (strict backends reject that) and break compaction pairing.
                history.append({"role": "assistant", "content": resp.content})
            payload_body = "" if rejected_dup else (new_content if full_file else new_body)
            emit("llm_response", step=step,
                 accepted=bool(payload_body),
                 prompt_tokens=resp.prompt_tokens,
                 completion_tokens=resp.completion_tokens,
                 tokens=resp.total_tokens,
                 model=active_model,
                 provider=provider,
                 **charge,
                 body=payload_body)
            # Compaction beats truncation: fold old dead-end turns into a
            # summary so the model stops re-trying them (tau's memory model).
            n_msgs = len(history)
            history, summary = compact_history(history)
            # tau parity: if the estimated context crosses the auto-compaction
            # threshold (70% of the model's context window) without the turn
            # count having triggered yet, compact eagerly.
            threshold = auto_compaction_threshold_for_context_window(client.context_window_tokens(active_model))
            if summary is None and threshold and estimate_context_tokens(system_prompt, history) >= threshold:
                history, summary = compact_history(history, keep_turns=8, compact_at_turns=14)
            if summary:
                emit("compaction", dropped=n_msgs - len(history))

        # The last reply was written to disk but not compiled yet.
        if max_steps > 0 and content != checked and not stop_requested():
            ok, output = check_file()
            diags = runner.parse_diagnostics(output)
            emit("build", step=max_steps, ok=ok, diagnostics=0 if ok else len(diags),
                 summary="all goals solved" if ok else (diags[0].message if diags else "sorry / not proved"))
            if ok:
                return finish(True, max_steps)
            goals = get_goals() or ""
            if best is None or _distance(diags, goals, sketch) < best[0]:
                best = (_distance(diags, goals, sketch), content, goals)

        # Keep finish() inside try so the "result" event is written before
        # finally closes the session file handle.
        return finish(False, max_steps)

    finally:
        if file_lock:
            file_lock.close()
        # Release the lean --server subprocess and the session JSONL
        # handle even if an unexpected exception escapes the loop.
        if lsp_client:
            lsp_client.close()
        session.close()


def prove_best_of(
    statement: str,
    n_attempts: int = 1,
    max_steps: int = 20,
    verbose: bool = True,
    problem_id: str | None = None,
    goal_feedback: bool = True,
    on_event: Callable[[dict], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    record_session: bool = True,
    skip_hammers: bool = False,
    temperature: float = 0.2,
    temperature_delta: float = 0.4,
    difficulty: str | None = None,
    model_name: str | None = None,
    lemma_plan: bool | None = None,
    full_file: bool = False,
    adaptive_steps: bool = False,
    early_stop: bool = True,
    notes: str = "",
) -> Result:
    """Best-of-N search: run up to N independent repair trajectories.

    Diversity comes from a temperature ramp (attempt 1 uses `temperature`,
    each later attempt adds `temperature_delta`). Hammers are deterministic,
    so later attempts skip them. Returns the first proved attempt; if none
    proves, returns the attempt that got furthest (highest `steps` reached).
    Each attempt gets its own session record; all results are kept on
    Result.attempts (index 0 = attempt 1).
    """
    return _best_of_attempts(
        prove,
        statement,
        n_attempts=n_attempts,
        max_steps=max_steps,
        verbose=verbose,
        problem_id=problem_id,
        goal_feedback=goal_feedback,
        on_event=on_event,
        should_stop=should_stop,
        record_session=record_session,
        skip_hammers=skip_hammers,
        temperature=temperature,
        temperature_delta=temperature_delta,
        difficulty=difficulty,
        model_name=model_name,
        lemma_plan=lemma_plan,
        full_file=full_file,
        adaptive_steps=adaptive_steps,
        early_stop=early_stop,
        notes=notes,
    )


def _best_of_attempts(
    prove_fn: Callable[..., Result],
    statement: str,
    *,
    n_attempts: int = 1,
    max_steps: int = 20,
    verbose: bool = True,
    problem_id: str | None = None,
    goal_feedback: bool = True,
    on_event: Callable[[dict], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    record_session: bool = True,
    skip_hammers: bool = False,
    temperature: float = 0.2,
    temperature_delta: float = 0.4,
    difficulty: str | None = None,
    model_name: str | None = None,
    lemma_plan: bool | None = None,
    full_file: bool = False,
    adaptive_steps: bool = False,
    early_stop: bool = True,
    notes: str = "",
) -> Result:
    """Shared best-of-N driver; ``prove_fn`` is injected so the loop.py facade
    can route through its own (monkeypatchable) ``prove`` without duplicating
    this temperature-ramp body."""
    from dataclasses import replace

    n = max(1, n_attempts)
    results: list[Result] = []
    for i in range(1, n + 1):
        # Per-attempt cancellation: honour a stop request between attempts so
        # a surface can halt a best-of-N search cleanly, not just mid-attempt.
        if should_stop and should_stop():
            break
        temp = temperature + temperature_delta * (i - 1)
        r = prove_fn(
            statement,
            max_steps=max_steps,
            verbose=verbose,
            problem_id=problem_id,
            goal_feedback=goal_feedback,
            on_event=on_event,
            should_stop=should_stop,
            record_session=record_session,
            skip_hammers=skip_hammers or i > 1,
            temperature=temp,
            difficulty=difficulty,
            model_name=model_name,
            lemma_plan=lemma_plan,
            full_file=full_file,
            adaptive_steps=adaptive_steps,
            **({"notes": notes} if notes else {}),
        )
        results.append(r)
        if (early_stop and r.proved) or r.refutation or r.error:
            break

    if not results:
        return Result(
            statement=statement,
            proved=False,
            steps=0,
            seconds=0.0,
            stopped=True,
            attempts=[],
        )

    best = next((r for r in results if r.proved or r.refutation or r.error), None) or max(
        results, key=lambda r: r.steps
    )
    if len(results) > 1:
        return replace(
            best,
            seconds=sum(r.seconds for r in results),
            **attempt_totals(results),
            attempts=results,
        )
    best.attempts = results
    return best
