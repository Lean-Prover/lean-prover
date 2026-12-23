"""Decides whether a file the model wrote really proves the given theorem.

Lean accepting a file is not enough: it may rest on `sorry` or an extra axiom,
or state something else than it seems to (a local instance can redefine `≤`).
So the compiled file is examined by :mod:`agent.check` against the original
statement, which we compile on our own.
"""

from __future__ import annotations

import os
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import check, lean, leantool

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
_CONTEXT_RE = re.compile(r"^(?:import|open|universe)\b[^\n]*$", re.MULTILINE)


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


def _statement_mismatch(text: str, expected_signature: str) -> str | None:
    """Text comparison, used only when the Lean audit is switched off."""
    expected = expected_signature.strip()
    # Drop the proof body (and any trailing `:= by`) so only the declaration
    # remains; a bare signature with no `:= by` is left intact.
    parts = re.split(r":=\s*by\b", expected)
    if len(parts) > 1:
        expected = ":= by".join(parts[:-1]).strip()
    # The declaration keyword (theorem/lemma/example/def) is incidental.
    expected = re.sub(r"^(?:theorem|lemma|example|def)\s+", "", expected)
    norm_expected = re.sub(r"\s+", " ", expected).strip()
    if not norm_expected:
        return None
    name = norm_expected.split(" ", 1)[0]
    norm_text = re.sub(r"\s+", " ", text)
    if norm_expected in norm_text:
        return None
    return f"statement mismatch for {name}: expected '{norm_expected}' not found in file"


# ---- the audit ----

_specs: OrderedDict[tuple[Path, str], check.Module] = OrderedDict()
_specs_lock = threading.Lock()


def _spec_module(project: leantool.Project, workdir: Path, text: str, timeout: float) -> check.Module:
    """The statement to prove, compiled. Kept for retries of the same problem."""
    key = (project.root, text)
    with _specs_lock:
        if key in _specs:
            _specs.move_to_end(key)
            return _specs[key]
    source = workdir / "Spec.lean"
    source.write_text(text, encoding="utf-8")
    spec = check.compile_spec(project, source, dict(leantool.PLAIN_SETUP), workdir, timeout)
    if not spec.written():
        raise leantool.LeanToolError("the expected statement declares nothing that could be checked")
    with _specs_lock:
        _specs[key] = spec
        while len(_specs) > 128:
            _specs.popitem(last=False)
    return spec


def _last_declaration(text: str) -> re.Match | None:
    found = list(_DECL_RE.finditer(lean.mask_comments(text)))
    return found[-1] if found else None


def _name_example(text: str, at: re.Match) -> str:
    """Lean forgets an `example` once it is checked. Give it a name to audit."""
    return f"{text[:at.start('keyword')]}theorem prover_example{text[at.end('keyword'):]}"


def _specs_to_try(text: str, signature: str) -> list[str]:
    """The statement on its own, with our header; if that does not compile,
    with the imports and `open`s of the file. Those only choose names, while
    instances, notation and definitions could change what a statement says."""
    from .prover_loop import HEADER

    stated = lean.split_signature(signature) + "\n  sorry\n"
    context = "\n".join(_CONTEXT_RE.findall(lean.mask_comments(text)))
    return [HEADER + stated, f"{context}\n\n{stated}"]


def _examine(text: str, lean_dir: Path, signature: str | None, timeout: float) -> check.Report:
    """Compile `text` and compare it with the statement it should prove."""
    if signature is not None:
        wanted = _last_declaration(lean.split_signature(signature))
        if wanted is None:
            raise leantool.LeanToolError(
                "the expected statement must be a whole theorem, such as `theorem foo (n : ℕ) : n = n`")
        if wanted["keyword"] == "example":
            here = _last_declaration(text)
            if here is None or here["keyword"] != "example":
                return check.Report(file="", findings=[check.Finding("missing", "the `example` to prove is not here")])
            text = _name_example(text, here)
            signature = _name_example(lean.split_signature(signature), wanted)
    project = leantool.open_project(lean_dir / "Proof.lean")

    def load_spec() -> check.Module | None:
        if signature is None:
            return None
        first, second = _specs_to_try(text, signature)
        with project.workdir() as workdir:
            try:
                return _spec_module(project, workdir, first, timeout)
            except leantool.LeanToolError as exc:
                try:
                    return _spec_module(project, workdir, second, timeout)
                except leantool.LeanToolError:
                    raise exc from None

    with project.workdir() as workdir, ThreadPoolExecutor(1) as pool:
        spec = pool.submit(load_spec)
        source = workdir / "Proof.lean"
        source.write_text(text, encoding="utf-8")
        return check.verify(project, source, dict(leantool.PLAIN_SETUP), workdir, spec=spec.result, timeout=timeout)


def audit_file(lean_file: Path, lean_dir: Path, expected_signature: str | None = None,
               timeout: int = 60) -> ValidationResult:
    """Audit a file that already compiled.

    PROVER_SKIP_AXIOM_AUDIT=1 replaces the audit by a text comparison: fast,
    but it can be fooled. If the audit cannot run, the proof is not accepted.
    """
    text = lean_file.read_text(encoding="utf-8", errors="replace") if lean_file.exists() else ""
    injections = _find_axiom_injections(text, _trusted(expected_signature))
    if injections:
        return ValidationResult(ok=False, reason=f"not allowed in a proof: {', '.join(injections)}", output=text[:4000], axioms_found=injections)
    if os.environ.get("PROVER_SKIP_AXIOM_AUDIT") == "1":
        reason = _statement_mismatch(text, expected_signature) if expected_signature else None
        return ValidationResult(ok=reason is None, reason=reason or "kernel audit skipped (PROVER_SKIP_AXIOM_AUDIT=1)",
                                output=text[:4000] if reason else "", axioms_found=[])
    try:
        report = _examine(text, lean_dir, expected_signature, max(timeout, 180))
    except leantool.LeanToolError as exc:
        return ValidationResult(ok=False, reason=f"the audit could not run: {exc}", output="", axioms_found=[])
    if report.ok:
        return ValidationResult(ok=True, reason="audit passed", output="", axioms_found=[])
    why = "; ".join(f.text for f in report.findings[:4])
    bad = sorted({a for t in report.theorems for a in t["axioms"]} - check.STANDARD_AXIOMS)
    return ValidationResult(ok=False, reason=f"audit failed: {why}", output="", axioms_found=bad)


_AXIOMS_RE = re.compile(r"' (?:depends on axioms: \[([^\]]*)\]|does not depend on any axioms)")


def audit_own(lean_file: Path, lean_dir: Path, signature: str, timeout: int = 180) -> ValidationResult:
    """Audit a proof that automation wrote. One compile is enough for it.

    The file is the statement as it was given, followed by a script of ours.
    Nothing in front of the statement could change what it means, and our
    scripts do not tamper with Lean, so its own list of axioms can be trusted.
    Whatever does not come out clean gets the full audit.
    """
    from .prover_loop import HEADER

    text, stated = lean_file.read_text(encoding="utf-8"), HEADER + lean.split_signature(signature)
    at = _last_declaration(stated)
    if at is not None and at["keyword"] == "example":
        text, stated = _name_example(text, at), _name_example(stated, at)
        at = _last_declaration(stated)
    name = re.match(r"\s+((?:«[^»]*»|[^\s:(){}\[\]⦃«])+)", stated[at.end("keyword"):]) if at else None
    if name and text.startswith(stated) and os.environ.get("PROVER_SKIP_AXIOM_AUDIT") != "1":
        try:
            project = leantool.open_project(lean_dir / "Proof.lean")
            with project.workdir() as workdir:
                source = workdir / "Proof.lean"
                source.write_text(f"{text}\n\n#print axioms {name[1].rstrip('.')}\n", encoding="utf-8")
                compiled = leantool.compile_file(project, source, dict(leantool.PLAIN_SETUP), check.MODULE, workdir, timeout)
        except leantool.LeanToolError as exc:
            return ValidationResult(ok=False, reason=f"the audit could not run: {exc}", output="", axioms_found=[])
        if errors := compiled.errors():
            return ValidationResult(ok=False, reason=f"audit failed: {errors[0]['text']}", output="", axioms_found=[])
        listed = [m for m in (_AXIOMS_RE.search(message["text"]) for message in compiled.messages) if m]
        if listed and {a.strip() for a in (listed[-1][1] or "").split(",")} <= {*check.STANDARD_AXIOMS, ""}:
            return ValidationResult(ok=True, reason="audit passed", output="", axioms_found=[])
    return audit_file(lean_file, lean_dir, expected_signature=signature, timeout=timeout)


def validate_file(lean_file: Path, lean_dir: Path, expected_signature: str | None = None, timeout: int = 60) -> ValidationResult:
    """Compile a file and audit it."""
    text = lean_file.read_text(encoding="utf-8", errors="replace") if lean_file.exists() else ""
    injections = _find_axiom_injections(text, _trusted(expected_signature))
    if injections:
        return ValidationResult(ok=False, reason=f"not allowed in a proof: {', '.join(injections)}", output=text[:4000], axioms_found=injections)
    proved, output = lean.check_file(lean_file, lean_dir, timeout=timeout)
    if not proved:
        return ValidationResult(ok=False, reason="lean check failed", output=output, axioms_found=[])
    return audit_file(lean_file, lean_dir, expected_signature=expected_signature, timeout=timeout)


def validate_text(text: str, lean_dir: Path, expected_signature: str | None = None, timeout: int = 60) -> ValidationResult:
    """Validate Lean source. Without any `import` it gets our usual header."""
    import tempfile

    if not re.search(r"^\s*(?:module\b.*\n\s*)?(?:public\s+)?import\b", lean.mask_comments(text), re.MULTILINE):
        from .prover_loop import HEADER

        text = HEADER + text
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
