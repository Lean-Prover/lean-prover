"""Lean must validate previews against the actual saved statements."""

import hashlib

import pytest

from agent import leantool, refactor
from tests.lean_project import make_project, needs_lean

EXAMPLE = """import Demo.Basic

namespace Sample
variable (n : Nat)
def double (x : Nat) := x + x
theorem twice_eq : double n = n + n := rfl
theorem swapped : n + n = double n := (twice_eq n).symm
theorem   independent (m : Nat) : m = m := by
  have local_eq : m = m := rfl
  exact local_eq
end Sample
"""


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    return make_project(tmp_path_factory.mktemp("refactors")) / "Demo"


def preview(path, text, **args):
    path.write_text(text)
    result = refactor.handle(path, args)
    assert result["base_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert result["path"] == str(path)
    assert result["written"] is False
    assert path.read_text() == text
    return result


@needs_lean
@pytest.mark.parametrize(("action", "name", "opts", "expected"), [
    ("extract", "Sample.swapped", {}, "theorem swapped"),
    ("rename", "twice_eq", {"new_name": "same"}, "(same n).symm"),
    ("exercise", "twice_eq", {}, "double n = n + n := by sorry"),
    ("factor", "independent", {"new_name": "helper"}, "have local_eq : m = m := helper m"),
    ("normalize", "independent", {}, "theorem independent"),
    ("merge", "", {"source": "import Demo.Basic\ntheorem extra : True := trivial\n"}, "theorem extra"),
    ("repair", "independent", {"proof": "exact local_eq"}, "exact local_eq"),
])
def test_real_lean(lab, action, name, opts, expected):
    source = EXAMPLE if action != "repair" else EXAMPLE.replace("exact local_eq", "exact missing_name")
    r = preview(lab / f"{action.capitalize()}.lean", source, action=action, declaration=name, **opts)
    assert "error" not in r, r
    assert expected in r["source"] and r["diff"], r
    if action == "exercise":
        assert not r["ok"] and not r["check"]["ok"]
        assert r["intentional_gaps"] == [{"name": "Sample.twice_eq", "line": 6}]
        assert {x["kind"] for x in r["check"]["findings"]} == {"gap", "unfinished"}
    else:
        assert r["ok"] and r["check"]["ok"], r["check"]["findings"]
    if action == "extract":
        assert r["included"] == ["Sample.double", "Sample.twice_eq", "Sample.swapped"]
        assert "independent" not in r["source"]
    if action == "repair":
        assert r["diagnostics"][0]["line"] == 10
        assert r["repair_declaration"] == "Sample.independent"
        assert r["source"] == EXAMPLE


@pytest.mark.parametrize(("text", "args"), [
    (EXAMPLE, {"base_sha256": "stale"}),
    ("axiom pretend : False\n", {}),
    ("example : True := trivial\n", {}),
    ("@[unknown] theorem t : True := trivial\n", {}),
    ('def msg := "theorem a : True := trivial"\n', {}),
    ("theorem t : True := trivial\n#check True\n", {}),
])
def test_rejects_unsupported_input_before_running_lean(tmp_path, text, args):
    r = preview(tmp_path / "X.lean", text, action="exercise", declaration="t", **args)
    assert not r["ok"] and r["error"] and not r["diff"] and r["source"] == text


def test_factor_explicit_binders():
    text = ("theorem t (a b : Nat) (h : a = b) : b = a := by\n"
            "  have ab : b = a := h.symm\n  exact ab\n")
    step = {"start": text.index("have"), "stop": text.index("\n  exact"),
            "goals": ["a b : Nat\nh : a = b\n⊢ b = a"]}
    out, data = refactor._factor(text, refactor._parse(text)[0], "helper", [step], "", {})
    assert out.startswith("theorem helper (a b : Nat) (h : a = b) : b = a := h.symm\n")
    assert "have ab : b = a := helper a b h" in out
    assert data["captured"] == ["a", "b", "h"]


SCOPED = """import Demo.Basic

namespace Outer
  section A
    variable {α : Type} [DecidableEq α] (x y : α)
    variable (P Q : Prop)

    /-- This docstring belongs to test. -/
    theorem test
        (h : x = y) : x = y := by
      have symmX : y = x := h.symm
      have original : x = y := by
        exact symmX.symm
      exact original

    theorem second : P → (P → Q) → Q := by
      intro hp hpq
      have hq : Q := hpq hp
      exact hq
  end A

  def inc (a : Nat) := a + 1
  theorem Other.test (a : Nat) : inc a = a + 1 := rfl
end Outer
"""


@needs_lean
def test_multiline_factor_captures_local_facts_and_preserves_docstring(lab):
    out = preview(lab / "Context.lean", SCOPED, action="factor", declaration="Outer.test:original",
                  new_name="unswap")
    assert out["ok"], out.get("error", out.get("check"))
    assert out["factor"]["captured"] == ["α", "x", "y", "symmX"]
    assert "have original : x = y := unswap α x y symmX" in out["source"]
    assert "theorem unswap" in out["source"]
    assert out["source"].index("theorem unswap") < out["source"].index("/--")


@needs_lean
def test_factor_gap_after_intros(lab):
    text = SCOPED.replace("have hq : Q := hpq hp\n      exact hq", "sorry")
    out = preview(lab / "Introduced.lean", text, action="factor", declaration="second:sorry",
                  new_name="applyImp", proof="exact hpq hp")
    assert out["ok"], out.get("error", out.get("check"))
    assert out["factor"]["captured"] == ["P", "Q", "hp", "hpq"]
    assert "exact applyImp P Q hp hpq" in out["source"]
    assert "sorry" not in out["source"]


@needs_lean
def test_select_declarations_in_nested_contexts(lab):
    out = preview(lab / "Library.lean", SCOPED, action="extract", declaration="Outer.second, Other.test")
    assert out["ok"], out.get("error", out.get("check"))
    assert out["included"] == ["Outer.second", "Outer.inc", "Outer.Other.test"]
    assert "symmX" not in out["source"] and "docstring" not in out["source"]


@needs_lean
def test_repair_reference_preserves_following_declaration(lab):
    path = lab / "Original.lean"
    broken = SCOPED.replace("exact original", "exact nonexistent")
    path.write_text(broken)
    project = leantool.open_project(path)
    setup = leantool.file_setup(project, path)
    with project.workdir() as folder:
        stub = refactor.repair_spec(project, path, setup, folder, broken, "Outer.test")
        assert "(h : x = y) : x = y := by sorry" in stub
        assert stub[stub.index("theorem second"):] == broken[broken.index("theorem second"):]
        with pytest.raises(ValueError, match="source"):
            refactor.repair_spec(project, path, setup, folder, broken + "\n", "Outer.test")
    assert path.read_text() == broken


@needs_lean
def test_repair_rejects_an_extra_declaration_inside_selected_line(lab):
    text = "import Demo.Basic\ntheorem t : True := by exact missing theorem extra : True := trivial\n"
    r = preview(lab / "Hidden.lean", text, action="repair", declaration="t", proof="trivial")
    assert not r["ok"] and "error" in r and r["source"] == text


@needs_lean
def test_rename_repeated_and_qualified_references(lab):
    text = """import Demo.Basic
namespace Local
  theorem keep : True := trivial
  theorem both : True ∧ True := ⟨keep, Local.keep⟩
end Local
"""
    r = preview(lab / "Repeated.lean", text, action="rename", declaration="Local.keep", new_name="evidence")
    assert r["ok"], r.get("error", r.get("check"))
    assert "⟨evidence, Local.evidence⟩" in r["source"]


@pytest.mark.parametrize("proof", ["trivial theorem hidden : True := trivial", "trivial\n#eval 12", "trivial /-"])
def test_disallow_extra_commands_in_repair_tactics(proof):
    with pytest.raises(ValueError, match="tactic"):
        refactor._tactic({"proof": proof})


def test_utf8_positions_with_mixed_line_endings(monkeypatch, tmp_path):
    text = "import Demo.Basic\r\n-- 𝕜\n  theorem π : True := trivial\r\n"
    data = text.replace("\r\n", "\n").encode()
    def scan(*args):
        return {"commands": [{"kind": "Lean.Parser.Command.declaration",
                              "start": data.index(b"theorem"), "stop": len(data) - 1}]}

    monkeypatch.setattr(leantool, "call", scan)
    d, = refactor._commands(None, {"options": {}}, tmp_path, text, refactor._parse(text))
    assert text[d.start:d.end] == "theorem π : True := trivial"


@needs_lean
def test_extract_preserves_selected_simp_and_removes_others(lab):
    text = """namespace Extract
@[simp] theorem plusZero (x : Nat) : x + 0 = x := rfl
@[simp] theorem unused (x : Nat) : x * 1 = x := Nat.mul_one x
theorem useIt (x : Nat) : x + 0 = x := plusZero x
end Extract
"""
    out = preview(lab / "Attributes.lean", text, action="extract", declaration="useIt")
    assert out["ok"] and out["check"]["replayed"], out.get("error", out.get("check"))
    assert out["source"].count("@[simp]") == 1 and "unused" not in out["source"]


@needs_lean
def test_factor_generalizes_local_definition(lab):
    text = """theorem twice (x : Nat) : x + 1 = x + 1 := by
  let n := x + 1
  have stable : n = n := rfl
  exact stable
"""
    out = preview(lab / "Locals.lean", text, action="factor", declaration="twice:stable", new_name="stableHelper")
    assert out["ok"] and out["check"]["replayed"], out.get("error", out.get("check"))
    assert out["factor"]["captured"] == ["n"]


def test_merge_preserves_comments_and_destination_line_endings():
    base = "import Demo.Basic\r\ntheorem a : True := trivial  \r\n"
    extra = ("import Demo.Basic -- module note\n"
             "/- import Fake\n   not a command -/\n"
             "theorem b : True := trivial\n")
    merged = refactor._merge_sources(base, extra)
    assert merged == (base + "\r\n-- module note\r\n/- import Fake\r\n   not a command -/\r\n"
                      "theorem b : True := trivial\r\n")
    with pytest.raises(ValueError, match="imported by the destination"):
        refactor._merge_sources(base, "import Other.Basic\ntheorem b : True := trivial")
    with pytest.raises(ValueError, match="one simple import"):
        refactor._merge_sources(base, "import Demo.Basic Other.Basic\ntheorem b : True := trivial")


@needs_lean
def test_merge_import_subset_and_conflict(lab):
    path = lab / "Combine.lean"
    out = preview(path, EXAMPLE, action="merge", source="theorem extra : True := trivial\n")
    assert out["ok"] and out["check"]["replayed"], out
    assert out["source"].startswith(EXAMPLE) and out["source"].count("import Demo.Basic") == 1
    rejected = preview(path, EXAMPLE, action="merge", source="theorem Sample.swapped : True := trivial\n")
    assert not rejected["ok"] and "conflicting declaration" in rejected["error"]
    assert not rejected["diff"] and rejected["source"] == EXAMPLE


@pytest.mark.parametrize("kind", ["lemma", "Batteries.Tactic.Lemma.lemmaCmd"])
def test_resolve_lemma_command_kind(monkeypatch, kind):
    text = "lemma saved : True := trivial"
    command = {"kind": kind, "start": 0, "stop": len(text)}
    monkeypatch.setattr(refactor, "_ranges", lambda *_: [command])
    decl, = refactor._commands(None, None, None, text, refactor._parse(text))
    assert decl.kind == "lemma" and decl.name == "saved"
    unexpected = text.replace("lemma", "theorem")
    command["stop"] = len(unexpected)
    with pytest.raises(ValueError, match="unexpected declaration boundary"):
        refactor._commands(None, None, None, unexpected, refactor._parse(unexpected))


def test_merge_multiple_imports_and_interleaved_block_comments():
    base = "import Demo.Basic\nimport Demo.Second\ntheorem base : True := trivial\n"
    extra = ("import  /- basic -/ Demo.Basic -- source\n"
             "import Demo.Second /- shared\n   header -/\ntheorem nextOne : True := trivial\n")
    merged = refactor._merge_sources(base, extra)
    assert merged.startswith(base)
    assert merged.count("import ") == 2
    assert all(merged.count(note) == 1 for note in ["/- basic -/", "-- source", "/- shared\n   header -/"])
