"""Contract tests with synthetic inspection data. No Lean process runs here."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest

from agent import check, leantool


def declaration(name="t", **values):
    return {"name": name, "kind": "theorem", "line": 2, "levels": 0, "shape": "", "parts": [],
            "type": {"text": "True", "used": []}, "value": None, "private": False, "hole": False,
            "axioms": [], **values}


@pytest.fixture
def audit(tmp_path, monkeypatch):
    """The actual Python decision, with only the Lean process calls scripted."""
    source = tmp_path / "Main.lean"
    source.write_text("theorem t : True := by trivial")
    folder = tmp_path / "scratch"
    folder.mkdir()
    artifact = folder / "ProverTarget.olean"
    checker = tmp_path / "leanchecker"
    (tmp_path / "lean-toolchain").write_text(check.PIN)
    (tmp_path / "lean").write_text("scripted Lean")
    checker.write_text("scripted checker")
    checker.chmod(0o700)
    project = leantool.Project(tmp_path, {}, str(tmp_path / "lean"))
    monkeypatch.delenv("PROVER_COMPARATOR", raising=False)
    calls = []

    def compile_file(*args):
        assert not artifact.exists()
        artifact.write_text("synthetic module")
        return leantool.Compiled(True, [])

    def run(_project, args, timeout, extra_path=None):
        if args == ["--version"]:
            return 0, "Lean (version 4.33.0, scripted)", ""
        assert args == ["--verbose", check.MODULE] and extra_path == folder
        calls.append(args)
        return 0, "replaying ProverTarget\n", ""

    def verify(candidate=None, *, reference=True, extra=(), **options):
        candidate = candidate or declaration()
        constants = [candidate, *extra]
        axioms = sorted({ax for c in constants for ax in c["axioms"]})
        answer = {"constants": constants, "axioms": axioms}
        monkeypatch.setattr(leantool, "call", lambda *a, **k: answer)
        if reference is True:
            reference = declaration(hole=True, axioms=["sorryAx"])
        spec = reference
        if isinstance(reference, dict):
            spec = check.Module({reference["name"]: reference}, reference["axioms"], "a" * 64)
        elif not reference:
            spec = None
        return check.verify(project, source, {}, folder, spec=spec, **options)

    monkeypatch.setattr(leantool, "compile_file", compile_file)
    monkeypatch.setattr(leantool.Project, "run", run)
    return verify, checker, artifact, calls


def test_scope_and_replay(audit):
    verify, checker, _, calls = audit
    report = verify()
    assert report.verified and report.ok and report.verdict == "verified"
    assert report.as_dict()["scope"] == "theorem" and len(calls) == 1
    assert "target module replayed against trusted imports" in check.render(report)
    for replay in (True, False):
        bare = verify(reference=None, replay=replay)
        assert bare.ok and not bare.verified and bare.scope == "file"
        assert "verified" not in check.render(bare) + check.render_github(bare)
    disabled = verify(replay=False)
    assert not disabled.ok and not disabled.verified and disabled.findings[0].kind == "disabled"
    checker.unlink()
    unavailable = verify()
    assert not unavailable.ok and unavailable.audit_ok and unavailable.target_matched
    assert unavailable.replayed is None and unavailable.findings[0].kind == "unavailable"
    assert len(calls) == 2


def test_only_the_original_target_counts_as_verified(audit):
    verify, *_ = audit
    report = verify(extra=[declaration("incidental")])
    assert report.verified and report.targets == ["t"]
    assert report.as_dict()["theorem_targets"] == ["t"]
    assert [row["name"] for row in report.theorems] == ["t", "incidental"]
    assert "(1 theorem)" in check.render(report) and "incidental" not in check.render(report)
    assert "1 theorem" in check.render_github(report)
    definition = declaration("reviewed_count", kind="def", value={"text": "2", "used": []})
    result = verify(definition, reference=definition, extra=[declaration("incidental")])
    assert result.ok and not result.verified and result.scope == "declarations"
    assert result.as_dict()["theorem_targets"] == []
    assert "0 theorems" in check.render_github(result) and "incidental" not in check.render(result)


@pytest.mark.parametrize("status,out,detail,kind", [
    (0, "", "", "unavailable"),
    (0, "replaying Other", "", "unavailable"),
    (0, "replaying ProverTarget.More", "", "unavailable"),
    (0, "replaying ProverTarget\nreplaying Other", "", "unavailable"),
    (0, "replaying ProverTarget", "leanchecker found a problem in ProverTarget", "unavailable"),
    (0, "", "replaying ProverTarget", "unavailable"),
    (1, "", "Could not find any oleans for: ProverTarget", "unavailable"),
    (1, "replaying ProverTarget", "leanchecker found a problem in Other", "unavailable"),
    (1, "replaying ProverTarget", "leanchecker found a problem in ProverTarget\ninvalid proof", "kernel"),
    (-1, "", "timeout after 1s", "timed_out"),
    (-9, "", "", "unavailable"), (2, "", "tool unavailable", "unavailable"),
])
def test_kernel_failure_is_not_always_rejection(audit, monkeypatch, status, out, detail, kind):
    verify, *_ = audit
    def run(_project, args, *a, **k):
        return (0, "Lean (version 4.33.0, scripted)", "") if args == ["--version"] else (status, out, detail)

    monkeypatch.setattr(leantool.Project, "run", run)
    report = verify()
    assert report.findings[0].kind == kind
    assert report.replayed is (False if kind == "kernel" else None)
    assert not report.verified and not report.ok


def test_retained_holes_are_previews_only(audit):
    verify, _, _, calls = audit
    hole = declaration(hole=True, axioms=["sorryAx"])
    report = verify(hole, retain_gaps=frozenset({"t"}))
    assert report.ok and report.partial and report.replayed and not report.verified
    assert report.scope == "partial" and len(calls) == 1
    assert not verify(hole, allowed=["sorryAx"]).ok
    assert not verify(declaration(hole=True)).ok
    assert not verify(hole, reference=declaration(), retain_gaps=frozenset({"t"})).ok
    assert not verify(declaration(hole=True, axioms=["sorryAx", "Extra"]),
                      retain_gaps=frozenset({"t"})).ok
    assert len(calls) == 1


def test_only_written_spec_assumptions_enter_the_local_policy(audit):
    verify, *_ = audit
    ax = declaration("A", kind="axiom", axioms=["A"])
    assert not verify(declaration(axioms=["A"]), extra=[ax]).ok
    assert not verify(ax, reference=dict(ax, line=None)).ok
    report = verify(ax, reference=ax, extra=[declaration("unrelated")])
    assert "A" in report.allowed_axioms
    assert report.ok and not report.verified and report.scope == "declarations"


def test_unsafe_definition_is_rejected_even_beside_a_good_proof(audit):
    verify, *_ = audit
    report = verify(extra=[declaration("hidden", kind="def", shape="unsafe or partial")])
    assert not report.ok and report.findings[0].kind == "unsafe"


@pytest.mark.parametrize("change", [{"line": None}, {"private": True}, {"name": "elsewhere"},
                                    {"type": {"text": "Other", "used": []}}])
def test_rejects_moved_or_substituted_statement(audit, change):
    verify, _, _, calls = audit
    report = verify(declaration(**change))
    assert not report.ok and not report.target_matched and not calls


@pytest.mark.parametrize("kind", ["def", "opaque"])
@pytest.mark.parametrize("metadata", [{}, {"open_value": False}, {"open_value": 1}, {"open_value": "true"}])
def test_nested_definition_gap_cannot_authorize_replacing_the_whole_value(audit, kind, metadata):
    verify, _, _, calls = audit
    fixed = declaration("x", kind=kind, type={"text": "Nat", "used": []},
                        value={"text": "Nat.succ <gap>", "used": []}, hole=True, axioms=["sorryAx"], **metadata)
    target = declaration(type={"text": "x = 0", "used": ["x"]})
    spec = check.Module({"t": dict(target, hole=True, axioms=["sorryAx"]), "x": fixed}, ["sorryAx"], "a" * 64)
    other = dict(fixed, value={"text": "0", "used": []}, hole=False, axioms=[])
    report = verify(target, reference=spec, extra=[other])
    assert not report.verified and not report.target_matched and not calls
    assert [(f.kind, f.name) for f in report.findings] == [("statement", "x")]


def test_only_a_written_whole_value_placeholder_can_be_filled():
    target = declaration(type={"text": "x = 0", "used": ["x"]})
    answer = declaration("x", kind="def", type={"text": "Nat", "used": []}, value={"text": "0", "used": []})
    open_answer = dict(answer, value={"text": "<gap>", "used": []}, hole=True, open_value=True, axioms=["sorryAx"])
    candidate = check.Module({"t": target, "x": answer}, [])

    def differences(**changes):
        spec = check.Module({"t": target, "x": {**open_answer, **changes}}, ["sorryAx"])
        return [(f.kind, f.name) for f in check.compare(spec, candidate)]

    assert differences() == []
    for changes in ({"line": None}, {"hole": False}, {"value": None}, {"open_value": False},
                    {"type": {"text": "Int", "used": []}}):
        assert differences(**changes) == [("statement", "x")]


def test_opaque_definition_and_ambiguous_names(audit):
    verify, *_ = audit
    spec = declaration("n", kind="opaque", value={"text": "1", "used": []})
    other = copy.deepcopy(spec)
    other["value"]["text"] = "2"
    assert not verify(other, reference=spec).ok
    with pytest.raises(leantool.LeanToolError, match="ambiguous"):
        verify(extra=[declaration()])


def test_previous_artifact_and_inconsistent_compiler_status_are_never_reused(audit, monkeypatch):
    verify, _, artifact, calls = audit
    artifact.write_text("previous attempt")
    monkeypatch.setattr(leantool, "compile_file", lambda *a: leantool.Compiled(True, []))
    with pytest.raises(leantool.LeanToolError, match="no compiled module"):
        verify()
    monkeypatch.setattr(leantool, "compile_file", lambda *a: leantool.Compiled(
        True, [{"severity": "error", "text": "broken", "line": 1}]))
    assert verify().findings[0].kind == "error"
    assert not calls


@pytest.mark.parametrize("changed", ["checker", "compiled", "sidecar", "dependency"])
def test_changes_during_replay_invalidate_the_result(audit, monkeypatch, changed):
    verify, checker, artifact, _ = audit

    def run(_project, args, *rest, **kwargs):
        if args == ["--version"]:
            return 0, "Lean (version 4.33.0, scripted)", ""
        path = {"checker": checker, "compiled": artifact,
                "sidecar": artifact.with_suffix(".olean.private"),
                "dependency": checker.parent / ".lake/build/lib/lean/Basic.olean.server"}[changed]
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("changed")
        return 0, "replaying ProverTarget\n", ""

    monkeypatch.setattr(leantool.Project, "run", run)
    if changed == "checker":
        assert verify().findings[0].kind == "unavailable"
    else:
        with pytest.raises(leantool.LeanToolError, match="changed"):
            verify()


@pytest.mark.parametrize("target", ["main", "module", "compiled", "checker"])
def test_replacement_with_identical_content_invalidates_replay(audit, monkeypatch, target):
    verify, checker, artifact, _ = audit
    source = checker.parent / "Main.lean"
    source.write_text("import /- resolved -/ Shared\n" + source.read_text())
    (checker.parent / "Shared.lean").write_text("import More\n")
    module = checker.parent / "More.lean"
    module.write_text("def num := 2\n")
    path = {"main": source, "module": module, "compiled": artifact, "checker": checker}[target]

    def run(_project, args, *rest, **kwargs):
        if args == ["--version"]:
            return 0, "Lean (version 4.33.0, scripted)", ""
        replacement = checker.parent / "replacement"
        replacement.write_bytes(path.read_bytes())
        replacement.chmod(path.stat().st_mode)
        replacement.replace(path)
        return 0, "replaying ProverTarget\n", ""

    monkeypatch.setattr(leantool.Project, "run", run)
    if target == "checker":
        report = verify()
        assert not report.verified and report.findings[0].kind == "unavailable"
    else:
        with pytest.raises(leantool.LeanToolError, match="changed"):
            verify()


def test_rejects_same_file_and_pin_before_lake(tmp_path: Path, monkeypatch):
    source, spec = tmp_path / "Main.lean", tmp_path / "Spec.lean"
    source.write_text("theorem t : True := trivial")
    spec.hardlink_to(source)
    monkeypatch.setattr(leantool, "open_project", lambda _: pytest.fail("unexpected Lake invocation"))
    with pytest.raises(leantool.LeanToolError, match="separate"):
        check.check_path(source, spec)
    spec.unlink()
    spec.write_text("theorem t : True := by sorry")
    monkeypatch.setenv("PROVER_SPEC_SHA256", "0" * 64)
    with pytest.raises(leantool.LeanToolError, match="digest"):
        check.check_path(source, spec)


@pytest.mark.parametrize("deferred", [False, True])
def test_compilation_error_keeps_both_input_identities(audit, monkeypatch, tmp_path, deferred):
    _, _, _, calls = audit
    monkeypatch.setattr(leantool, "compile_file", lambda *a: leantool.Compiled(
        False, [{"severity": "error", "text": "bad tactic", "line": 7}]))
    reference = check.Module({"t": declaration()}, [], "1" * 64)
    project = leantool.Project(tmp_path, {}, str(tmp_path / "lean"))
    spec = (lambda: reference) if deferred else reference
    report = check.verify(project, tmp_path / "Main.lean", {}, tmp_path / "scratch", spec=spec)
    assert not report.verified and report.findings[0].line == 7 and not calls
    assert report.source_sha256 == check._hash(tmp_path / "Main.lean")
    assert report.spec_sha256 == "1" * 64 and report.scope == "theorem"


def test_candidate_failure_does_not_hide_a_failed_reference(audit, monkeypatch, tmp_path):
    _, _, _, calls = audit
    monkeypatch.setattr(leantool, "compile_file", lambda *a: leantool.Compiled(
        False, [{"severity": "error", "text": "bad tactic", "line": 3}]))

    def invalid_reference():
        raise leantool.LeanToolError("the spec does not compile")

    project = leantool.Project(tmp_path, {}, str(tmp_path / "lean"))
    with pytest.raises(leantool.LeanToolError, match="spec does not compile"):
        check.verify(project, tmp_path / "Main.lean", {}, tmp_path / "scratch", spec=invalid_reference)
    assert not calls


@pytest.mark.parametrize("version", ["4.32.0", "4.33.01", "4.33.0-rc1", "4.33.0"])
def test_pinned_project_checks_the_compiler_that_lake_selected(audit, monkeypatch, tmp_path, version):
    verify, checker, _, _ = audit
    (tmp_path / "lean-toolchain").write_text(check.PIN)
    lean = tmp_path / "lean"
    lean.write_text("scripted lean")

    def run(_project, args, timeout, extra_path=None):
        if args == ["--version"]:
            return 0, f"Lean (version {version}, synthetic)", ""
        return 0, "replaying ProverTarget\n", ""

    monkeypatch.setattr(leantool.Project, "run", run)
    if version == "4.33.0":
        report = verify()
        assert report.verified
        assert report.toolchain["lean_sha256"] == check._hash(lean)
        assert report.toolchain["leanchecker_sha256"] == check._hash(checker)
    else:
        with pytest.raises(leantool.LeanToolError, match="does not match"):
            verify()


@pytest.mark.parametrize("pin", ["", "leanprover/lean4:v4.32.0"])
def test_wrong_or_absent_pin_cannot_yield_a_theorem(audit, pin):
    verify, checker, _, calls = audit
    (checker.parent / "lean-toolchain").write_text(pin)
    report = verify()
    assert report.findings[0].kind == "unavailable"
    assert not report.verified and not calls


@pytest.mark.parametrize("field,value", [
    ("theorem_targets", ["wrong"]), ("theorem_targets", []),
    ("targets", ["wrong"]), ("targets", ["t", "t"]), ("theorems", [None]),
    ("theorems", [{"name": "t", "line": 1, "axioms": ["Extra"]}]),
    ("allowed_axioms", ["sorryAx"]), ("toolchain", {}), ("olean_sha256", ""),
    ("state", "stale"), ("outcome", "cancelled"), ("allowed_axioms", ["unreviewed"]),
    ("certificate", None),
    ("scope", "file"), ("partial", True), ("replayed", 1), ("axioms", ["Extra"]),
])
def test_python_reply_needs_pinned_target_and_replay(scripted_report, field, value):
    source, spec = "a" * 64, "b" * 64
    passed = scripted_report(source, spec).as_dict()
    assert check.verified_reply(passed, source, spec)
    assert not check.verified_reply({**passed, field: value}, source, spec)


@pytest.mark.parametrize("item", ("Shared.lean", "lean-toolchain", "lakefile.toml"))
def test_check_path_disallows_replacement_while_resolving_lake(tmp_path, monkeypatch, item):
    path = tmp_path / "Main.lean"
    path.write_text("import Shared\ntheorem t : True := by trivial\n")
    (tmp_path / "Shared.lean").write_text("def shared := 1\n")
    (tmp_path / "lean-toolchain").write_text(check.PIN)
    (tmp_path / "lakefile.toml").write_text('name = "Demo"\n')
    project = leantool.Project(tmp_path, {}, str(tmp_path / "lean"))
    monkeypatch.setattr(leantool, "open_project", lambda _path: project)

    def resolve(*_):
        selected = tmp_path / item
        other = tmp_path / "replacement"
        other.write_bytes(selected.read_bytes())
        other.replace(selected)
        return {}

    monkeypatch.setattr(leantool, "file_setup", resolve)
    monkeypatch.setattr(check, "verify", lambda *_a, **_kw: pytest.fail("changed setup reached the checker"))
    with pytest.raises(leantool.LeanToolError, match="changed during setup"):
        check.check_path(path)
