"""Local pilots for tactic ranking and integer function contracts."""

from __future__ import annotations

import argparse
import ast
import hashlib
import itertools
import json
import math
import operator
import re
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import lean


def add_commands(sub) -> None:
    rank = sub.add_parser("tactic-ranker", help="train or query a small local arithmetic tactic ranker")
    actions = rank.add_subparsers(dest="action", required=True)
    train = actions.add_parser("train", help="recheck a JSONL corpus with Lean and fit a classifier")
    train.add_argument("corpus", type=Path)
    train.add_argument("--out", type=Path, required=True)
    train.set_defaults(fn=_run)
    suggest = actions.add_parser("suggest", help="rank tactics for an arithmetic theorem")
    suggest.add_argument("ranker", type=Path)
    suggest.add_argument("statement")
    suggest.set_defaults(fn=_run)
    serve = actions.add_parser("serve", help="serve arithmetic suggestions over local JSON lines on stdin")
    serve.add_argument("ranker", type=Path)
    serve.set_defaults(fn=_run)
    verify = sub.add_parser("verify-function", help="check a Python integer expression against an equality contract")
    verify.add_argument("source", type=Path)
    verify.add_argument("--spec", required=True, help="expected result using argument names and +, -, *")
    verify.set_defaults(fn=_run, action="verify")


def _check(source: str) -> tuple[bool, str]:
    from .prover_loop import _resolve_lean_dir

    root = _resolve_lean_dir().resolve()
    scratch = root / "tmp"
    if not root.is_dir() or scratch.is_symlink():
        raise ValueError("Set PROVER_LEAN_DIR to a Lean project with a writable tmp directory.")
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as folder:
        file = Path(folder) / "Pilot.lean"
        file.write_text(source, encoding="utf-8")
        return lean.check_file(file, root, timeout=120)


# Only these exact tactic names and the restricted goal grammar reach Lean.
_TACTICS = {"simp", "simp_all", "omega", "ring", "grind", "positivity", "rfl", "linarith", "norm_num"}
_STATEMENT = re.compile(
    r"(?:theorem|lemma) [a-zA-Z_][a-zA-Z_0-9']* +\(([a-z](?: +[a-z]){0,5}) *: *(ℕ|ℤ|Nat|Int)\)"
    r" *: *([a-z0-9 ()+*<=>≤≥↔∧∨→¬^-]{1,256})")
_FORMAT = "arithmetic-ranker-v1"


def _goal(statement: str) -> str:
    """Normalize names so a renamed copy cannot cross the train/test split."""
    match = _STATEMENT.fullmatch(statement.strip())
    if not match:
        raise ValueError("unsupported theorem shape")
    names, typ, goal = match.groups()
    bound = names.split()
    variables = {name: f"v{i}" for i, name in enumerate(bound)}
    if (len(bound) != len(variables) or "--" in goal or re.search(r"[0-9]{5}", goal)
            or any(n not in variables for n in re.findall("[a-z]+", goal))):
        raise ValueError("unsupported arithmetic expression")
    typ = {"ℕ": "Nat", "ℤ": "Int"}.get(typ, typ)
    tokens = re.findall(r"[0-9]+|\S", goal)
    expression = " ".join(variables.get(t, t) for t in tokens)
    return f"({' '.join(variables.values())} : {typ}) : {expression}"


def _features(goal: str) -> list[str]:
    return ["var" if token.startswith("v") else token for token in goal.split()]


def _fit(rows: list[tuple[str, str]]) -> dict:
    counts = Counter()
    tokens = defaultdict(Counter)
    for goal, tactic in rows:
        counts[tactic] += 1
        tokens[tactic].update(_features(goal))
    return {"format": _FORMAT, "counts": dict(counts), "tokens": dict(tokens)}


def _rank(ranker: dict, goal: str) -> list[str]:
    """Multinomial naive Bayes with Laplace smoothing."""
    if not isinstance(ranker, dict) or ranker.get("format") != _FORMAT:
        raise ValueError("unknown tactic ranker format")
    counts, tokens = ranker["counts"], ranker["tokens"]
    if not isinstance(counts, dict) or not isinstance(tokens, dict):
        raise TypeError("malformed ranker")
    if not counts or set(counts) != set(tokens) or not set(counts) <= _TACTICS:
        raise ValueError("invalid tactic classes")
    for group in [counts, *tokens.values()]:
        if not isinstance(group, dict) or not group or any(type(n) is not int or n <= 0 for n in group.values()):
            raise ValueError("invalid ranker counts")
    vocabulary = {word for group in tokens.values() for word in group}
    features = [f for f in _features(goal) if f in vocabulary]

    def score(label: str) -> float:
        table = tokens[label]
        denominator = sum(table.values()) + len(vocabulary)
        return math.log(counts[label]) + sum(math.log((table.get(f, 0) + 1) / denominator) for f in features)

    return sorted(counts, key=lambda label: (-score(label), label))


def _train(corpus: Path, out: Path) -> dict:
    if out.exists():
        raise ValueError("choose a new path for --out")
    examples = {}
    skipped = 0
    with corpus.open(encoding="utf-8") as data:
        for line in data:
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("statement"), str):
                raise TypeError("each JSONL record needs a statement and tactic")
            tactic = row.get("tactic")
            try:
                goal = _goal(row["statement"])
            except ValueError:
                skipped += 1
                continue
            if goal in examples or not isinstance(tactic, str) or tactic not in _TACTICS:
                skipped += 1
                continue
            examples[goal] = tactic
    if len(examples) < 5:
        raise ValueError("need five distinct supported arithmetic examples for a held-out split")
    rows = sorted(examples.items(), key=lambda row: hashlib.sha256(row[0].encode()).digest())
    imports = ["Ring", "Positivity", "Linarith", "NormNum"]
    source = "".join(f"import Mathlib.Tactic.{name}\n" for name in imports)
    source += "".join(f"example {g} := by {t}\n" for g, t in rows)
    ok, log = _check(source)
    if not ok:
        return {"ok": False, "status": "corpus check failed", "diagnostics": log[-1500:]}
    held_out = rows[::5]
    train = [row for i, row in enumerate(rows) if i % 5]
    ranker = _fit(train)
    ranker["train_sha256"] = [hashlib.sha256(g.encode()).hexdigest() for g, _ in train]
    baseline = max(sorted(ranker["counts"]), key=ranker["counts"].get)
    metrics = {
        "train": len(train), "held_out": len(held_out), "skipped": skipped,
        "top_1_matches": sum(_rank(ranker, g)[0] == t for g, t in held_out),
        "baseline_matches": sum(t == baseline for _, t in held_out),
        "baseline": baseline, "verified_batch_sha256": hashlib.sha256(source.encode()).hexdigest(),
    }
    with out.open("x", encoding="utf-8") as file:
        json.dump({**ranker, "metrics": metrics}, file, indent=2)
    return {"ok": True, "status": "trained", **metrics}


def _serve(ranker):
    _rank(ranker, "")
    for line in sys.stdin:
        try:
            if len(line) > 8192:
                raise ValueError("request exceeds 8192 characters")
            data = json.loads(line)
            if not isinstance(data, dict) or not isinstance(data.get("statement"), str):
                raise TypeError("expected a statement")
            goal = _goal(data["statement"])
            result = {"ok": True, "tactics": _rank(ranker, goal), "verified": False}
        except (TypeError, ValueError, RecursionError) as exc:
            result = {"ok": False, "error": str(exc)}
        print(json.dumps(result), flush=True)
    return 0


def _run(args: argparse.Namespace) -> int:
    try:
        if args.action == "train":
            result = _train(args.corpus, args.out)
        elif args.action == "serve":
            return _serve(json.loads(args.ranker.read_bytes()))
        elif args.action == "suggest":
            ranker = json.loads(args.ranker.read_text(encoding="utf-8"))
            result = {"ok": True, "status": "suggestions", "tactics": _rank(ranker, _goal(args.statement))}
        else:
            result = _verify(args.source.read_text(encoding="utf-8"), args.spec)
    except (ValueError, TypeError, SyntaxError, OSError, KeyError, RecursionError, OverflowError) as exc:
        print(json.dumps({"ok": False, "status": "invalid input", "error": str(exc)}))
        return 2
    print(json.dumps(result))
    return 0 if result["ok"] else 1


@dataclass(frozen=True)
class _Expression:
    lean: str
    evaluate: Callable[[tuple[int, ...]], int]


_OPERATORS = {ast.Add: ("+", operator.add), ast.Sub: ("-", operator.sub), ast.Mult: ("*", operator.mul)}


def _expression(node: ast.AST, variables: list[str]) -> _Expression:
    """Translate the allowlisted Python AST. No source text is evaluated or pasted into Lean."""
    if isinstance(node, ast.Name) and node.id in variables:
        index = variables.index(node.id)
        return _Expression(f"v{index}", operator.itemgetter(index))
    if isinstance(node, ast.Constant) and type(node.value) is int and node.value < 10**9:
        return _Expression(str(node.value), lambda _: node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        child = _expression(node.operand, variables)
        return _Expression(f"(-{child.lean})", lambda env: -child.evaluate(env))
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        sign, operation = _OPERATORS[type(node.op)]
        left = _expression(node.left, variables)
        right = _expression(node.right, variables)
        return _Expression(f"({left.lean} {sign} {right.lean})",
                           lambda env: operation(left.evaluate(env), right.evaluate(env)))
    raise ValueError("only integer parameters, small integer literals, +, - and * are supported")


def _verify(source: str, expected: str) -> dict:
    """Check the translated mathematical contract, under unbounded int semantics."""
    if len(source) + len(expected) > 8192:
        raise ValueError("function and specification exceed 8192 characters")
    program = ast.parse(source)
    specification = ast.parse(expected, mode="eval")
    if len(program.body) != 1 or not isinstance(program.body[0], ast.FunctionDef):
        raise ValueError("provide exactly one Python function")
    function = program.body[0]
    params = function.args
    if (function.decorator_list or getattr(function, "type_params", None)
            or not 1 <= len(params.args) <= 6 or params.defaults or params.kwonlyargs
            or params.kwarg or params.vararg or params.posonlyargs
            or len(function.body) > 7 or not isinstance(function.body[-1], ast.Return)
            or not function.body[-1].value):
        raise ValueError("expected one plain function with 1–6 arguments, up to six locals and a final return")
    annotations = [function.returns, *(p.annotation for p in params.args)]
    if not all(isinstance(a, ast.Name) and a.id == "int" for a in annotations):
        raise ValueError("annotate every argument and the result as int")
    names = [p.arg for p in params.args]
    if len(set(names)) != len(names):
        raise ValueError("duplicate parameter names")
    if sum(1 for tree in (program, specification) for _ in ast.walk(tree)) > 128:
        raise ValueError("function and specification exceed 128 syntax nodes")
    # Reusing a local many times can expand a small AST exponentially.
    sizes = dict.fromkeys(names, 1)

    def expanded_size(expr):
        size = sum(sizes.get(n.id, 1) if isinstance(n, ast.Name) else 1 for n in ast.walk(expr))
        if size > 384:
            raise ValueError("expanded expression exceeds the verification limit")
        return size

    variables = names.copy()
    locals_ = []
    bindings = []
    for item in function.body[:-1]:
        if (not isinstance(item, ast.Assign) or len(item.targets) != 1
                or not isinstance(item.targets[0], ast.Name) or item.targets[0].id in variables):
            raise ValueError("expected one fresh name per integer assignment")
        value = _expression(item.value, variables)
        sizes[item.targets[0].id] = expanded_size(item.value)
        locals_.append(value)
        bindings.append(f"let v{len(variables)} : Int := {value.lean}")
        variables.append(item.targets[0].id)
    expanded_size(function.body[-1].value)
    implementation = _expression(function.body[-1].value, variables)

    def run(inputs):
        for local in locals_:
            inputs += (local.evaluate(inputs),)
        return implementation.evaluate(inputs)

    spec = _expression(specification.body, names)
    arguments = " ".join(f"v{i}" for i in range(len(names)))
    binder = f"({arguments} : Int)"
    body = "\n  ".join([*bindings, implementation.lean])
    code = (f"import Mathlib.Tactic.Ring\n\ndef pilotImplementation {binder} : Int :=\n  {body}\n"
            f"def pilotSpecification {binder} : Int := {spec.lean}\n")
    inputs = itertools.product((0, 1, -1, 2, -2), repeat=len(names))
    witness = next((xs for xs in inputs if run(xs) != spec.evaluate(xs)), None)
    if witness:
        concrete = " ".join(f"({x} : Int)" for x in witness)
        code += (f"theorem pilotCounterexample : pilotImplementation {concrete} ≠ "
                 f"pilotSpecification {concrete} := by decide\n")
    else:
        code += (f"theorem pilotContract {binder} : pilotImplementation {arguments} = "
                 f"pilotSpecification {arguments} := by\n  unfold pilotImplementation pilotSpecification\n"
                 "  ring\n")
    checked, log = _check(code)
    result = {"ok": checked and witness is None, "function": function.name,
              "spec_sha256": hashlib.sha256(expected.encode()).hexdigest(), "spec": expected,
              "assumptions": ["All arguments are mathematical integers", "Resource limits and exceptions are excluded"],
              "bindings": {name: f"v{i}" for i, name in enumerate(variables)},
              "status": "unverified", "lean": code, "source_sha256": hashlib.sha256(source.encode()).hexdigest()}
    if not checked:
        result["diagnostics"] = log[-1500:]
    elif witness:
        result.update(status="counterexample", inputs=dict(zip(names, witness, strict=True)),
                      actual=run(witness), expected=spec.evaluate(witness))
    else:
        result["status"] = "verified translation"
    return result
