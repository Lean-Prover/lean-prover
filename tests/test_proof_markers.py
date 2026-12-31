"""These source hints have no effect on a mathematical verdict."""

import pytest

from agent.proofkit.markers import isolated_bullets, markers, masked_lines
from agent.proofkit.trace import isolated_branch, tactic_edit


def tokens(src):
    rows = list(markers(src))
    for item in rows:
        assert src[item.offset + item.first : item.offset + item.end] == item.token
        assert item.raw == src.splitlines()[item.line - 1]
    return [(m.line, m.token) for m in rows]


def test_explicit_admissions_and_holes_are_not_identifier_fragments():
    body = (
        "example (α : Type) : True := by sorry -- no claim\n"
        "def a := (admit, ?_, sorry)\n"
        "sorryAx sorry_1 sorryβ sorry₂ sorry? sorry' sorry! sorry\u0308 x.admit admit.now\n"
        "«sorry» `sorry x?_ ?_foo ·admit\n"
    )
    assert tokens(body) == [
        (1, "sorry"),
        (2, "admit"),
        (2, "?_"),
        (2, "sorry"),
        (4, "admit"),
    ]


def test_documentation_and_strings_are_opaque():
    body = (
        "/-! Sorry examples /- ?_ -/ \n"
        "·\n"
        "sorry -/ -- admit\n"
        'def s := "hello \\"sorry\\" \\\\\n'
        "·\n"
        'sorry" -- ?_\n'
        'def r := r##"a "sorry" /- \n'
        "·\n"
        'admit "##\n'
        "def n := «admit -- sorry»\n"
        """def c := '"' -- sorry\n"""
        "example : True := by /- note -/ sorry"
    )
    assert tokens(body) == [(12, "sorry")]
    assert isolated_branch(body) == (body, [])


@pytest.mark.parametrize("opening", ["/- /- x -/", '"', 'r#"', "«"])
def test_unfinished_documents_do_not_expose_embedded_markers(opening):
    src = opening + "\n  ·\n  sorry\nend"
    assert tokens(src) == []
    assert isolated_branch(src) == (src, [])
    cursor = src.index("sorry") + 1
    edit = tactic_edit(src, 3, 4, "trivial")
    assert edit["start"] == edit["end"] == cursor


def test_plain_lines_preserve_offsets_and_resolve_pending_blocks():
    body = (
        "example : True := by\r\n"
        "  trivial\r\n"
        "section A\r\n"
        "theorem t : True := by\r\n"
        "/- notes\r\n"
        "sorry\r\n"
        "-/\r\n"
        "end A\r\n"
        'def s := "text\r\n'
        "admit\r\n"
        'more"\r\n'
        "example : True := by ?_"
    )
    assert tokens(body) == [(4, "by"), (12, "?_")]


def test_indentation_ignores_blank_lines_and_nested_comments():
    src = (
        "example : True ∧ True := by\r\n"
        "  constructor\r\n"
        "  · -- first\r\n"
        "  /- text /- comment -/ -/\r\n"
        "    trivial\r\n"
        "  · -- second\r\n"
        "  -- another comment\r\n"
        "end"
    )
    assert tokens(src) == [(6, "·")]
    for word in ("skip", "sorry"):
        text, lines = isolated_bullets(src, word)
        assert text == src.replace("· -- second", f"· {word} -- second")
        assert lines == [6]
    with pytest.raises(ValueError):
        isolated_bullets(src, "custom")


def test_caret_insertion_and_unfinished_by_are_independent_of_bullet_branch():
    src = "theorem one : True := by\nexample : True := by\n  · \nend A\n"
    assert tokens(src) == [(1, "by"), (3, "·")]
    branch, holes = isolated_branch(src)
    assert holes == [3] and branch == src.replace("· ", "·  skip")
    assert (
        tactic_edit(src, 1, len(src.splitlines()[0]) + 1, "trivial")["text"]
        == " trivial"
    )
    assert tokens("theorem t : True := by\n  -- comment\n  trivial") == []
    assert tokens("theorem t : True := by   /- still writing -/") == [(1, "by")]


def test_many_adjacent_bullets_are_ordered_and_linear_in_output_size():
    src = "  ·\n" * 20_000 + "    exact h\n"
    clone, holes = isolated_branch(src)
    assert holes == list(range(1, 20_000))
    assert clone == "  · skip\n" * 19_999 + "  ·\n    exact h\n"


def test_proof_body_can_follow_a_deeper_continuation_line():
    example = "theorem exampleName :\n    True := by\n"
    assert tokens(example + "  open Classical in\n    trivial\n") == []
    assert tokens(example + "  #adaptation_note /-- note -/\n  trivial\n") == []
    assert tokens(example + "theorem another : True := by trivial\n") == [(2, "by")]


def test_explicit_markers_preserve_offsets_when_block_detection_is_disabled():
    source = (
        "theorem exampleName : True := by\r\n"
        "\t-- a blank body with sorry and ?_\r\n"
        "theorem next : True := by admit\r\n"
        "  ·\r\n"
        "  · exact ?_ -- later\r\n"
        "example : True := by  -- unfinished"
    )
    all_rows = list(markers(source))
    assert [item.token for item in all_rows] == ["by", "admit", "·", "?_", "by"]
    assert list(markers(source, include_empty=False)) == [all_rows[1], all_rows[3]]
    assert all_rows[-1].offset + all_rows[-1].caret == source.index("  -- unfinished")
    assert all_rows[2].offset + all_rows[2].caret == source.index("·") + 1


def test_leading_comments_respect_the_lexical_state_and_character_columns():
    code = (
        "\t -- /- ?_ sorry\r\n"
        "/- opening\n-- -/ sorry\n"
        'def s := r#"line\n-- "# admit\n'
        "«name\n-- » ?_\n"
        "    -- « /- \" -- end"
    )
    first = next(masked_lines(code))
    assert first == ("\t -- /- ?_ sorry", "\t " + " " * len("-- /- ?_ sorry"), 0)
    assert tokens(code) == [(3, "sorry"), (5, "admit"), (7, "?_")]


def test_identifier_primes_do_not_consume_the_next_character_literal():
    src = """def x' := '"' -- comment
def y := r#"unclosed "sorry" example"#
def z := r"admit" -- sorry
example : True := by sorry"""
    assert tokens(src) == [(4, "sorry")]
