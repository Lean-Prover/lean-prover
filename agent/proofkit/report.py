"""Normalize *fresh* native receipts. Deserialization alone conveys no trust."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any

from .toolchain import PIN

PROOF_STATES = (
    "draft", "suggested", "checking", "verified", "refuted", "unresolved",
    "failed", "cancelled", "timed_out", "stale",
)
STANDARD = frozenset({"propext", "Quot.sound", "Classical.choice"})
HEX = re.compile(r"[0-9a-f]{64}")


def digest(text: str | bytes) -> str:
    return hashlib.sha256(text.encode("utf-8") if isinstance(text, str) else text).hexdigest()


def _sha(value: Any) -> bool:
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def historical(record: dict) -> dict:
    """An imported or restored receipt describes a previous check only."""
    result = {**record, "previous_state": record.get("state"), "state": "stale", "outcome": "stale",
              "reason": "Run Lean again against the local specification."}
    for key in ("ok", "verified", "proved"):
        if key in result:
            result[key] = False
    if "verdict" in result:
        result["verdict"] = "unverified"
    return result


def _same(left: Any, right: Any) -> bool:
    """Python container equality treats True and 1 as equal. JSON distinguishes them."""
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)


def _names(items: Any) -> bool:
    return (isinstance(items, list) and all(isinstance(x, str) and x.strip() for x in items)
            and len(set(items)) == len(items))


def _pinned_toolchain(tools):
    return (isinstance(tools, dict) and tools.get("pin") == PIN
            and all(_sha(tools.get(key)) for key in ("lean_sha256", "leanchecker_sha256", "inspector_source_sha256")))


def _pinned_inputs(tools, source, reference, artifact):
    return _pinned_toolchain(tools) and all(_sha(value) for value in (source, reference, artifact))


def _target_evidence(targets, theorems, axioms, allowed, *, declarations=False, theorem=True):
    """Python lists theorem targets. Native targets can also include definitions."""
    if (not _names(targets) or not isinstance(theorems, list)
            or not _names(axioms) or not _names(allowed) or "sorryAx" in allowed
            or not set(axioms) <= set(allowed)):
        return False
    seen = set()
    for item in theorems:
        if (not isinstance(item, dict) or not _names([item.get("name")]) or item["name"] in seen
                or type(item.get("line")) is not int or item["line"] < 1
                or not _names(item.get("axioms")) or not set(item["axioms"]) <= set(axioms)):
            return False
        seen.add(item["name"])
    if not theorem:
        return True
    return bool(seen.intersection(targets)) if declarations else bool(targets) and set(targets) <= seen


def matches_theorem_reply(raw: dict, source_sha256: str, spec_sha256: str) -> bool:
    """Check a fresh local CLI reply under the standard policy, never an imported verdict."""
    if not isinstance(raw, dict) or not _sha(source_sha256) or not _sha(spec_sha256):
        return False
    try:
        if "certificate" in raw:
            return _native_matches(raw, source_sha256, spec_sha256, frozenset(), theorem=True)
        return (all(raw[k] is True for k in ("ok", "verified", "target_matched", "audit_ok", "replayed"))
                and raw["verdict"] == "verified" and raw["partial"] is False
                and raw.get("state", "verified") == raw.get("outcome", "verified") == "verified"
                and raw["findings"] == [] and raw["scope"] == "theorem"
                and raw["source_sha256"] == source_sha256 and raw["spec_sha256"] == spec_sha256
                and _pinned_inputs(raw["toolchain"], source_sha256, spec_sha256, raw["olean_sha256"])
                and _target_evidence(raw["targets"], raw["theorems"], raw["axioms"], raw["allowed_axioms"])
                and raw.get("theorem_targets", raw["targets"]) == raw["targets"]
                and set(raw["allowed_axioms"]) <= STANDARD)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False


def matches_portable_reply(report: dict, source_sha256: str, spec_sha256: str, revision: str, *,
                           expected_targets: tuple[str, ...] | None = None) -> bool:
    """Check a report from this operation against independently supplied identities.

    The caller establishes provenance. This predicate cannot turn historical
    or downloaded data into a new proof result.
    """
    if (not isinstance(report, dict) or report.get("schema") != "lean-prover-report/v1"
            or report.get("scope") != "theorem" or report.get("outcome") != "verified"
            or report.get("state") != "verified" or not isinstance(revision, str)
            or report.get("revision") != revision or not _sha(report.get("environment_sha256"))
            or report.get("source_sha256") != source_sha256 or report.get("spec_sha256") != spec_sha256):
        return False
    try:
        # A portable report leaves some raw check fields in the certificate.
        # Fill omissions only. Conflicting optional fields must survive validation.
        cert = report["certificate"]
        raw = {"ok": True, "verified": True, "verdict": "verified",
               **{k: cert[k] for k in ("partial", "axioms", "allowed_axioms", "declarations_sha256")}, **report}
        if not matches_theorem_reply(raw, source_sha256, spec_sha256):
            return False
        if expected_targets is None:
            return True
        if not isinstance(expected_targets, (list, tuple)) or not _names(list(expected_targets)):
            return False
        names = set(cert["targets"]).intersection(t["name"] for t in report["theorems"])
        return names == set(expected_targets)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False


def matches_file_reply(raw: dict, source_sha256: str) -> bool:
    """Validate file replay only. Never infer a theorem from this result."""
    if not isinstance(raw, dict) or not _sha(source_sha256):
        return False
    try:
        if raw.get("target_matched") is True:
            # A full theorem receipt can also document a replay of this file.
            # No independent specification was provided to this reader.
            return matches_theorem_reply(raw, source_sha256, raw.get("certificate", raw)["spec_sha256"])
        if "certificate" in raw:
            return _native_matches(raw, source_sha256, None, frozenset(), theorem=False)
        return (all(raw[k] is True for k in ("ok", "audit_ok", "replayed"))
                and all(raw[k] is False for k in ("partial", "verified", "target_matched"))
                and raw["verdict"] == "unverified" and raw["scope"] == "file"
                and raw.get("outcome", "unverified") == raw.get("state", "unverified") == "unverified"
                and raw["findings"] == [] and raw["source_sha256"] == source_sha256
                and raw["targets"] == [] and raw.get("theorem_targets", []) == [] and raw["spec_sha256"] == ""
                and _pinned_toolchain(raw["toolchain"]) and _sha(raw["olean_sha256"])
                and _target_evidence([], raw["theorems"], raw["axioms"], raw["allowed_axioms"], theorem=False)
                and set(raw["allowed_axioms"]) <= STANDARD)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False


def matches_declarations_reply(raw: dict, source_sha256: str, spec_sha256: str) -> bool:
    """Comparison evidence for a reference with no named theorem."""
    if (not isinstance(raw, dict) or raw.get("scope") != "declarations"
            or not _sha(source_sha256) or not _sha(spec_sha256)):
        return False
    try:
        if "certificate" in raw:
            return _native_matches(raw, source_sha256, spec_sha256, frozenset(), theorem=False)
        return (all(raw[k] is True for k in ("ok", "audit_ok", "replayed", "target_matched"))
                and raw["verified"] is False and raw["partial"] is False and raw["verdict"] == "unverified"
                and raw.get("outcome", "unverified") == raw.get("state", "unverified") == "unverified"
                and raw["findings"] == [] and raw["source_sha256"] == source_sha256 and raw["spec_sha256"] == spec_sha256
                and raw["targets"] == [] and raw.get("theorem_targets", []) == []
                and _pinned_inputs(raw["toolchain"], source_sha256, spec_sha256, raw["olean_sha256"])
                and _target_evidence([], raw["theorems"], raw["axioms"], raw["allowed_axioms"], theorem=False)
                and set(raw["allowed_axioms"]) <= STANDARD)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False


def _evidence_matches(raw: dict, source: str, reference: str, assumptions: frozenset[str]) -> bool:
    """Check consistency only. A saved or supplied record can never grant trust."""
    try:
        return _matches(raw, source, reference, assumptions)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False


def matches_dependent_reply(raw: dict, source: str) -> bool:
    """Only for an unchanged importer in a fresh dependent review.

    A successfully checked set of definitions or an import-only module is
    useful build evidence. It never establishes a theorem on its own.
    """
    try:
        return _matches(raw, source, source, frozenset(), theorem=False)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False


def _matches(raw: dict, source: str, reference: str, assumptions: frozenset[str], *,
             theorem: bool = True) -> bool:
    """Check a fresh module receipt. Import-only dependents can lack a theorem."""
    if not reference.strip() or not source.strip():
        return False
    return _native_matches(raw, digest(source), digest(reference), assumptions, theorem=theorem)


def _native_matches(raw: dict, source_hash: str, spec_hash: str | None, assumptions: frozenset[str], *,
                    theorem: bool) -> bool:
    cert = raw["certificate"]
    if not isinstance(cert, dict):
        return False
    # The original v1 certificate listed all declarations. Updated v1
    # writers bind the exact subset of named reference theorems as well.
    scoped = "scope" in cert or "theorem_targets" in cert or "theorem_targets" in raw
    file_only = spec_hash is None
    declaration_only = not file_only and not theorem and cert.get("scope") == "declarations"
    expected_verified = not (declaration_only or file_only)
    scope = "file" if file_only else "declarations" if declaration_only else "theorem"
    verdict = "verified" if expected_verified else "unverified"
    expected_match = not file_only
    if (cert["schema"] != "lean-prover/v1"
            or cert["profile"] != "kernel"  # No qualified comparator on the pinned 4.33 distribution.
            or raw["verdict"] != verdict or cert["verdict"] != verdict
            or raw["ok"] is not True or raw["verified"] is not expected_verified or raw["replayed"] is not True
            or raw["audit_ok"] is not True or raw["target_matched"] is not expected_match
            or raw["findings"] != [] or raw["partial"] is not False):
        return False
    if cert["spec_sha256"] != spec_hash or cert["source_sha256"] != source_hash or not _sha(cert["olean_sha256"]):
        return False
    if file_only:
        if (theorem or cert["targets"] != [] or cert["declarations_sha256"] is not None
                or raw["declarations_sha256"] != ""):
            return False
    elif not _sha(cert["declarations_sha256"]) or cert["declarations_sha256"] != raw["declarations_sha256"]:
        return False
    for key in ("theorems", "axioms", "allowed_axioms", "partial", "audit_ok", "target_matched"):
        if not _same(cert[key], raw[key]):
            return False
    # Only a separate local policy can grant extra assumptions.
    if (not isinstance(raw["checkers"], list)
            or not _target_evidence(cert["targets"], raw["theorems"], raw["axioms"], raw["allowed_axioms"],
                                    declarations=True, theorem=theorem or (scoped and expected_verified))
            or not set(raw["allowed_axioms"]) <= STANDARD | assumptions):
        return False
    if scoped:
        targets = cert["theorem_targets"]
        actual = set(cert["targets"]).intersection(t["name"] for t in raw["theorems"])
        if (cert["scope"] != scope or raw["scope"] != scope or not _names(targets)
                or raw["theorem_targets"] != targets or set(targets) != actual
                or bool(targets) != expected_verified):
            return False
    env = cert["environment"]
    if (env["lean"] != PIN or not _sha(env["lean_sha256"]) or not _sha(env["helper_sha256"])
            or ("local_imports_sha256" in env and not _sha(env["local_imports_sha256"]))
            or not _sha(env["options_sha256"]) or not isinstance(env["project_sha256"], dict)
            or not _sha(env["project_sha256"]["lean-toolchain"])
            or not all(_sha(x) for x in env["project_sha256"].values())):
        return False
    for key, expected in (("source_sha256", source_hash), ("spec_sha256", spec_hash),
                          ("environment_sha256", digest(json.dumps(env, sort_keys=True, allow_nan=False))),
                          ("state", verdict), ("outcome", verdict), ("scope", scope)):
        if key in raw and raw[key] != expected:
            return False
    checks = [{k: v for k, v in check.items() if k != "message"} for check in raw["checkers"]]
    names = [c["name"] for c in checks]
    if (not _same(cert["checkers"], checks) or not _names(names) or "leanchecker" not in names
            or not set(names) <= {"leanchecker", "bubblewrap"}
            or any(c["status"] != "passed" or not _sha(c["sha256"])
                   or c.get("independent", False) is not False
                   or (c["name"] == "bubblewrap" and not _sha(c["config_sha256"])) for c in checks)):
        return False
    # Matches checkpoint_json in blood/receipt_json.blood byte for byte.
    evidence = {k: v for k, v in cert.items() if k not in ("sha256", "olean_sha256")}
    return cert["sha256"] == digest(json.dumps(evidence, sort_keys=True, allow_nan=False))


def _fresh_report(raw: dict, source: str, reference: str, *, returncode: int,
                  environment: str, revision: str, duration_ms: int, changed: bool = False,
                  assumptions: frozenset[str] = frozenset(), project: dict[str, str] | None = None) -> dict:
    """Called solely by Engine immediately after its own trusted process exits."""
    state = "unresolved"
    failure = "unavailable"
    reason = str(raw.get("reason") or "Verification evidence is incomplete.")
    try:
        if changed:
            state, reason = "stale", "The checked inputs changed during verification."
        elif returncode == 0 and _evidence_matches(raw, source, reference, assumptions):
            if project is not None and raw["certificate"]["environment"]["project_sha256"] != project:
                state, reason = "stale", "The native report belongs to a different project configuration."
            else:
                state = "verified"
                reason = "Specification matched. Axiom audit and kernel replay passed."
        elif raw.get("verified"):
            state, reason = "failed", "Incomplete, inconsistent or unauthorized verification evidence."
        elif returncode == 0 and raw.get("scope") == "declarations" and raw.get("ok") is True:
            state, failure, reason = "failed", "rejected", "The approved reference contains no named theorem."
        elif any(c["status"] == "timeout" for c in raw.get("checkers", [])):
            state = "timed_out"
        elif raw.get("verdict") == "rejected":
            failure = "rejected"
            kinds = {x.get("kind") for x in raw.get("findings", [])}
            state = "unresolved" if kinds and kinds <= {"gap", "unfinished"} else "failed"
        elif (not raw.get("checkers") or returncode < 0 or
              any(c.get("status") == "unavailable" for c in raw["checkers"])):
            state = "failed"
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        state, reason = "failed", "Malformed native verification evidence."
    certificate = raw.get("certificate")
    if isinstance(certificate, dict) and isinstance(certificate.get("environment"), dict):
        try:
            environment = digest(json.dumps(certificate["environment"], sort_keys=True, allow_nan=False))
        except (TypeError, ValueError, OverflowError, RecursionError):
            certificate = None
            if not changed:
                state, failure, reason = "failed", "unavailable", "Malformed verification environment."
    return {
        "schema": "lean-prover-report/v1", "state": state, "reason": reason[:4096],
        **({"theorem_targets": list(raw["theorem_targets"])}
           if "theorem_targets" in raw and _names(raw["theorem_targets"]) else {}),
        "outcome": failure if state == "failed" else state, "scope": "theorem",
        "source_sha256": digest(source), "spec_sha256": digest(reference),
        "environment_sha256": environment, "revision": revision,
        "checked_at": datetime.now(UTC).isoformat(), "duration_ms": duration_ms,
        "certificate": certificate if isinstance(certificate, dict) else None,
        **{key: [item for item in raw[key] if isinstance(item, dict)] if isinstance(raw.get(key), list) else []
           for key in ("findings", "checkers", "theorems")},
        "replayed": raw.get("replayed") is True,
        "target_matched": raw.get("target_matched") is True, "audit_ok": raw.get("audit_ok") is True,
    }
