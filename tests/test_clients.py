"""The client comparison checks independent execution and the input receipts."""
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.proofkit.toolchain import PIN
from clients import compare

SOURCES = {"A": "a" * 64, "B": "b" * 64}


def reply():
    return {"tools": ["check_file", "proof_steps"], "protocol": "test", "verified": True,
            "check": {"ok": True, "verified": True, "verdict": "verified", "partial": False,
                      "audit_ok": True, "target_matched": True, "replayed": True, "file": "A", "spec": "B", "seconds": 3, "findings": [],
                      "targets": ["goal"], "theorems": [{"name": "goal", "line": 1, "axioms": []}],
                      "axioms": [], "allowed_axioms": [], "source_sha256": SOURCES["A"], "spec_sha256": SOURCES["B"],
                      "scope": "theorem", "olean_sha256": "c" * 64,
                      "toolchain": {"pin": PIN, "lean_sha256": "d" * 64, "leanchecker_sha256": "e" * 64,
                                    "inspector_source_sha256": "f" * 64},
                      "receipt": {"sha256": dict(SOURCES)}}}


def test_compare_clients_ignores_only_order_and_elapsed_time():
    mcp, rpc = reply(), reply()
    rpc["tools"].reverse()
    rpc["check"]["seconds"] = 12
    assert compare._compare(mcp, rpc, SOURCES)["verified"]
    for r in mcp, rpc:
        r["verified"] = False
        r["check"].update(ok=False, replayed=False, findings=[{"kind": "statement"}])
    assert not compare._compare(mcp, rpc, SOURCES)["verified"]


@pytest.mark.parametrize("field", ["ok", "replayed", "findings", "receipt", "tools", "verified"])
def test_mismatches_never_pass(field):
    a = reply()
    b = deepcopy(a)
    if field in b:
        b[field] = [] if field == "tools" else False
    else:
        b["check"][field] = False
    with pytest.raises(ValueError):
        compare._compare(a, b, SOURCES)


@pytest.mark.parametrize("key", ["ok", "replayed", "theorems"])
def test_two_clients_must_agree_on_json_types(key):
    mcp = reply()
    rpc = deepcopy(mcp)
    if key == "theorems":
        rpc["check"][key][0]["line"] = True
    else:
        rpc["check"][key] = 1
    with pytest.raises(ValueError, match="disagree"):
        compare._compare(mcp, rpc, SOURCES)


@pytest.mark.parametrize("target", ["File.lean", "Spec.lean"])
def test_client_comparison_stops_after_same_byte_replacement(tmp_path, monkeypatch, target):
    monkeypatch.chdir(tmp_path)
    for name in ("File.lean", "Spec.lean"):
        Path(name).write_text("theorem t : True := by trivial")
    calls = []

    def substitute(*args):
        calls.append(args)
        next_file = Path("Next.lean")
        next_file.write_bytes(Path(target).read_bytes())
        next_file.replace(target)
        return reply()

    monkeypatch.setattr(compare, "_run", substitute)
    with pytest.raises(ValueError, match="source changed"):
        compare.compare("File.lean", "Spec.lean", "unused")
    assert len(calls) == 1


def test_two_stale_or_unreplayed_reports_are_not_proof():
    data = reply()
    with pytest.raises(ValueError, match="receipt"):
        compare._compare(data, data, {**SOURCES, "B": "changed"})
    data["check"]["replayed"] = False
    with pytest.raises(ValueError, match="verification"):
        compare._compare(data, data, SOURCES)


def test_reject_mutated_files_and_same_specification(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a, b = Path("File.lean"), Path("Spec.lean")
    a.touch()
    b.touch()
    with pytest.raises(ValueError, match="separate"):
        compare.compare(a, a, "unused")

    def run(*args):
        a.write_text("modified")
        return reply()

    monkeypatch.setattr(compare, "_run", run)
    with pytest.raises(ValueError, match="source changed"):
        compare.compare(a, b, "unused")


def test_client_error_is_distinct_from_negative_proof(monkeypatch):
    result = SimpleNamespace(returncode=2, stderr="client failed", stdout=json.dumps(reply()))
    monkeypatch.setattr(compare.subprocess, "run", lambda *args, **kw: result)
    with pytest.raises(ValueError, match="client failed"):
        compare._run(["python", "probe"], "A", "B")
    result.returncode = 1
    with pytest.raises(ValueError, match="exit status"):
        compare._run(["python", "probe"], "A", "B")

@pytest.mark.parametrize("key", ["verified", "audit_ok", "target_matched", "verdict", "partial"])
def test_two_diagnostics_do_not_make_a_verdict(key):
    data = reply()
    del data["check"][key]
    with pytest.raises(ValueError, match="verification"):
        compare._compare(data, data, SOURCES)


@pytest.mark.parametrize("change", [
    {"theorems": []}, {"targets": ["definition"]}, {"spec_sha256": "different"},
    {"state": "stale"}, {"outcome": "rejected"}, {"scope": "file"}, {"olean_sha256": "missing"},
    {"toolchain": {}}, {"certificate": None}, {"allowed_axioms": ["unreviewed"]},
    {"theorems": [{"name": "goal", "line": 0, "axioms": []}]},
    {"theorems": [{"name": "goal", "line": 1, "axioms": ["unlisted"]}]},
])
def test_matching_client_claims_still_need_a_bound_theorem(change):
    data = reply()
    data["check"].update(change)
    with pytest.raises(ValueError, match="verification"):
        compare._compare(data, deepcopy(data), SOURCES)
