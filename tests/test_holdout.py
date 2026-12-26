"""Check the holdout construction and scoring without requiring Lake."""

import hashlib

import pytest

from benchmark import holdout

SOURCE = b"""import Example
theorem first : True := by trivial
theorem next : True :=
  first
#check next
"""


@pytest.fixture
def pin():
    return {"source_sha256": hashlib.sha256(SOURCE).hexdigest(), "header_through": 1,
            "declarations": [{"name": "first", "start": 2, "end": 2}, {"name": "next", "start": 3, "end": 4}]}


def test_only_context_and_statements_are_kept(pin):
    assert holdout.gap_source(SOURCE, pin) == (
        "import Example\ntheorem first : True := by sorry\n\ntheorem next : True := by sorry\n\n"
    )


def test_rejects_modified_checkout_or_overlapping_statements(pin):
    with pytest.raises(ValueError, match="source changed"):
        holdout.gap_source(SOURCE + b" ", pin)
    with pytest.raises(ValueError, match="range"):
        holdout.gap_source(SOURCE, dict(pin, header_through=2))
    pin["declarations"][1]["name"] = "wrong"
    with pytest.raises(ValueError, match="header"):
        holdout.gap_source(SOURCE, pin)


def test_toolchain_mismatch_is_setup_failure(tmp_path, pin):
    (tmp_path / "lean-toolchain").write_text("other")
    with pytest.raises(ValueError, match="toolchain changed"):
        holdout.run(tmp_path, dict(pin, toolchain="expected"), 60)


def test_complete_report_requires_all_gaps_and_kernel_replay(pin):
    declarations = pin["declarations"]
    evaluation = {"retrieval": False, "reuse_proofs": False, "corpus_growth": False}
    report = {"evaluation": evaluation, "complete": True, "model_calls": 0}
    row = {"check": {"replayed": True, "ok": True, "theorems": declarations},
           "candidate": {"gaps": [{"status": "filled"} for _ in declarations]}}
    assert holdout.validate(row, report, declarations) == "verified"
    for key in evaluation:
        with pytest.raises(ValueError, match="isolation"):
            holdout.validate(row, dict(report, evaluation={**evaluation, key: True}), declarations)
    with pytest.raises(ValueError, match="isolation"):
        holdout.validate(row, dict(report, model_calls=1), declarations)
    row["candidate"]["gaps"].pop()
    with pytest.raises(ValueError, match="cover"):
        holdout.validate(row, report, declarations)
    row["check"]["replayed"] = False
    assert holdout.validate(row, report, declarations) == "unresolved"
