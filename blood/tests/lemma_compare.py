"""Compare native lemma lookup with the Python name and statement indexes."""

import json
import sys
from pathlib import Path

from cli_test import CliTest

ROOT = Path(__file__).resolve().parents[2]


def listing():
    yield "> Nat"
    yield "Nat.add_zero\tNat.add Eq 0\tNat\tNat.add_comm\t12 18"
    yield "Nat.zero_add\tNat.add Eq 0\tNat\tNat.add_comm\t19 22"
    yield "Nat.add_comm\tEq Nat.add Nat.add\tNat\tNat.add_swap\t23 24"
    yield "Nat.add_swap\tEq Nat.add Nat.add\tNat\t\t25 29"
    yield "Nat.succ_le_succ_iff\tNat.succ LE.le Iff\tNat\tNat.add_zero\t34 40"
    yield "Nat.succLeIff\tNat.succ LE.le Iff\tNat\tNat.add_swap\t42 45"
    yield "Nat.eq_13"
    yield "Nat.casesOn"
    yield "Nat.instFoo.hidden"
    yield "Nat.match_7.aux"
    yield "Lean.unknown"
    yield "> Mathlib.Sample"
    yield "Demo.subset_union\tSubset Union.union\tSet\tDemo.mem_union\t8 11"
    yield "Demo.mem_union\tIff Union.union Membership.mem\tSet\t\t13 15"
    yield "Demo.mem_union'\tIff Union.union Membership.mem\tSet\tDemo.mem_union\t16 20"
    yield "Demo.mul_comm\tEq HMul.hMul HMul.hMul\tNat\t\t23 24"
    yield "Demo.prime_dvd\tDvd.dvd\tNat Nat.Prime\tUnknown.only\t25 26"
    yield "Demo.eval₂\tEq\tNat\t\t28 30"
    yield "Demo.zero_line\tEq\tNat\t\t0 2"
    yield "List.mem"
    yield "mem"
    yield "Example.response"
    yield "Demo.oddAdd"
    yield "Demo.word_word"
    yield "Demo.word"
    # Enough equally named results to exercise the sixty-row cutoff, ties,
    # repeated constants, and lemmas cited by similar proofs.
    for i in range(90):
        symbols = ["Eq"] * (i % 8 + 1)
        symbols.append("Nat.add" if i % 2 else "Nat.sub")
        premise = "Nat.add_zero" if i % 3 else "Nat.zero_add"
        yield f"Example.add_term_{i}\t{' '.join(symbols)}\tNat\t{premise}\t{i + 1} {i + 2}"


QUERIES = [
    "Nat.add_zero",
    "add_zero",
    "Nat.add_zerro",
    "succLeIff",
    "Nat.succ_le_succ_iff",
    "Demo.eval₂",
    "Nat.eq_13",
    "Nat.casesOn",
    "unknown",
    "instFoo",
    "aux",
    "add",
    "word_word",
    "Demo.mem_union'",
    "add_term",
    "odd_add",
    "mul_comm",
    "missing",
    "term_27",
    "Demo.zero_line",
]
GOALS = [
    ("x : Nat\n⊢ x + 0 = x", [["Nat.add", "Eq", "0"], ["Nat"]]),
    ("x y : Nat\n⊢ x + y = y + x", [["Eq", "Nat.add", "Nat.add"], ["Nat"]]),
    ("n : Nat\n⊢ Nat.succ n ≤ n", [["Nat.succ", "LE.le"], ["Nat"]]),
    ("s t : Set ℕ\n⊢ s ⊆ s ∪ t", [["Subset", "Union.union"], ["Set"]]),
    ("p : ℕ\nh : Nat.Prime p\n⊢ p ∣ p", [["Dvd.dvd"], ["Nat", "Nat.Prime"]]),
    ("x : Nat\n⊢ x = x", [["Eq"] * 9, ["Nat"]]),
    ("x : Nat\n⊢ x + 0 = x", None),
    ("s : Set ℕ\n⊢ {n | n ∈ s} ⊆ s", None),
    ("n : Nat\n⊢ Nat.succ n ≤ n", None),
    ("x : Nat\n⊢ x = x", [[], []]),
    ("a : α\nl : List α\n⊢ a ∈ a :: l", None),
]


def compare(case):
    from agent import names

    lean = case.cwd / "lean"
    rows = list(listing())
    (lean / "lemma-listing.tsv").write_text("\n".join(rows) + "\n")
    known = names.Names.build(rows, case.cwd / "reference.db")
    count = 0

    def check(query, limit, found):
        exact = query in known
        if exact:
            found = list(dict.fromkeys([query, *found]))[:limit]
        origins = known.origins(found)
        response = case.call("find_lemmas", {"query": query, "limit": limit})
        result = response["result"]
        assert result["exists"] == exact, query
        expected = [
            {"name": name, "source": "local_index", **origins[name]} for name in found
        ]
        assert result["provenance"] == expected, (
            query,
            limit,
            found,
            [row["name"] for row in result["provenance"]],
        )
        assert len(result["lemmas"]) == len(found)
        assert not result["imports_verified"] and not result["suggested_imports"]

    for i, query in enumerate(QUERIES):
        limit = [8, 1, 3, 10, 30][i % 5]
        check(query, limit, known.search(names.words(query), limit))
        count += 1
    for i, (goal, parts) in enumerate(GOALS):
        limit = [8, 30, 3, 2, 1][i % 5]
        (lean / "lemma-goal.json").write_text(json.dumps([goal, parts]))
        same = [row[0] for row in known.related(parts, 3)] if parts else []
        likely = known.about(goal, limit, parts)
        ordered = list(dict.fromkeys(same + likely))[:limit]
        check(goal, limit, ordered or known.search(names.goal_words(goal)[0], limit))
        count += 1

    trace = lean / "trace-helper"
    trace.touch()
    case.cli(
        "ask", "theorem probePremises (x : Nat) : x + 0 = x", "--offline", "--no-model"
    )
    requests = [
        record["request"]
        for line in trace.read_text().splitlines()
        if (record := json.loads(line))["mode"] == "--serve"
    ]
    (search,) = [request for request in requests if "premises" in request]
    earlier = names.Stated(
        "Demo.earlier", 0, [["Nat.add", "Eq"], []], ("Nat.add_zero",)
    )
    expected = known.about(
        "x : ℕ\n⊢ x + 0 = x", 48, [["Nat.add", "Eq"], []], "t", [earlier]
    )
    assert search["premises"] == [[0, expected]], search["premises"]
    print(
        f"{count} lemma rankings, exact matches, source locations and proof premises agree"
    )


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    client = CliTest()
    try:
        client.setUp()
        compare(client)
    finally:
        client.doCleanups()
