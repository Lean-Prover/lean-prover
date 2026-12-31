"""The trusted target is selected before Lean compares the elaborated declarations."""

import pytest

from agent import disprove, lean, prover_loop, validate


@pytest.mark.parametrize("given, expected", [
    ("def k := by exact 2\ntheorem t (a : Nat := k) : a = a /- := by -/ := by rfl",
     "def k := by exact 2\ntheorem t (a : Nat := k) : a = a"),
    ("theorem t : True := by\n  have h : True := by trivial\n  exact h", "theorem t : True"),
    ("theorem t : True := True.intro", "theorem t : True"),
    ("theorem t : True := sorry", "theorem t : True"),
    ("example : True -- := by", "example : True"),
    ("lemma a : True := by trivial\nlemma b : True", "lemma a : True := by trivial\nlemma b : True"),
    ("theorem t : True /- outer /- := by -/ end -/", "theorem t : True"),
    ('theorem t : ":= by" = ":= by" := by rfl', 'theorem t : ":= by" = ":= by"'),
    ('theorem t : "theorem n : True" = "theorem n : True" := by rfl',
     'theorem t : "theorem n : True" = "theorem n : True"'),
    ('theorem «quoted := by» : True := by trivial', 'theorem «quoted := by» : True'),
    ("theorem t : (let n : Nat := by exact 1; n = 1) := by rfl",
     "theorem t : (let n : Nat := by exact 1; n = 1)"),
    ("theorem t : letI : Fact True := by constructor; trivial\n  let n := 1; n = 1 := rfl",
     "theorem t : letI : Fact True := by constructor; trivial\n  let n := 1; n = 1"),
    ("theorem t : let n : Nat := by exact 2; n = 1", "theorem t : let n : Nat := by exact 2; n = 1"),
])
def test_signature_keeps_the_target_type(given, expected):
    assert lean.split_signature(given) == expected + " := by"
    assert lean.split_signature(lean.split_signature(given)) == expected + " := by"
    assert disprove.as_theorem(given) == expected + " := by sorry\n"


def test_literal_text_is_not_a_declaration_or_a_gap():
    text = 'theorem t : "sorry" = "sorry" := by\n  let msg := "\ntheorem pretend : False := by"\n  rfl'
    assert lean.split_signature(text) == 'theorem t : "sorry" = "sorry" := by'
    assert not lean.has_gap(text)
    assert validate._last_declaration(text).start() == 0
    assert len(lean.mask_comments(text, literals=True)) == len(text)


def test_theorem_local_bindings_are_not_part_of_the_model_tactic():
    selected = "theorem t : let x := 2; x = 2 := by"
    reply = "theorem t : let x : Nat := by exact 1; x = 1 := by\n  rfl"
    assert prover_loop._tactic_block(reply) == "  rfl"
    assert prover_loop._extract_full_file(reply, selected) == selected + "\n  rfl"


@pytest.mark.parametrize("change", ["replace", "lost", "cancel"])
def test_late_change_cannot_escape_via_result_or_corpus(tmp_path, monkeypatch, scripted_audit, change):
    monkeypatch.setenv("PROVER_LEAN_DIR", str(tmp_path))
    monkeypatch.setenv("PROVER_AUTOMATION", "0")
    monkeypatch.setenv("PROVER_CORPUS_GROW", "1")
    monkeypatch.setattr(lean, "check_file", lambda *_: (True, ""))
    from agent.ports import DefaultRetriever

    appended = []
    monkeypatch.setattr(DefaultRetriever, "corpus_append", lambda *args: appended.append(args))
    original = validate.audit_file
    stopped = False

    def alter(path, *args, **kwargs):
        nonlocal stopped
        response = original(path, *args, **kwargs)
        assert response.ok
        if change == "replace":
            path.write_text("theorem different : True := by trivial\n")
        elif change == "lost":
            path.unlink()
        else:
            stopped = True
        return response

    monkeypatch.setattr(validate, "audit_file", alter)
    result = prover_loop.prove("theorem t : True", max_steps=0, record_session=False, verbose=False,
                               goal_feedback=False, should_stop=lambda: stopped)
    assert not result.proved and not result.proof and result.check is None
    assert result.stopped if stopped else "proof changed" in result.error
    assert not result.trace[-1]["proved"] and "proof" not in result.trace[-1]
    assert not appended


@pytest.mark.parametrize("drift", ["missing", "different", "stale", "replay", "scope", "cancelled"])
def test_public_adapters_withhold_a_flag_without_matching_evidence(scripted_audit, drift):
    from agent import mcp

    statement = "theorem t : True"
    proof = statement + " := by trivial"
    receipt = scripted_audit(statement, proof)
    result = prover_loop.Result(statement, True, 1, 0.1, proof, check=receipt)
    if drift == "missing":
        result.check = None
    elif drift == "different":
        result.statement += " "
    elif drift == "stale":
        result.proof += " "
    elif drift == "replay":
        receipt["replayed"] = False
    elif drift == "scope":
        receipt["scope"] = "goal"
    else:
        result.stopped = True
    data = mcp._result_json(result, statement)
    assert data["outcome"] == ("cancelled" if result.stopped else "unresolved")
    assert not data["proved"] and not data["verified"]
    assert not data["proof"] and "check" not in data


@pytest.mark.parametrize("name", ["lakefile.toml", ".lake/build/lib/lean/A.olean", ".lake/build/lib/lean/A.ir"])
def test_project_change_with_restored_mtime_invalidates_workers(tmp_path, name):
    import os
    import time

    from agent import leantool

    file = tmp_path / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"before")
    before = leantool.build_state(tmp_path)
    stamp = file.stat()
    time.sleep(0.01)
    file.write_bytes(b"after!")
    os.utime(file, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    if file.stat().st_ctime_ns == stamp.st_ctime_ns:
        pytest.skip("This filesystem does not expose a distinct change time")
    assert leantool.build_state(tmp_path) != before
