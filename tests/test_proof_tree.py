from agent.proofkit.trace import (
    choose_proof,
    goal_parts,
    insert_tactic,
    isolated_branch,
    plain_goals,
    proof_tree,
    tactic_edit,
    tactic_options,
)


def trace(*rows, finished=False, hidden=None):
    data = [{"line": i+1, "code": code, "goals": goals, "errors": errors}
            for i, (code, goals, errors) in enumerate(rows)]
    return proof_tree({"name": "t", "line": 1, "finished": finished, "rows": data}, "", hidden)


def test_projection_tree():
    ctx = "P Q : Prop\nh : P ∧ Q\n⊢ "
    tree = trace(
        ("theorem t := by", [ctx + "Q ∧ P"], []),
        ("constructor", [ctx + "Q", ctx + "P"], []),
        ("· exact h.right", [ctx + "P"], []),
        ("· skip", [ctx + "P"], ["unsolved goals"]),
        hidden=[4],
    )
    root, first, second = tree["nodes"]
    assert root["children"] == [1, 2] and root["tactic"] == "constructor"
    assert first["state"] == "closed" and second["state"] == "open"
    assert tree["open"] == [2] and not tree["finished"]
    assert second["tactic"] == ""
    assert tactic_options(second["raw"])[0]["code"] == "exact h.left"
    assert goal_parts("case x\n" + ctx + "P")["case"] == "case x"


def test_identical_goals_keep_sibling_identity():
    tree = trace(
        ("theorem t := by", ["⊢ True ∧ True"], []),
        ("constructor", ["⊢ True", "⊢ True"], []),
        ("trivial", ["⊢ True"], []), ("trivial", [], []), finished=True,
    )
    assert tree["finished"] and tree["nodes"][1]["line"] == 3 and tree["nodes"][2]["line"] == 4


def test_named_identical_goals_can_be_solved_in_reverse_order():
    left, right = "case left\n⊢ True", "case right\n⊢ True"
    tree = trace(
        ("theorem t := by", ["⊢ True ∧ True"], []),
        ("constructor", [left, right], []),
        ("case right => trivial", [left], []),
        ("trivial", [], []),
        finished=True,
    )
    assert tree["nodes"][1]["case"] == "case left"
    assert tree["nodes"][2]["case"] == "case right"
    assert tree["nodes"][2]["line"] == 3
    assert tree["nodes"][1]["line"] == 4
    assert tree["finished"] and not tree["open"]


def test_reordered_children_keep_exact_matches_before_fallback():
    left, right = "case a\n⊢ True", "case b\n⊢ True"
    tree = trace(
        ("theorem t := by", ["⊢ True ∧ True"], []),
        ("constructor", [left, right], []),
        ("rotate_left", [right, "⊢ True"], []),
        ("trivial", ["⊢ True"], []),
    )
    assert tree["open"] == [1]
    assert tree["nodes"][2]["state"] == "closed"


def test_failed_or_incomplete():
    for code, error, state in [("· sorry", [], "open"), ("exact x", ["Unknown identifier"], "failed")]:
        tree = trace(("theorem t := by", ["⊢ False"], []), (code, [], error))
        assert tree["nodes"][0]["state"] == state and tree["open"] == [0]


def test_branch_and_unicode_column():
    raw = "  ·\n    trivial\n  · \nend Logic\n"
    branch, hidden = isolated_branch(raw)
    assert hidden == [3] and branch.endswith("  ·  skip\nend Logic\n")
    edit, n, col = insert_tactic(raw, 3, 5, "exact h.left")
    assert edit.endswith("  · exact h.left\nend Logic\n") and (n, col) == (3, 17)
    assert insert_tactic("  · sorry", 1, 5, "exact h.right")[0] == "  · exact h.right"
    assert choose_proof([{"line": 1, "rows": [1]}, {"line": 4, "rows": [1]}], 2)["line"] == 1
    assert len(plain_goals("case L\n⊢ A\n\ncase R\n⊢ B")) == 2
    assert plain_goals(None) == []


def test_plain_goal_433_markdown():
    context = "P Q : Prop\nh : P ∧ Q\n⊢ "
    goals = ["case left\n" + context + "Q", "case right\n" + context + "P"]
    fenced = ["```lean\n" + g + "\n```" for g in goals]
    assert plain_goals("\n---\n".join(fenced)) == goals
    assert plain_goals(fenced[1].replace("\n", "\r\n")) == goals[1:]
    assert plain_goals("no goals") == []
    assert plain_goals(fenced[0][:-1]) == []
    assert tactic_options(plain_goals(fenced[1])[0])[0]["code"] == "exact h.left"


def test_edit_replaces_whole_gap_at_any_caret_with_unicode_context():
    for gap in ("sorry", "admit"):
        source = f"theorem 𝔸 : True := by\r\n  · {gap}  -- preserve this\r\n"
        for col in range(5, 11):
            edit = tactic_edit(source, 2, col, "trivial")
            assert source[edit["start"]:edit["end"]] == gap
            text, line, column = insert_tactic(source, 2, col, "trivial")
            assert text == source.replace(gap, "trivial")
            assert (line, column) == (2, 12)
    inline = "theorem t : True := by sorry"
    assert insert_tactic(inline, 1, len(inline) + 1, "trivial")[0] == inline.replace("sorry", "trivial")
    for text in ("  · sorryAx", "  admitMore", "-- by sorry", '  trace "by sorry"'):
        col = text.rfind("sorry") + 1 if "sorry" in text else 3
        edit = tactic_edit(text, 1, col, "rfl")
        assert edit["start"] == edit["end"]


def test_comments_are_not_open_obligations():
    for code in ("trivial -- sorry", 'trace "admit"; trivial'):
        tree = trace(("theorem t := by", ["⊢ True"], []), (code, [], []), finished=True)
        assert tree["finished"] and tree["nodes"][0]["state"] == "closed"
    tree = trace(
        ("theorem t := by", ["⊢ True ∧ True"], []),
        ("constructor", ["⊢ True", "⊢ True"], []),
        ("trivial -- sorry", ["⊢ True"], []),
        ("sorry", [], []),
    )
    assert tree["open"] == [2] and tree["nodes"][1]["state"] == "closed"


def test_tactics_use_the_real_context_and_logical_structure():
    assert tactic_options("a : A ∧ B ∧ C\n⊢ C")[0]["code"] == "exact a.right.right"
    assert tactic_options("k : (A ∧ B) ∧ C\n⊢ A")[0]["code"] == "exact k.left.left"
    assert tactic_options("a : A → B ∧ C\n⊢ C") == []
    assert tactic_options("q : A ∨ B ∧ C\n⊢ A") == []
    assert tactic_options("eq : x = y\n⊢ y = x")[0]["code"] == "exact Eq.symm eq"
    assert tactic_options("b : B\n⊢ A ∨ B")[0]["code"] == "exact Or.inr b"
    assert tactic_options("h : False\n⊢ P")[0]["code"] == "exact False.elim h"
    assert tactic_options("⊢ A → B ∧ C")[0]["code"] == "intro"
    assert tactic_options("z : A ∧ B\nh : A\n⊢ A")[0]["code"] == "exact h"
    assert not tactic_options("⊢ ")
