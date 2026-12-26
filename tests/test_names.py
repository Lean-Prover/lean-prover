"""Finding lemma names that exist: `agent/names.py`."""

from __future__ import annotations

import json
import os
import threading

import pytest

from agent import leantool, names
from agent.names import Names, goal_words, unknown_names, words

# A name, then what a theorem says and what it assumes.
LISTING = """Nat.succ_le_of_lt
Nat.succ_le_iff
Nat.lt_succ_of_le
Nat.add_comm
Nat.add_right_cancel
Nat.Prime.dvd_mul
Nat.gcd_mul_lcm
Int.gcd_mul_lcm
Finset.sum_range_succ
Finset.sum_range_id
Finset.prod_range_succ
Real.sqrt_eq_iff
abs_add_le
instDecidableEqNat
Nat.casesOn
Nat.rec.eq_1
Lean.Elab.Term.elabTerm
Mathlib.Tactic.Ring.add_comm
two_add_two_eq_four""".splitlines()


@pytest.fixture
def known(tmp_path) -> Names:
    return Names.build(LISTING, tmp_path / "names.db")


@pytest.mark.parametrize("name, expected", [
    ("Nat.succ_le_iff", ["nat", "succ", "le", "iff"]), ("Nat.succLeIff", ["nat", "succ", "le", "iff"]),
    ("add_comm'", ["add", "comm"]), ("Finset.sum_range_succ", ["finset", "sum", "range", "succ"]), ("", []),
])
def test_words(name, expected) -> None:
    assert words(name) == expected


@pytest.mark.parametrize("errors, expected", [
    ("Unknown constant `Nat.foo_bar`", ["Nat.foo_bar"]),
    ("Unknown identifier `foo'`\nUnknown identifier `foo'`", ["foo'"]),
    ("Invalid field `gone`: The environment does not contain `Nat.gone`, so it is not possible", ["Nat.gone"]),
    ("unknown identifier 'old_style'", ["old_style"]),
    ("unsolved goals\n⊢ a = b", []),
])
def test_unknown_names(errors, expected) -> None:
    assert unknown_names(errors) == expected


def test_what_lean_adds_by_itself_is_no_lemma(known) -> None:
    assert "Nat.add_comm" in known and "Nat.gcd_mul_lcm" in known
    for hidden in ("instDecidableEqNat", "Nat.casesOn", "Nat.rec.eq_1", "Lean.Elab.Term.elabTerm", "Mathlib.Tactic.Ring.add_comm"):
        assert hidden not in known
    assert "Nat.add_com" not in known and "" not in known


@pytest.mark.parametrize("wrong, right", [
    ("Nat.succ_le_of_lt'", "Nat.succ_le_of_lt"), ("Finset.sum_range_succ_eq", "Finset.sum_range_succ"),
    ("Nat.add_right_cancell", "Nat.add_right_cancel"), ("Nat.primeDvdMul", "Nat.Prime.dvd_mul"),
])
def test_the_closest_name_comes_first(known, wrong, right) -> None:
    assert known.search(words(wrong))[0] == right


def test_goal_words_come_from_symbols_and_names() -> None:
    said, given = goal_words("p a : ℕ\nhp : Nat.Prime p\nh : p ∣ a ^ 2\n⊢ p ∣ a")
    assert "dvd" in said and given == ["prime"]
    assert "abs" in goal_words("⊢ |x| ≤ 3")[0]
    assert "abs" not in goal_words("⊢ IsLeast {a | 0 < a} 1")[0]


def test_lemmas_about_a_goal(known) -> None:
    assert known.about("a b : ℕ\n⊢ a.gcd b * a.lcm b = a * b")[:2] in (
        ["Nat.gcd_mul_lcm", "Int.gcd_mul_lcm"], ["Int.gcd_mul_lcm", "Nat.gcd_mul_lcm"])
    assert "Finset.sum_range_id" in known.about("n : ℕ\n⊢ ∑ i ∈ Finset.range n, i = n * (n - 1) / 2")
    # Nothing in this goal says which lemma could help.
    assert known.about("b : ℕ\n⊢ b = 9") == []


SQRT = """Nat.sqrt_le_sqrt\tLE.le Nat.sqrt Nat.sqrt\tNat Nat LE.le
Nat.le_sqrt\tIff LE.le Nat.sqrt LE.le HMul.hMul\tNat Nat
Nat.sqrt_eq\tEq Nat.sqrt HMul.hMul\tNat
Nat.le_trans\tLE.le\tNat Nat Nat LE.le LE.le
sq_add_sq\tEq HAdd.hAdd HPow.hPow HPow.hPow 2 2\t
sum_four\tEq HAdd.hAdd HAdd.hAdd HAdd.hAdd HPow.hPow HPow.hPow HPow.hPow HPow.hPow 2 2 2 2\t
Nat.sqrt""".splitlines()


def test_lemmas_that_are_built_from_the_same_constants(tmp_path) -> None:
    known = Names.build(SQRT, tmp_path / "names.db")
    # n * n ≤ m → n ≤ m.sqrt: said and assumed are told apart.
    assert known.likely([["LE.le", "Nat.sqrt"], ["Nat", "Nat", "LE.le", "HMul.hMul"]])[0] == "Nat.sqrt_le_sqrt"
    assert known.likely([["LE.le"], ["LE.le", "LE.le", "Nat", "Nat", "Nat"]])[0] == "Nat.le_trans"
    # How often something occurs counts: four squares are not two.
    squares = ["Eq", *["HAdd.hAdd"] * 3, *["HPow.hPow"] * 4, *["2"] * 4]
    assert known.likely([squares, []])[0] == "sum_four"
    assert known.likely([["Eq", "HAdd.hAdd", "HPow.hPow", "HPow.hPow", "2", "2"], []])[0] == "sq_add_sq"
    # A definition has a name but says nothing.
    assert "Nat.sqrt" in known and "Nat.sqrt" not in known.likely([["Nat.sqrt"], ["Nat"]], 20)
    assert known.likely([["Unheard.of"], []]) == [] and known.likely([[], []]) == []
    # Names still count when the parts are known, after what the lemmas say.
    both = known.about("n m : ℕ\n⊢ n ≤ m.sqrt", 4, [["LE.le", "Nat.sqrt"], ["Nat", "Nat"]])
    assert both[0] in ("Nat.sqrt_le_sqrt", "Nat.le_sqrt") and len(both) == len(set(both)) <= 4


def test_similar_theorems_and_where_they_stand(tmp_path) -> None:
    places = [f"{line}\t\t{10 * i} {10 * i + 2}" if "\t" in line else line for i, line in enumerate(SQRT)]
    known = Names.build(["> Mathlib.Sqrt", *places], tmp_path / "names.db")
    same = [["LE.le", "Nat.sqrt", "Nat.sqrt"], ["Nat", "Nat", "LE.le"]]
    assert known.related(same, 1) == [("Nat.sqrt_le_sqrt", "Mathlib.Sqrt", 0, 2)]
    # What a theorem is called counts as well.
    assert known.related([["Eq"], ["Nat"]], 1, "sum_four_squares")[0][0] == "sum_four"
    assert known.related([["Unheard.of"], []], 3) == []


def test_strange_constants_do_not_break_the_search(tmp_path) -> None:
    known = Names.build(['weird\tList.«term_"x"» a\'b (Foo) ∑\t*'], tmp_path / "names.db")
    for part in ('List.«term_"x"»', "a'b", "(Foo)", "∑", "*", '"', "NEAR", "OR"):
        known.likely([[part], []])            # no error
    assert known.likely([["a'b"], []]) == ["weird"]


def test_a_search_survives_a_file_that_is_gone(tmp_path) -> None:
    gone = Names(tmp_path / "gone.db")
    assert gone.search(["nat"]) == [] and "Nat.add_comm" not in gone and gone.likely([["Nat"], []]) == []


def test_one_index_grows_with_the_modules_that_files_import(tmp_path, monkeypatch) -> None:
    library = {"Mathlib.Nat": LISTING, "Mathlib.Sqrt": SQRT, "Demo.Basic": ["Demo.twice_pos\tLT.lt Demo.twice\tNat"], "Demo.Main": ["Demo.main"]}
    asked: list[list[str]] = []

    def call(project, request, workdir, timeout):
        text = (workdir / "Names.lean").read_text(encoding="utf-8")
        wanted = request.get("modules")
        if wanted is None:
            return {"modules": [m for m in library if m in text]}
        asked.append(wanted)
        (workdir / "names.txt").write_text("\n".join(line for m in wanted for line in (f"> {m}", *library[m])), encoding="utf-8")
        return {}

    monkeypatch.setattr(leantool, "call", call)
    project = leantool.Project(tmp_path, {}, "lean")
    built = tmp_path / ".lake/build/lib/lean/Demo"
    built.mkdir(parents=True)
    for name in ("Basic", "Main"):
        (built / f"{name}.olean").write_text("")

    def load(*modules: str) -> Names:
        with project.workdir() as workdir:
            return names.load(project, {"options": {}}, workdir, "\n".join(f"import {m}" for m in modules), 10)

    threads = [threading.Thread(target=load, args=("Mathlib.Nat",)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert asked == [["Mathlib.Nat"]]
    # The next file adds only what is new, and sees only what it imports.
    known = load("Mathlib.Sqrt", "Demo.Basic")
    assert asked[1:] == [["Mathlib.Sqrt", "Demo.Basic"]]
    assert "Nat.le_sqrt" in known and "Nat.add_comm" not in known and known.search(["add", "comm"]) == ["sq_add_sq"]
    assert known.likely([["LT.lt", "Demo.twice"], ["Nat"]])[0] == "Demo.twice_pos"
    both = load("Mathlib.Nat", "Mathlib.Sqrt")
    assert "Nat.le_sqrt" in both and "Nat.add_comm" in both and "Demo.twice_pos" not in both and len(asked) == 2

    # A module of the project that was compiled again is listed again, and nothing old is left.
    library["Demo.Basic"] = ["Demo.twice_even\tEven Demo.twice\tNat"]
    os.utime(built / "Basic.olean", ns=(1, 1))
    known = load("Mathlib.Nat", "Demo.Basic", "Demo.Main")
    assert asked[2:] == [["Demo.Basic", "Demo.Main"]]
    assert "Demo.twice_even" in known and "Demo.twice_pos" not in known and "Demo.main" in known
    similar = known.likely([["LT.lt", "Demo.twice"], ["Nat"]])
    assert similar[0] == "Demo.twice_even" and "Demo.twice_pos" not in similar and known.search(["twice", "pos"]) == ["Demo.twice_even"]
    assert len(list((tmp_path / ".lake/prover").glob("lemmas-*.db"))) == 1

    # Other revisions of the packages have an index of their own; old ones go.
    for revision in "abc":
        (tmp_path / "lake-manifest.json").write_text(json.dumps({"packages": [{"type": "git", "rev": revision}]}))
        load("Mathlib.Nat")
    assert len(asked) == 6 and len(list((tmp_path / ".lake/prover").glob("lemmas-*.db"))) == names.KEEP


def test_modules_that_can_change(tmp_path) -> None:
    for path in ("app/.lake/build/lib/lean/App/Basic.olean", "near/.lake/build/lib/lean/Near.olean", "app/.lake/packages/far/.lake/build/lib/lean/Far.olean"):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_text("")
    project = leantool.Project(tmp_path / "app", {}, "lean")
    modules = ["Init", "App.Basic", "App.Missing", "Near", "Far"]
    assert set(project.states(modules)) == {"App.Basic"}
    (tmp_path / "app/lake-manifest.json").write_text(json.dumps({"packages": [{"type": "path", "dir": "../near"}, {"type": "git", "name": "far"}]}))
    assert set(project.states(modules)) == {"App.Basic", "Near"}


def test_import_visibility_and_origin_hints(tmp_path):
    path = tmp_path / "origins.db"
    Names.build(["> Demo.A", "Demo.add\tNat\tNat\t\t5 8", "> Mathlib.A", "Real.fact",
                 "> Private", "Private.fact"], path)
    known = Names(path, ["Demo.A"])
    assert known.origins(["Demo.add", "Real.fact"]) == {
        "Demo.add": {"module": "Demo.A", "first_line": 5, "last_line": 8}}
    assert known.missing_imports("Real.fact") == ["Mathlib.A"]
    assert not known.missing_imports("Private.fact")
    assert not known.missing_imports("Demo.add")
    assert not known.missing_imports("a name or term")
