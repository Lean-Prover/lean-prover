"""Lemma-bank planning: prove helper lemmas before the main theorem.

Under ``PROVER_LEMMA_PLAN=1`` the repair loop first asks the model to propose
≤3 helper lemmas that would make the main theorem easy. Each proposed lemma
is (1) compile-checked as a statement, (2) proven by a bounded sub-loop, and
only then (3) prepended to the main file. Unproven or ill-typed lemmas are
dropped, never kept as ``sorry`` — the main theorem is only ever preceded by
genuinely proven helpers.
"""

from __future__ import annotations

import re
import textwrap
from collections.abc import Callable

from . import lean, llm
from .validate import runs_code

MAX_LEMMAS = 3

SYSTEM = f"""You are a Lean 4 / Mathlib proof planner.
Given a theorem signature, propose up to {MAX_LEMMAS} small HELPER LEMMAS that,
if proven, would make the main theorem almost immediate (e.g. via rw/exact).
Output ONLY the helper lemmas, each as a separate theorem ending in `:= by
sorry`, inside ONE ```lean code block. Rules:
- Do NOT restate or rename the main theorem.
- Keep each helper small and self-contained.
- Only state things that are actually true.
- If no helpers are useful, output nothing (an empty reply)."""

_NAME_RE = re.compile(r"^(theorem|lemma|example)\s+([A-Za-z0-9_'.]+)")
_PROOF_RE = re.compile(r"\s*(?::=\s*(?:by|sorry)\b|^```)", re.MULTILINE)


def _normalize_lemma(text: str, idx: int) -> str:
    """Turn one model-suggested lemma into a standalone, renamed declaration."""
    code = llm.extract_lean_code(text).strip()
    m = _NAME_RE.match(code)
    if not m:
        return code
    code = code.replace(m.group(0), f"theorem prover_plan_{idx}", 1)
    return _PROOF_RE.split(code, maxsplit=1)[0].rstrip() + " := by\n  sorry"


def propose_lemmas(
    statement: str,
    model_name: str | None = None,
    lean_dir=None,
    spent: Callable[..., object] = lambda *_: None,
) -> list[str]:
    """Propose + statement-verify up to MAX_LEMMAS helpers. Never raises.

    ``spent`` hears about the tokens used (prompt, completion, total) and their pricing metadata.

    Returns a list of normalized lemma declarations that type-check as
    statements against Mathlib. Proofs are left as ``sorry`` here — callers
    prove them (or drop them).
    """
    import tempfile
    from pathlib import Path

    from .prover_loop import HEADER, _resolve_lean_dir

    lean_dir = lean_dir or _resolve_lean_dir()
    resp = llm.chat(SYSTEM, [{"role": "user", "content": statement}],
                    temperature=0.2, model_name=model_name)
    spent(resp.prompt_tokens, resp.completion_tokens, resp.total_tokens, llm.response_cost(resp, model_name or llm.model()))
    if resp.content.startswith("[LLM error"):
        return []
    chunks = re.split(r"(?=^(?:theorem|lemma)\b)", resp.content, flags=re.MULTILINE)
    out = []
    counter = 0
    for chunk in chunks:
        if not re.match(r"^(?:theorem|lemma)\b", chunk.strip()):
            continue
        counter += 1
        if counter > MAX_LEMMAS:
            break
        decl = _normalize_lemma(chunk, counter)
        if not decl.startswith("theorem prover_plan_") or runs_code(decl):
            continue
        tmp_dir = lean_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix=f"Prover_plan_{counter}_",
            suffix=".lean",
            mode="w",
            encoding="utf-8",
            dir=str(tmp_dir),
            delete=False,
        ) as fh:
            fh.write(HEADER + decl + "\n")
            tmp = Path(fh.name)
        try:
            rc, _out = lean.compile_only(tmp, lean_dir, timeout=90)
        finally:
            tmp.unlink(missing_ok=True)
        if rc == 0:
            out.append(decl)
    return out


def prove_lemmas(
    lemmas: list[str],
    problem_id: str | None,
    max_steps: int = 8,
    model_name: str | None = None,
    spent: Callable[..., object] = lambda *_: None,
) -> list[str]:
    """Prove each lemma with a bounded sub-loop; return proven declarations.

    Non-proven lemmas are silently dropped. Uses ``prove`` without lemma
    planning (no recursion).
    """
    from .loop import prove
    from .prover_loop import run_metadata

    proven: list[str] = []
    for idx, decl in enumerate(lemmas, 1):
        r = prove(decl, max_steps=max_steps, verbose=False,
                  problem_id=f"{problem_id}__lemma_{idx}" if problem_id else None,
                  goal_feedback=False, record_session=False,
                  model_name=model_name, lemma_plan=False)
        spent(r.total_prompt_tokens, r.total_completion_tokens, r.total_tokens, run_metadata(r))
        if r.proved:
            # prove() returns the full compiled file (HEADER + declaration + body),
            # whereas unit tests may return just the tactic body; handle both.
            proof_text = r.proof or ""
            sig = lean.split_signature(decl)
            body_text = proof_text.split(sig, 1)[1] if sig in proof_text else proof_text
            proven.append(sig + "\n" + textwrap.indent(textwrap.dedent(body_text.strip("\n")), "  "))
    return proven
