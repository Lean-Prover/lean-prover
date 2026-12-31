"""Decides whether a file the model wrote really proves the given theorem.

Lean accepting a file is not enough: it may rest on `sorry` or an extra axiom,
or state something else than it seems to (a local instance can redefine `≤`).
So the compiled file is examined by :mod:`agent.check` against the original
statement, which we compile on our own.
"""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import check, lean, leantool
from .proofkit import digest

# Ways to run a program while a file is being checked. Proofs need none of them.
_PROGRAM_RE = re.compile(
    r"#(?:eval|exit)\b!?"
    r"|\b(?:run_tac|run_cmd|run_meta|run_elab|by_elab|elab|elab_rules|simproc|dsimproc|simproc_decl|dsimproc_decl"
    r"|initialize|builtin_initialize|implemented_by|extern|unsafe|include_str|include_bytes)\b"
    r"|\b(?:Lean|IO)\.|\b(?:open|export|namespace)\s+(?:[\w.]+\s+)*(?:Lean|IO)\b")
_AXIOM_RE = re.compile(r"\baxiom\b", re.IGNORECASE)
_SORRY_RE = re.compile(r"\bsorry\b", re.IGNORECASE)
_CONCAT_AXIOM_RE = re.compile(r'"\s*ax\s*"\s*\+\+\s*"\s*iom\s*"', re.IGNORECASE)
_DECL_RE = re.compile(
    r"^(?P<before>[ \t]*(?:@\[[^\]]*\]\s*|(?:private|protected|noncomputable|nonrec)\s+)*)"
    r"(?P<keyword>theorem|lemma|example|instance|def|abbrev)\b", re.MULTILINE)


def runs_code(text: str, trusted: str = "") -> str | None:
    """The first thing in `text` that would run a program when Lean checks it.

    Compiling is enough to run such code, so this comes before Lean sees a
    reply of a model. `trusted` is the user's own statement, which may use what
    it likes. This is a filter, not a sandbox: PROVER_SANDBOX adds a real one.
    """
    code = lean.mask_comments(text.replace(trusted, " ") if trusted else text)
    hit = _PROGRAM_RE.search(code.replace("«", "").replace("»", ""))
    return hit[0].strip() if hit else None


def _find_axiom_injections(text: str, trusted: str = "") -> list[str]:
    """Cheap look at the source, before Lean runs any of it."""
    code = lean.mask_comments(text)
    hits: list[str] = []
    if _AXIOM_RE.search(code):
        hits.append("axiom")
    if _SORRY_RE.search(code):
        hits.append("sorry")
    if _CONCAT_AXIOM_RE.search(code):
        hits.append("concat-axiom")
    if program := runs_code(text, trusted):
        hits.append(program)
    return hits


def _trusted(signature: str | None) -> str:
    return lean.split_signature(signature) if signature else ""


@dataclass(frozen=True, slots=True)
class ValidationResult:
    ok: bool
    reason: str
    output: str
    axioms_found: list[str]
    evidence: dict | None = None


def _spec_module(project: leantool.Project, workdir: Path, signature: str, timeout: float) -> check.Module:
    """Only the trusted header and statement can supply the specification context."""
    from .prover_loop import HEADER

    source = workdir / "Spec.lean"
    source.write_bytes((HEADER + lean.split_signature(signature) + "\n  sorry\n").encode())
    spec = check.compile_spec(project, source, dict(leantool.PLAIN_SETUP), workdir, timeout)
    if not any(c["kind"] == "theorem" for c in spec.written()):
        raise leantool.LeanToolError("the expected statement declares no theorem")
    return spec


def _last_declaration(text: str) -> re.Match | None:
    found = list(_DECL_RE.finditer(lean.mask_comments(text, literals=True)))
    return found[-1] if found else None


def _name_example(text: str, at: re.Match) -> str:
    """Lean forgets an `example` once it is checked. Give it a name to audit."""
    return f"{text[:at.start('keyword')]}theorem prover_example{text[at.end('keyword'):]}"


def _named_inputs(text: str, signature: str) -> tuple[str, str]:
    """Give anonymous examples the same explicit name on both sides."""
    wanted = _last_declaration(lean.split_signature(signature))
    if wanted is None or wanted["keyword"] not in ("theorem", "lemma", "example"):
        raise leantool.LeanToolError(
            "the expected statement must be a whole theorem, such as `theorem foo (n : ℕ) : n = n`")
    if wanted["keyword"] == "example":
        here = _last_declaration(text)
        if here is None or here["keyword"] != "example":
            raise leantool.LeanToolError("the `example` to prove is not here")
        text = _name_example(text, here)
        signature = _name_example(lean.split_signature(signature), wanted)
    return text, signature


def checked_inputs(text: str, signature: str) -> tuple[str, str]:
    """Exact UTF-8 source and independently selected specification for the audit."""
    from .prover_loop import HEADER

    source, target = _named_inputs(text, signature)
    return source, HEADER + lean.split_signature(target) + "\n  sorry\n"


def matches_proof(statement: str, proof: str, evidence: dict | None) -> bool:
    """Check the consistency of a fresh invocation. Stored reports still require replay."""
    if not (isinstance(evidence, dict) and isinstance(statement, str) and isinstance(proof, str) and proof.strip()):
        return False
    try:
        source, spec = checked_inputs(proof, statement)
    except leantool.LeanToolError:
        return False
    return (evidence.get("statement_sha256") == digest(statement)
            and evidence.get("input_sha256") == digest(proof)
            and evidence.get("scope") == "theorem"
            and check.verified_reply(evidence, digest(source), digest(spec)))


def _examine(text: str, lean_dir: Path, signature: str, timeout: float) -> check.Report:
    """Compile the candidate and the trusted statement independently on every run."""
    text, signature = _named_inputs(text, signature)
    project = leantool.open_project(lean_dir / "Proof.lean")
    before = check.receipt(project)
    with project.workdir() as workdir, ThreadPoolExecutor(1) as pool:
        spec = pool.submit(_spec_module, project, workdir, signature, timeout)
        source = workdir / "Proof.lean"
        source.write_bytes(text.encode())
        report = check.verify(project, source, dict(leantool.PLAIN_SETUP), workdir, spec=spec.result, timeout=timeout)
    if check.receipt(project) != before:
        raise leantool.LeanToolError("the project changed during the audit")
    report.file, report.spec = "Proof.lean", "Spec.lean"
    report.receipt = {k: before[k] for k in ("lean", "project_sha256")}
    report.receipt["sha256"] = {report.file: report.source_sha256, report.spec: report.spec_sha256}
    return report


def audit_file(lean_file: Path, lean_dir: Path, expected_signature: str | None = None,
               timeout: int = 60) -> ValidationResult:
    """Require agreement, an axiom audit and fresh kernel replay for every proof."""
    try:
        data = lean_file.read_bytes()
        text = data.decode("utf-8")
        injections = _find_axiom_injections(text, _trusted(expected_signature))
        if injections:
            return ValidationResult(False, f"not allowed in a proof: {', '.join(injections)}", text[:4000], injections)
        if not expected_signature or not expected_signature.strip():
            return ValidationResult(False, "a separate expected statement is required", "", [])
        if os.environ.get("PROVER_SKIP_AXIOM_AUDIT") == "1":
            return ValidationResult(False, "verification unavailable with PROVER_SKIP_AXIOM_AUDIT=1", "", [])
        report = _examine(text, lean_dir, expected_signature, timeout)
        if lean_file.read_bytes() != data:
            return ValidationResult(False, "the proof changed during verification", "", [])
    except (leantool.LeanToolError, OSError, UnicodeError) as exc:
        return ValidationResult(False, f"the audit could not run: {exc}", "", [])
    if report.verified:
        evidence = {**report.as_dict(), "statement_sha256": digest(expected_signature), "input_sha256": digest(data)}
        if not matches_proof(expected_signature, text, evidence):
            return ValidationResult(False, "the audit returned different inputs", "", [])
        return ValidationResult(True, "audit passed", "", [], evidence)
    why = "; ".join(f.text for f in report.findings[:4]) or "incomplete statement or kernel evidence"
    bad = sorted({a for t in report.theorems for a in t["axioms"]} - check.STANDARD_AXIOMS)
    return ValidationResult(False, f"audit failed: {why}", "", bad)


def audit_own(lean_file: Path, lean_dir: Path, signature: str, timeout: int = 180) -> ValidationResult:
    """Automation and model proposals have the same acceptance criteria."""
    return audit_file(lean_file, lean_dir, expected_signature=signature, timeout=timeout)


def validate_file(lean_file: Path, lean_dir: Path, expected_signature: str | None = None, timeout: int = 60) -> ValidationResult:
    """Compile and audit through the same independent check as the proof loop."""
    return audit_file(lean_file, lean_dir, expected_signature=expected_signature, timeout=timeout)


def validation_source(text: str) -> str:
    """Return the exact source validated by validate_text, including an implicit header."""
    if not re.search(r"^\s*(?:module\b.*\n\s*)?(?:public\s+)?import\b", lean.mask_comments(text), re.MULTILINE):
        from .prover_loop import HEADER

        return HEADER + text
    return text


def validate_text(text: str, lean_dir: Path, expected_signature: str | None = None, timeout: int = 60) -> ValidationResult:
    """Validate Lean source. Without any `import` it gets our usual header."""
    import tempfile

    text = validation_source(text)
    tmp_dir = lean_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".lean", mode="w", encoding="utf-8", delete=False, dir=str(tmp_dir)) as f:
        f.write(text)
        tmp_path = Path(f.name)
    try:
        return validate_file(tmp_path, lean_dir, expected_signature, timeout)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
