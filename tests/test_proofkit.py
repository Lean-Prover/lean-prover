"""Boundary tests for the adapter. The CLI fixture imitates Lean, never a release proof."""

import json
import os
import sys
from pathlib import Path

import pytest

from agent.proofkit import Engine, EngineError, Inspection, digest, historical
from agent.proofkit.engine import Cancelled, Timeout
from agent.proofkit.interactive import describe
from agent.proofkit.modules import imports, local_inputs
from agent.proofkit.report import (
    _evidence_matches,
    matches_declarations_reply,
    matches_dependent_reply,
    matches_portable_reply,
    matches_theorem_reply,
)

ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.getenv("PROVER_BINARY", ROOT / "blood/target/prover"))
SOURCE = "theorem t : True := by trivial\n"
SPEC = "theorem t : True := by sorry\n"


@pytest.fixture
def engine(monkeypatch):
    if not BINARY.is_file():
        pytest.skip("Build the native CLI to run the transport tests.")
    monkeypatch.syspath_prepend(str(ROOT / "blood/tests"))
    monkeypatch.setenv("PROVER_BINARY", str(BINARY))
    from cli_test import CliTest

    case = CliTest()
    case.setUp()
    try:
        (case.cwd / "lean/lakefile.toml").write_text('name = "proofkit"\n')
        (case.cwd / "lean/lean-toolchain").write_text("leanprover/lean4:v4.33.0\n")
        yield Engine(case.cwd / "lean", str(BINARY), trusted=True, env=case.env)
    finally:
        case.doCleanups()


def test_permissions(tmp_path):
    with pytest.raises(EngineError, match="Trust"):
        Engine(tmp_path, sys.executable).verify("Main.lean", SOURCE, SPEC)
    (tmp_path / "linked.lean").symlink_to(tmp_path.parent / "file.lean")
    for path in ["/Main.lean", "../Main.lean", ".git/Keys.lean", "linked.lean", "user.env"]:
        with pytest.raises(EngineError):
            Engine(tmp_path, sys.executable).path(path, require=False)


def test_transport_and_restore(engine):
    file = engine.root / "Main.lean"
    file.write_text(SPEC)
    receipt = engine.verify(file.name, SOURCE, SPEC, revision="original")
    assert receipt["state"] == "verified", receipt
    assert receipt["source_sha256"] == digest(SOURCE)
    assert receipt["spec_sha256"] == digest(SPEC)
    assert receipt["revision"] == "original"
    assert receipt["certificate"]["targets"] == ["t"]
    assert receipt["theorem_targets"] == receipt["certificate"]["theorem_targets"] == ["t"]
    assert receipt["outcome"] == "verified" and receipt["scope"] == "theorem"
    args = digest(SOURCE), digest(SPEC), "original"
    assert matches_portable_reply(receipt, *args, expected_targets=("t",))
    assert not matches_portable_reply(receipt, *args, expected_targets=("other",))
    assert not matches_portable_reply(receipt, *args, expected_targets=("t", "t"))
    assert not matches_portable_reply(receipt, args[0], args[1], "another revision")
    for k, wrong in (("partial", True), ("allowed_axioms", []), ("axioms", ["sorryAx"]),
                     ("declarations_sha256", "b" * 64), ("environment_sha256", ""), ("state", "stale")):
        assert not matches_portable_reply({**receipt, k: wrong}, *args), k
    restored = historical({**receipt, "ok": True, "verified": True, "verdict": "verified"})
    assert restored["state"] == restored["outcome"] == "stale"
    assert not restored["ok"] and not restored["verified"] and restored["verdict"] == "unverified"
    assert file.read_text() == SPEC
    assert engine.steps(file.name, SOURCE)[0]["rows"][0]["goals"] == ["⊢ True"]
    assert not list(engine.root.glob("ProverBranch*.lean"))


def test_unchanged_dependent_receipt_can_never_answer_a_theorem_request(engine):
    definition = "def reviewed_count : Nat := 2\n"
    with engine._branch("Main.lean", definition) as candidate, engine._branch("Main.lean", definition) as spec:
        code, reply = engine.command(["check", candidate, "--against", spec, "--json"])
    assert not code and reply["ok"] and reply["scope"] == "declarations"
    assert matches_dependent_reply(reply, definition)
    assert not matches_dependent_reply(reply, definition + " ")
    assert not matches_dependent_reply({**reply, "verified": True}, definition)
    assert not matches_theorem_reply(reply, digest(definition), digest(definition))
    assert not _evidence_matches(reply, definition, definition, frozenset())
    with engine._branch("Main.lean", definition + SOURCE) as candidate, engine._branch("Main.lean", definition) as spec:
        code, changed = engine.command(["check", candidate, "--against", spec, "--json"])
    assert not code and matches_declarations_reply(changed, digest(definition + SOURCE), digest(definition))
    assert not matches_dependent_reply(changed, definition + SOURCE)
    assert not matches_declarations_reply(changed, digest(definition), digest(definition))
    assert not matches_theorem_reply(changed, digest(definition + SOURCE), digest(definition))
    receipt = engine.verify("Main.lean", definition + SOURCE, definition)
    assert receipt["state"] == "failed" and receipt["outcome"] == "rejected"
    assert receipt["theorem_targets"] == [] and "no named theorem" in receipt["reason"]


def test_reject_missing_or_inconsistent_evidence(engine):
    with engine._branch("Main.lean", SOURCE) as candidate, engine._branch("Main.lean", SPEC) as spec:
        code, reply = engine.command(["check", candidate, "--against", spec, "--json"])
    assert not code and _evidence_matches(reply, SOURCE, SPEC, frozenset())
    for key, value in [
        ("verified", False), ("ok", False), ("partial", True), ("checkers", []),
        ("target_matched", False), ("replayed", False), ("audit_ok", False),
        ("allowed_axioms", ["sorryAx"]), ("theorems", []), ("findings", [{"kind": "gap"}]),
    ]:
        assert not _evidence_matches({**reply, key: value}, SOURCE, SPEC, frozenset())
    assert not _evidence_matches(reply, SOURCE + " ", SPEC, frozenset())
    assert not _evidence_matches(reply, SOURCE, SPEC + " ", frozenset())
    cert = reply["certificate"]
    cert["environment"]["lean_sha256"] = "0" * 64
    assert not _evidence_matches(reply, SOURCE, SPEC, frozenset())
    cert["allowed_axioms"].append("newAx")
    reply["allowed_axioms"].append("newAx")
    cert["sha256"] = digest(json.dumps(
        {k: v for k, v in cert.items() if k not in {"sha256", "olean_sha256"}}, sort_keys=True
    ))
    assert not _evidence_matches(reply, SOURCE, SPEC, frozenset())


def test_missing_toolchain(tmp_path):
    if not BINARY.is_file():
        pytest.skip("Build the native CLI to run this check.")
    (tmp_path / "lakefile.toml").write_text('name = "missing"\n')
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.33.0\n")
    engine = Engine(tmp_path, str(BINARY), trusted=True, env={"PATH": str(tmp_path), "HOME": str(tmp_path)})
    result = engine.verify("Main.lean", SOURCE, SPEC)
    assert result["state"] == "failed" and result["outcome"] == "unavailable"
    assert not result["replayed"]
    assert not list(tmp_path.glob("ProverBranch*.lean"))


def test_cancel_and_fail_cleanly(tmp_path):
    with pytest.raises(EngineError, match="Invalid reply"):
        Engine(tmp_path, sys.executable, trusted=True).command(
            ["-I", "-c", """print('{"duration_ms":1e999}')"""])
    with pytest.raises(Cancelled):
        Engine(tmp_path, sys.executable, trusted=True, cancelled=lambda: True).verify(
            "Main.lean", SOURCE, SPEC
        )
    with pytest.raises(Timeout):
        Engine(tmp_path, sys.executable, trusted=True, timeout=.05).command(
            ["-I", "-c", "import time;time.sleep(3)"])
    assert not list(tmp_path.glob("ProverBranch*.lean"))


def test_stale_on_external_edit(engine, monkeypatch):
    native = engine.command

    def change(*args, **kwargs):
        reply = native(*args, **kwargs)
        (engine.root / "Main.lean").write_text("new disk content")
        return reply

    monkeypatch.setattr(engine, "command", change)
    assert engine.verify("Main.lean", SOURCE, SPEC)["state"] == "stale"


def test_inspector_cancellation_and_timeout(engine):
    name = "File α.lean"
    (engine.root / name).write_text(SPEC)
    with Inspection() as session:
        engine.inspection = session
        engine.timeout = 0.000001
        with pytest.raises(Timeout):
            engine.inspect(name, "𝔸ab\nnext", 1, 2)
        assert session._proc is None
        engine.timeout = 10
        first = engine.inspect(name, "𝔸ab\nnext", 1, 2)
        assert first["document_version"] == 1
        proc = session._proc
        engine.cancelled = lambda: True
        with pytest.raises(Cancelled):
            engine.inspect(name, "𝔸ab\nnext", 1, 2)
    assert proc.poll() is not None


def test_structured_goals_take_precedence_over_markdown(engine, monkeypatch):
    goal = "P Q : Prop\nh : P ∧ Q\n⊢ P"
    monkeypatch.setattr(engine, "inspect", lambda *_: {"goals": [goal], "result": "⊢ False"})
    reply = describe(engine, {"action": "cursor", "path": "Main.lean",
                     "source": SOURCE, "line": 1, "column": 1, "revision": 1})
    assert reply["goals"][0]["target"] == "P"
    assert "report" not in reply


@pytest.mark.parametrize("kind", ["source", "binary", "new_source", "private", "server", "ir"])
def test_import_change_invalidates_result(engine, monkeypatch, kind):
    (engine.root / "Shared.lean").write_text("public import Library.Util\nimport Maybe\n")
    util = engine.root / "Library/Util.lean"
    util.parent.mkdir()
    util.write_text("import Shared\n")
    obj = engine.root / ".lake/build/lib/lean/Library/Util.olean"
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.write_bytes(b"original")
    file = {"source": util, "binary": obj, "new_source": engine.root / "Maybe.lean",
            "private": obj.with_suffix(".olean.private"), "server": obj.with_suffix(".olean.server"),
            "ir": obj.with_suffix(".ir")}[kind]
    native = engine.command

    def change(*args, **kwargs):
        reply = native(*args, **kwargs)
        file.write_text("-- a dependency changed\n")
        return reply

    monkeypatch.setattr(engine, "command", change)
    report = engine.verify("Main.lean", "import Shared\n" + SOURCE, "import Shared\n" + SPEC)
    assert report["state"] == "stale"
    assert report["local_sources_sha256"] != digest("{}")
    assert file.relative_to(engine.root).as_posix() in engine.checked_inputs


@pytest.mark.parametrize("source,expected", [
    ("\ufeffmodule\r\npublic meta import all Shared.α\r\nimport Second\n", ["Shared.α", "Second"]),
    ("import /- nested /- note -/ -/ Shared\n", ["Shared"]),
    ("/-\nimport Phantom\n-/ import Actual -- import Fake\n", ["Actual"]),
    ("import\n /- block -/\n A.B\npublic import all\n C\n", ["A.B", "C"]),
    ("prelude\nimport A import B\nnamespace C\n", ["A", "B"]),
    ("import A.«if»\nimport «File Name»\n", ["A.if", "File Name"]),
    ("public import A.B C -- import D\nimport E\n", ["A.B", "C", "E"]),
    ('def text := "test\nimport Fake\n"\n', []),
    ('def text := r#"\nimport Fake\n"#\n', []),
    ("import «../outside»\n", []),
])
def test_import_header_only(source, expected):
    assert list(imports(source)) == expected


@pytest.mark.parametrize("where", ["spec", "candidate"])
def test_comment_separated_transitive_import_invalidates_review(engine, monkeypatch, where):
    (engine.root / "Local.lean").write_text("import /- first\n /- detail -/ -/ More\n")
    more = engine.root / "More.lean"
    more.write_text("def count := 2\n")
    native = engine.command

    def change(*args, **kwargs):
        reply = native(*args, **kwargs)
        more.write_text("def count := 3\n")
        return reply

    monkeypatch.setattr(engine, "command", change)
    head = "/-\nimport Ghost\n-/\nimport /- comment -/ Local\n"
    report = engine.verify("Main.lean", (head if where == "candidate" else "") + SOURCE,
                           (head if where == "spec" else "") + SPEC)
    assert report["state"] == "stale"
    assert "More.lean" in engine.checked_inputs and "Ghost.lean" not in engine.checked_inputs


@pytest.mark.parametrize("name", ["Main.lean", "lean-toolchain", "lakefile.toml"])
def test_same_content_replacement_during_verification_is_stale(engine, monkeypatch, name):
    (engine.root / "Main.lean").write_text(SPEC)
    path = engine.root / name
    native = engine.command

    def replace(*args, **kwargs):
        reply = native(*args, **kwargs)
        other = engine.root / "replacement"
        other.write_bytes(path.read_bytes())
        os.replace(other, path)
        return reply

    monkeypatch.setattr(engine, "command", replace)
    assert engine.verify("Main.lean", SOURCE, SPEC)["state"] == "stale"


def test_local_modules_nonstandard_root_and_links(tmp_path):
    project = tmp_path / "project"
    file = project / "src/lib/Local.lean"
    file.parent.mkdir(parents=True)
    (project / "lakefile.toml").write_text(
        'srcDir = "src"\n[[lean_lib]]\nsrcDir = "lib"\n[[lean_lib]]\nsrcDir = "../.."\n'
    )
    file.write_text("import Local\nimport Link\n")
    other = tmp_path / "Other.lean"
    other.write_text("ignored")
    (project / "Link.lean").symlink_to(other)

    def snapshot():
        return local_inputs(project, "import Other", "import all Local", lambda: None)

    before = snapshot()
    other.write_text("unrelated")
    assert snapshot() == before
    file.write_text("import Local\n")
    assert snapshot() != before
    with pytest.raises(Cancelled):
        local_inputs(project, "import Local", "", lambda: (_ for _ in ()).throw(Cancelled()))


def test_proposal_precheck_is_bound_to_candidate_only(engine, monkeypatch):
    monkeypatch.setattr(engine, "inspect", lambda *_: {"goals": ["⊢ True"]})
    monkeypatch.setattr(engine, "steps", lambda *_: [])
    request = {"action": "inspect", "path": "Main.lean", "specification": SPEC, "source": SPEC,
               "line": 1, "column": len(SPEC), "revision": 12}
    reply = describe(engine, request)
    hint = reply["suggestion"]
    assert hint["checked"] and hint["code"] == "trivial"
    assert hint["candidate_sha256"] == digest(SOURCE)
    assert reply["source_sha256"] == digest(SPEC)
    assert "report" not in reply and reply["goals"][0]["target"] == "True"
    monkeypatch.setattr(engine, "verify", lambda *_, **__: {
        "source_sha256": digest(SPEC), "spec_sha256": digest(SPEC), "state": "verified",
        "reason": "different buffer"
    })
    assert not describe(engine, request)["suggestion"]["checked"]
    assert not describe(engine, {**request, "action": "cursor"})["suggestion"]["checked"]


def test_language_service_reopens_after_local_module_changes(engine):
    # The existing transport fixture exercises URI and UTF-16 conversion.
    path = "Doc α.lean"
    text = "import Local\n-- 𝔸\n" + SPEC
    (engine.root / path).write_text(text)
    local = engine.root / "Local.lean"
    local.write_text("import Another\n")
    with Inspection() as session:
        engine.inspection = session
        assert engine.inspect(path, text, 2, 2)["document_version"] == 1
        first = session._proc
        assert engine.inspected_inputs["Another.lean"] is None
        assert engine.inspect(path, text, 2, 3)["document_version"] == 1
        assert session._proc is first
        (engine.root / "Another.lean").write_text("-- local module appeared\n")
        assert engine.inspect(path, text, 2, 3)["document_version"] == 1
        assert session._proc is not first and first.poll() is not None
        assert engine.inspected_inputs["Another.lean"] is not None
        second = session._proc
        local.write_text("-- no further imports\n")
        engine.inspect(path, text, 2, 2)
        assert session._proc is not second and "Another.lean" not in engine.inspected_inputs

def test_language_service_tracks_commented_imports_and_same_content_settings(engine):
    path = "Doc α.lean"
    text = "import /- attached -/ Local\n-- 𝔸\n" + SPEC
    (engine.root / path).write_text(text)
    local = engine.root / "Local.lean"
    local.write_text("/-\nimport Ghost\n-/\nimport More\n")
    with Inspection() as session:
        engine.inspection = session
        engine.inspect(path, text, 2, 2)
        first = session._proc
        assert "Local.lean" in engine.inspected_inputs and "More.lean" in engine.inspected_inputs
        assert "Ghost.lean" not in engine.inspected_inputs
        (engine.root / "Ghost.lean").touch()
        engine.inspect(path, text, 2, 2)
        assert session._proc is first
        config = engine.root / "lakefile.toml"
        config.write_bytes(config.read_bytes())
        engine.inspect(path, text, 2, 2)
        assert session._proc is not first and first.poll() is not None
        second = session._proc
        local.write_text("-- removed\n")
        engine.inspect(path, text, 2, 2)
        assert session._proc is not second and "More.lean" not in engine.inspected_inputs


@pytest.mark.parametrize("view", ["goals", "proof_steps"])
def test_oneshot_analysis_discards_a_changed_import(engine, monkeypatch, view):
    text = "import /- review -/ Local\n" + SPEC
    path = "Main.lean"
    (engine.root / path).write_text(SPEC)
    local = engine.root / "Local.lean"
    local.write_text("-- initial")

    def changed(tool, args):
        local.write_text("-- changed")
        return {"sha256":digest(text), "action":"goals", "proofs":[]}

    monkeypatch.setattr(engine, "call", changed)
    with pytest.raises(EngineError, match="project change"):
        if view == "goals":
            engine.inspect(path, text, 2, 2)
        else:
            engine.steps(path, text)


def test_selected_project_cannot_inherit_another_lakefile(engine, monkeypatch):
    nested = engine.root / "Inner"
    nested.mkdir()
    (nested / "lakefile.lean").touch()
    monkeypatch.setattr(engine, "command", lambda *a, **k: pytest.fail("unexpected invocation"))
    with pytest.raises(EngineError, match="nested"):
        engine.verify("Inner/Main.lean", SOURCE, SPEC)
    (engine.root / "lakefile.toml").unlink()
    assert (engine.root.parent / "lakefile.toml").is_file()
    with pytest.raises(EngineError, match="root"):
        engine.verify("Main.lean", SOURCE, SPEC)
    assert not list(engine.root.rglob("ProverBranch*.lean"))


def test_duplicate_fields_never_enter_a_native_reply(tmp_path):
    with pytest.raises(EngineError, match="Invalid reply"):
        Engine(tmp_path, sys.executable, trusted=True).command(
            ["-I", "-c", """print('{"certificate":{"verified":false,"verified":true}}')"""])


def test_consistent_hash_does_not_make_bad_receipts_acceptable(engine):
    from copy import deepcopy

    with engine._branch("Main.lean", SOURCE) as candidate, engine._branch("Main.lean", SPEC) as spec:
        code, reply = engine.command(["check", candidate, "--against", spec, "--json"])
    assert not code and _evidence_matches(reply, SOURCE, SPEC, frozenset())

    # Keep outer fields and hashes consistent to exercise the policy itself.
    for key, value in [
        ("theorem_targets", ["incidental"]), ("theorem_targets", []), ("theorem_targets", ["t", "t"]),
        ("scope", "declarations"), ("scope", "file_snapshot"),
        ("theorems", [{"name": "t", "line": 1, "axioms": ["propext"]}]),
        ("theorems", [{"name": "t", "line": True, "axioms": []}]),
        ("theorems", [{"name": "t", "line": 1, "axioms": "propext"}]),
        ("theorems", [reply["theorems"][0]] * 2),
        ("theorems", [{"name": "unrelated", "line": 1, "axioms": []}]),
        ("theorems", [{"name": "t", "line": 1, "axioms": ["sorryAx"]}]),
        ("targets", ["t", "t"]), ("targets", [" "]), ("allowed_axioms", ["propext"] * 2),
        ("checkers", reply["checkers"] * 2),
        ("checkers", [*reply["checkers"], {**reply["checkers"][0], "name": "unreviewed"}]),
        ("checkers", [{**reply["checkers"][0], "sha256": ""}]),
        ("environment", {**reply["certificate"]["environment"], "lean": "another release"}),
        ("environment", {**reply["certificate"]["environment"], "project_sha256": {}}),
    ]:
        changed = deepcopy(reply)
        cert = changed["certificate"]
        if key in changed:
            changed[key] = value
        cert[key] = ([{k: v for k, v in item.items() if k != "message"} for item in value]
                     if key == "checkers" else value)
        cert["sha256"] = digest(json.dumps(
            {k: v for k, v in cert.items() if k not in {"sha256", "olean_sha256"}}, sort_keys=True))
        assert not _evidence_matches(changed, SOURCE, SPEC, frozenset()), key


def test_wrong_environment_and_outcome_categories(engine, monkeypatch):
    from agent.proofkit.report import _fresh_report

    with engine._branch("Main.lean", SOURCE) as candidate, engine._branch("Main.lean", SPEC) as spec:
        code, reply = engine.command(["check", candidate, "--against", spec, "--json"])
    assert not code
    monkeypatch.setattr(engine, "command", lambda *a, **k: (code, reply))
    (engine.root / "lakefile.toml").write_text('name = "different"')
    assert engine.verify("Main.lean", SOURCE, SPEC)["outcome"] == "stale"
    for raw, expected in [
        ({"verdict": "rejected", "findings": [{"kind": "statement"}]}, "rejected"),
        ({"verdict": "rejected", "findings": [{"kind": "gap"}]}, "unresolved"),
        ({"verdict": "unverified", "checkers": [{"status": "timeout"}]}, "timed_out"),
        ({"verdict": "unverified", "checkers": [{"status": "unavailable"}]}, "unavailable"),
        ({"verified": True, "findings": None, "checkers": ["bad"]}, "unavailable"),
    ]:
        report = _fresh_report(raw, SOURCE, SPEC, returncode=1, environment="0" * 64,
                               revision="1", duration_ms=1)
        assert report["state"] != "verified" and report["outcome"] == expected


def test_unapproved_pin_and_nested_operations_stop_before_execution(engine, monkeypatch):
    monkeypatch.setattr(engine, "command", lambda *a, **k: pytest.fail("unexpected invocation"))
    nested = engine.root / "Unrelated"
    nested.mkdir()
    (nested / "lakefile.toml").touch()
    (nested / "File.lean").write_text(SOURCE)
    (engine.root / "Main.lean").write_text(SOURCE)
    for call, args in [
        ("proof_steps", {"path": "Unrelated/File.lean"}),
        ("check_file", {"path": "Main.lean", "against": "Unrelated/File.lean"}),
        ("project_status", {"path": ".."}), ("build_project", {"path": "Unrelated"}),
    ]:
        with pytest.raises(EngineError, match="nested|trusted Lake root"):
            engine.call(call, args)
    pin = engine.root / "lean-toolchain"
    pin.write_text("leanprover/lean4:nightly")
    with pytest.raises(EngineError, match="lean-toolchain"):
        engine.verify("Main.lean", SOURCE, SPEC)
    pin.unlink()
    with pytest.raises(EngineError, match="lean-toolchain"):
        engine.verify("Main.lean", SOURCE, SPEC)
    assert not list(engine.root.rglob("ProverBranch*.lean"))
