"""`prover status --map`: where the boxes stand, and what the page says."""

from __future__ import annotations

import json
import random
import re
from pathlib import Path

import pytest

from agent import main, status, status_map
from tests.lean_project import make_project, needs_lean

Node = status.Node


def made_up(count: int, seed: int) -> list[Node]:
    rng = random.Random(seed)
    nodes = []
    for i in range(count):
        uses = sorted({rng.randrange(i) for _ in range(rng.choice([0, 1, 2, 3]))}) if i else []
        open_ = any(nodes[u].state in ("gap", "waits") for u in uses)
        nodes.append(Node("t" * rng.randrange(1, 60) + str(i), "A.lean", i + 1, "gap" if rng.random() < .1 else "waits" if open_ else "finished", uses))
    return nodes


@pytest.mark.parametrize(("count", "seed"), [(1, 0), (12, 1), (60, 2), (400, 3)])
def test_boxes_stand_to_the_right_of_what_they_use_and_do_not_overlap(count, seed) -> None:
    nodes = made_up(count, seed)
    picked = status_map.chosen(nodes)
    assert 0 < len(picked) <= status_map.MOST or not any(n.uses for n in nodes)
    where = status_map.layout(nodes, picked)
    boxes = where.boxes
    assert set(boxes) == set(picked)
    for used, user, points in where.lines:
        assert boxes[used][0] + boxes[used][2] < boxes[user][0]
        assert [x for x, _ in points] == sorted(x for x, _ in points)
    placed = sorted(boxes.values())
    for i, (x, y, w) in enumerate(placed):
        assert x >= -.01 and y >= -.01 and x + w <= where.width + .01 and y + status_map.ROW <= where.height + .01
        for x2, y2, _ in placed[i + 1:]:
            assert x + w <= x2 or abs(y - y2) >= status_map.ROW + status_map.GAP - .01


def test_only_the_nearest_uses_are_drawn() -> None:
    nodes = [Node("a", "A.lean", 1, "finished"), Node("b", "A.lean", 2, "finished", [0]), Node("c", "A.lean", 3, "finished", [0, 1])]
    assert [(u, i) for u, i, _ in status_map.layout(nodes, [0, 1, 2]).lines] == [(0, 1), (1, 2)]


def test_what_is_drawn() -> None:
    alone = [Node(f"alone{i}", "A.lean", i, "finished") for i in range(3)]
    gap = Node("gap", "A.lean", 9, "gap")
    assert status_map.chosen([*alone, gap]) == [3]
    # In a large project: what is open, the gap that most rests on first.
    many = [Node("root", "A.lean", 1, "gap"), *(Node(f"w{i}", "A.lean", i, "waits", [0]) for i in range(500)), gap,
            *(Node(f"f{i}", "A.lean", i, "finished", [0]) for i in range(500))]
    picked = status_map.chosen(many)
    assert len(picked) == status_map.MOST and picked[0] == 0 and {many[i].state for i in picked} == {"gap", "waits"}


def test_names_are_not_read_as_html() -> None:
    name = "«<script>alert(1)</script> @MAP@»"
    found = status.Status(Path("/x/<b>demo"), 2, 0, gaps=[status.Item(name, "theorem", "a b.lean", 3, ["user"])],
                          nodes=[Node(name, "a b.lean", 3, "gap"), Node("user", "a b.lean", 5, "waits", [0])])
    page = status_map.page(found)
    assert "<script>alert" not in page and "<b>demo" not in page
    assert set(re.findall(r"@[A-Z]+@", page)) == {"@MAP@"} and page.count("<svg") == 1       # the name, and not a second map
    assert "vscode://file/x/%3Cb%3Edemo/a%20b.lean:3" in page and page.count('class="box ') == 2
    facts = json.loads(re.search(r'id="facts">(.*?)</script>', page, re.DOTALL)[1])
    assert facts["0"]["name"] == name and facts["1"]["state"] == "waits for a gap"


def test_a_finished_project() -> None:
    page = status_map.page(status.Status(Path("/x/demo"), 1, 1, nodes=[Node("a", "A.lean", 1, "finished")]))
    assert "<em>1 of 1</em>" in page and "nothing here uses them: 1 finished theorem." in page
    assert "<svg" not in page and '<section hidden>' in page and page.count("hidden>") == 4


@needs_lean
def test_the_map_of_a_project(tmp_path, capsys) -> None:
    import subprocess

    root = make_project(tmp_path / "demo")
    (root / "Demo" / "Basic.lean").write_text("""\
axiom assumed : 1 + 1 = 2
theorem gap (a : Nat) : a = a + 0 := by
  sorry
def value : { n : Nat // n = n + 0 } := ⟨3, gap 3⟩
theorem through_value : value.1 = value.1 + 0 := value.2
theorem direct : 2 = 1 + 1 := assumed.symm
theorem done : True := trivial
theorem on_top : True ∧ True := ⟨done, done⟩
""", encoding="utf-8")
    subprocess.run(["lake", "build"], cwd=root, check=True, capture_output=True, timeout=300)
    found = status.project_status(root)
    nodes = {n.name: (n.state, [found.nodes[u].name for u in n.uses]) for n in found.nodes}
    assert nodes == {"assumed": ("assumed", []), "gap": ("gap", []), "through_value": ("waits", ["gap"]),
                     "direct": ("finished", ["assumed"]), "done": ("finished", []), "on_top": ("finished", ["done"])}
    with pytest.raises(SystemExit) as done:
        main.cli(["status", str(root), "--map", str(tmp_path / "map.html")])
    assert done.value.code == 1 and "map.html. Open it in a browser." in capsys.readouterr().err
    assert (tmp_path / "map.html").read_text(encoding="utf-8").count('class="box ') == 6
