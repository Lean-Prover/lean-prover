"""The client comparison checks independent execution and the input receipts."""
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from clients import compare


def reply():
    return {"tools": ["check_file", "proof_steps"], "protocol": "test", "verified": True,
            "check": {"ok": True, "replayed": True, "file": "A", "spec": "B", "seconds": 3, "findings": [],
                      "receipt": {"sha256": {"A": "a", "B": "b"}}}}


def test_compare_clients_ignores_only_order_and_elapsed_time():
    mcp, rpc = reply(), reply()
    rpc["tools"].reverse()
    rpc["check"]["seconds"] = 12
    assert compare._compare(mcp, rpc, {"A": "a", "B": "b"})["verified"]
    for r in mcp, rpc:
        r["verified"] = False
        r["check"].update(ok=False, replayed=False, findings=[{"kind": "statement"}])
    assert not compare._compare(mcp, rpc, {"A": "a", "B": "b"})["verified"]


@pytest.mark.parametrize("field", ["ok", "replayed", "findings", "receipt", "tools", "verified"])
def test_mismatches_never_pass(field):
    a = reply()
    b = deepcopy(a)
    if field in b:
        b[field] = [] if field == "tools" else False
    else:
        b["check"][field] = False
    with pytest.raises(ValueError):
        compare._compare(a, b, {"A": "a", "B": "b"})


def test_two_stale_or_unreplayed_reports_are_not_proof():
    data = reply()
    with pytest.raises(ValueError, match="receipt"):
        compare._compare(data, data, {"A": "a", "B": "changed"})
    data["check"]["replayed"] = False
    with pytest.raises(ValueError, match="verification"):
        compare._compare(data, data, {"A": "a", "B": "b"})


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
