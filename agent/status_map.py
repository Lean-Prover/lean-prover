"""A map of a project: what is proved, what is missing, and what waits for it — ``prover status --map``.

Every theorem stands to the right of what it uses. The page is one file that needs no
network, so it can be mailed or put on a site. The idea is the dependency graph of
leanblueprint; there a person draws it, here Lean knows it.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Hashable, Iterable
from dataclasses import dataclass
from html import escape
from itertools import pairwise
from pathlib import Path
from urllib.parse import quote

from .status import Node, Status

MOST = 140                             # boxes that one can still read
ROW, GAP, COLUMN = 34, 12, 60          # heights of a box and between boxes; width between columns
CHAR, LONGEST = 7.3, 34                # width of a letter; letters that fit into a box
STATES = {                             # sign, one of them, several of them
    "gap": ("○", "to prove", "to prove"),
    "waits": ("…", "waits for a gap", "wait for a gap"),
    "assumed": ("◇", "assumed", "assumed"),
    "finished": ("✓", "finished", "finished"),
}

Point = tuple[float, float]


@dataclass(slots=True)
class Layout:
    boxes: dict[int, tuple[float, float, float]]           # x, y and width of every node
    lines: list[tuple[int, int, list[Point]]]              # used, user, and the points between them
    width: float
    height: float


# ---- which boxes ----

def chosen(nodes: list[Node], most: int = MOST) -> list[int]:
    """The nodes to draw: those connected to another one or left open, and only
    unfinished ones when that is too much."""
    users: dict[int, list[int]] = defaultdict(list)
    for i, n in enumerate(nodes):
        for u in n.uses:
            users[u].append(i)
    linked = [i for i, n in enumerate(nodes) if n.uses or users[i] or n.state != "finished"]
    if len(linked) <= most:
        return linked
    # The gaps that most depends on come first, each with what waits for it.
    kept: dict[int, None] = {}
    unfinished = [i for i in linked if nodes[i].state != "finished"]
    for i in sorted(unfinished, key=lambda i: (nodes[i].state == "waits", -len(users[i]))):
        kept.update(dict.fromkeys([i, *(j for j in users[i] if nodes[j].state != "finished")]))
    return sorted(list(kept)[:most])


def _after(start: Iterable[int], needs: dict[int, list[int]]) -> list[int]:
    """These and all they need, everything after what it needs itself."""
    done: dict[int, None] = {}
    todo = list(start)[::-1]
    while todo:
        if todo[-1] in done:
            todo.pop()
        elif new := [u for u in needs[todo[-1]] if u not in done]:
            todo += new
        else:
            done[todo.pop()] = None
    return list(done)


def _nearest(uses: dict[int, list[int]]) -> dict[int, list[int]]:
    """Leave out what is also used through something else."""
    below: dict[int, set[int]] = {}
    for i in _after(uses, uses):
        below[i] = set(uses[i]).union(*(below[u] for u in uses[i]))
    return {i: [u for u in us if not any(u in below[v] for v in us)] for i, us in uses.items()}


# ---- where they stand ----

def layout(nodes: list[Node], picked: list[int]) -> Layout:
    kept = set(picked)
    uses = _nearest({i: [u for u in nodes[i].uses if u in kept] for i in picked})
    column = _columns(uses)
    # A line over several columns passes each of them at a place of its own: a stop.
    columns: list[list[Hashable]] = [[] for _ in range(max(column.values(), default=0) + 1)]
    for i in picked:
        columns[column[i]].append(i)
    chains = []
    for i, us in uses.items():
        for u in us:
            stops = [(u, i, c) for c in range(column[u] + 1, column[i])]
            for stop in stops:
                columns[stop[2]].append(stop)
            chains.append([u, *stops, i])
    place = _heights(columns, chains)

    def width(i: int) -> float:
        return len(_short(nodes[i].name)) * CHAR + 44

    wide = [max((width(p) for p in one if isinstance(p, int)), default=0) for one in columns]
    left = [sum(wide[:c]) + COLUMN * c for c in range(len(wide))]
    lines = []
    for u, *stops, i in chains:
        points = [(left[column[u]] + width(u), place[u])]
        for stop in stops:
            points += [(left[stop[2]], place[stop]), (left[stop[2]] + wide[stop[2]], place[stop])]
        lines.append((u, i, [*points, (left[column[i]], place[i])]))
    return Layout({i: (left[column[i]], place[i] - ROW / 2, width(i)) for i in picked}, lines,
                  sum(wide) + COLUMN * (len(wide) - 1), max((place[p] + _tall(p) / 2 for p in place), default=0))


def _columns(uses: dict[int, list[int]]) -> dict[int, int]:
    """One column to the right of everything it uses, and as near to its users as that allows."""
    column: dict[int, int] = {}
    order = _after(uses, uses)
    for i in order:
        column[i] = max((column[u] + 1 for u in uses[i]), default=0)
    first: dict[int, int] = {}         # the column of the first user
    for i in order[::-1]:
        column[i] = max(column[i], first.get(i, 0) - 1)
        for u in uses[i]:
            first[u] = min(first.get(u, column[i]), column[i])
    return column


def _tall(p: Hashable) -> float:
    return ROW if isinstance(p, int) else 4


def _heights(columns: list[list[Hashable]], chains: list[list[Hashable]]) -> dict[Hashable, float]:
    """The middle of every box and stop: few lines cross, and what is connected is at the same height."""
    before, after = defaultdict(list), defaultdict(list)
    for chain in chains:
        for a, b in pairwise(chain):
            after[a].append(b)
            before[b].append(a)
    place = {p: float(k) for one in columns for k, p in enumerate(one)}

    def mean(p: Hashable, near: list[Hashable]) -> float:
        return sum(place[q] for q in near) / len(near) if near else place[p]

    for turn in range(24):             # the order: each at the mean of its neighbours on one side
        near = after if turn % 2 else before
        for one in columns[::-1] if turn % 2 else columns:
            wanted = {p: mean(p, near[p]) for p in one}
            one.sort(key=wanted.__getitem__)
            place.update({p: float(k) for k, p in enumerate(one)})
    for one in columns:
        y = 0.0
        for p in one:
            place[p] = y + _tall(p) / 2
            y += _tall(p) + GAP
    for turn in range(24):             # the heights: as near to the neighbours as the others in the column let it
        for one in columns if turn % 2 else columns[::-1]:
            wanted = [mean(p, before[p] + after[p]) for p in one]
            down = _apart(wanted, [_tall(p) for p in one])
            up = [-y for y in _apart([-y for y in wanted[::-1]], [_tall(p) for p in one[::-1]])][::-1]
            place.update({p: (a + b) / 2 for p, a, b in zip(one, down, up, strict=True)})
    top = min((place[p] - _tall(p) / 2 for p in place), default=0)
    return {p: y - top for p, y in place.items()}


def _apart(wanted: list[float], tall: list[float]) -> list[float]:
    """Move things down until they do not overlap."""
    out, free = [], float("-inf")
    for y, h in zip(wanted, tall, strict=True):
        out.append(max(y, free + h / 2))
        free = out[-1] + h / 2 + GAP
    return out


# ---- the page ----

def _short(name: str) -> str:
    return name if len(name) <= LONGEST else f"{name[:LONGEST // 2 - 3]}…{name[-(LONGEST // 2 + 2):]}"


def _curve(points: list[Point]) -> str:
    out = f"M{points[0][0]:.1f} {points[0][1]:.1f}"
    for (x, y), (x2, y2) in pairwise(points):
        middle = (x + x2) / 2
        out += f"C{middle:.1f} {y:.1f} {middle:.1f} {y2:.1f} {x2:.1f} {y2:.1f}" if abs(y - y2) > .05 else f"H{x2:.1f}"
    return out


def drawing(status: Status, picked: list[int]) -> str:
    """The map as SVG. Its looks come from the style sheet of the page."""
    nodes, where = status.nodes, layout(status.nodes, picked)
    size = f"{where.width + 8:.0f}", f"{where.height + 8:.0f}"
    out = [(f'<svg class="map" viewBox="-4 -4 {size[0]} {size[1]}" width="{size[0]}" height="{size[1]}" '
            f'role="group" aria-label="Map of {escape(status.root.name)}">')]
    out += [f'<path class="line {nodes[u].state}" data-from="{u}" data-to="{i}" d="{_curve(points)}"/>' for u, i, points in where.lines]
    for i, (x, y, width) in where.boxes.items():
        node = nodes[i]
        sign, says, _ = STATES[node.state]
        out.append(f'<g class="box {node.state}" data-node="{i}" tabindex="0" role="button" transform="translate({x:.1f} {y:.1f})" '
                   f'aria-label="{escape(node.name)}, {says}"><title>{escape(node.name)}\n{escape(node.file)}:{node.line}, {says}</title>'
                   f'<rect width="{width:.1f}" height="{ROW}" rx="8"/><text class="sign" x="17" y="{ROW / 2 + 4.5}">{sign}</text>'
                   f'<text x="31" y="{ROW / 2 + 4.5}">{escape(_short(node.name))}</text></g>')
    return "\n".join([*out, "</svg>"])


def page(status: Status) -> str:
    """The whole page: `status_map.html` with everything filled in."""
    nodes, picked = status.nodes, chosen(status.nodes)
    legend = ((state, sum(n.state == state for n in nodes)) for state in STATES)
    facts = {i: {"name": nodes[i].name, "place": f"{nodes[i].file}:{nodes[i].line}", "link": _address(status, nodes[i]),
                 "state": STATES[nodes[i].state][1]} for i in picked}
    parts = {
        "TITLE": escape(status.root.name), "DONE": str(status.finished), "ALL": str(status.theorems),
        "SHARE": f"{status.finished / status.theorems if status.theorems else 1:.4f}",
        "LEGEND": "".join(f'<li class="{state}"><i>{STATES[state][0]}</i><b>{count}</b> {STATES[state][2]}</li>' for state, count in legend if count),
        "MAP": drawing(status, picked) if picked else "",
        "HIDDEN": "" if picked else "hidden",
        "NOTE": _note(nodes, picked), "ROWS": _rows(status), "NOROWS": "" if status.gaps else "hidden",
        "FACTS": json.dumps(facts, ensure_ascii=False).replace("<", "\\u003c"),
    }
    text = Path(__file__).with_name("status_map.html").read_text(encoding="utf-8")
    return re.sub(r"@([A-Z]+)@", lambda m: parts[m[1]], text)


def _note(nodes: list[Node], picked: list[int]) -> str:
    left_out = len(nodes) - len(picked)
    if len(picked) == MOST:
        return f"The project is large: these are the {len(picked)} that matter most for what is left."
    return f"Not drawn, because nothing here uses them: {left_out} finished {'theorem' if left_out == 1 else 'theorems'}." if left_out else ""


def _rows(status: Status) -> str:
    """The gaps, the most needed first, as rows of a table."""
    number = {(n.name, n.file, n.line): i for i, n in enumerate(status.nodes)}
    return "".join(f'<tr><td><button data-goto="{number[g.name, g.file, g.line]}">{escape(g.name)}</button></td>'
                   f'<td><a href="{escape(_address(status, g))}">{escape(g.place)}</a></td><td>{len(g.needed_by) or ""}</td></tr>'
                   for g in status.gaps)


def _address(status: Status, item: object) -> str:
    return f"vscode://file{quote(str(status.root / item.file))}:{item.line}"


__all__ = ["chosen", "drawing", "layout", "page"]
