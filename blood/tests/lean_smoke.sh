#!/usr/bin/env bash
# Exercise real tools in an isolated project. No provider or Mathlib is required.
set -euo pipefail
cd "$(dirname "$0")/.."
prover="$PWD/target/prover"
export PROVER_ROOT="$(cd .. && pwd -P)"
export PROVER_NO_MODEL=1 PROVER_OFFLINE=1 PROVER_NO_SESSIONS=1 PROVER_CORPUS_GROW=0
unset PROVER_LEAN_DIR PROVER_PROJECT_CONFIG PROVER_LEAN_SERVER
for tool in lean lake python3; do
    if ! command -v "$tool" >/dev/null; then
        echo "Install $tool and the toolchain in $PROVER_ROOT/lean/lean-toolchain to run this test." >&2
        exit 2
    fi
done
sandbox=$(mktemp -d)
trap 'rm -rf -- "$sandbox"' EXIT
export PROVER_CONFIG_DIR="$sandbox/config"
cd "$sandbox"
"$prover" init --demo
cd prover-demo
pin=$(cat lean-toolchain)
version=$(lean --version)
if [[ "$version" != *"version ${pin##*:v},"* && "$version" != *"version ${pin##*:v} "* ]]; then
    printf 'Expected %s, found %s\n' "$pin" "$version" >&2
    exit 2
fi
lake build
cat >first.json <<'JSON'
{"command":"scan","file":"Demo/First.lean","tries":[[0,["exact False","exact Nat.zero_add n"]]]}
JSON
printf '%s\n' '{"command":"scan","file":"Ready.lean"}' >second.json
printf '%s\t%s\n' "$PWD/first.json" "$PWD/a.json" "$PWD/second.json" "$PWD/b.json" \
    "$PWD/first.json" "$PWD/c.json" |
    lake env lean --run "$PROVER_ROOT/agent/leantools/ProverTool.lean" --serve >server.log
test "$(grep -cx answered server.log)" -eq 3
python3 - <<'PY'
import json
from pathlib import Path

for name in ["a", "b", "c"]:
    scan = json.loads(Path(f"{name}.json").read_text())
    assert "error" not in scan, scan
    assert not any(m.get("severity") == "error" for m in scan["messages"]), scan
    if name == "b":
        assert not scan["sorries"], scan
    else:
        (gap,) = scan["sorries"]
        assert [(t["tactic"], t["ok"]) for t in gap["attempts"]] == [
            ("exact False", False), ("exact Nat.zero_add n", True)
        ], scan
PY
"$prover" connect mcp --check-file Ready.lean --offline
"$prover" check Ready.lean
if "$prover" check Demo/First.lean >first-check.log; then
    echo 'Unexpectedly accepted an unfinished theorem' >&2
    exit 1
fi
grep -q sorry first-check.log
for mode in 0 1; do
    PROVER_LEAN_SERVER=$mode "$prover" fill Demo/First.lean --no-model --dry-run --json >"fill-$mode.json"
    cmp Spec/First.lean Demo/First.lean
done
python3 - <<'PY'
import json
from pathlib import Path

for mode in [0, 1]:
    result = json.loads(Path(f"fill-{mode}.json").read_text())
    assert result["ok"] and result["whole_file_verified"], result
    assert result["check"]["replayed"], result
    assert [g["status"] for g in result["gaps"]] == ["filled"], result
    assert "sorry" not in result["text"], result
PY
"$prover" project Demo --plan
test ! -e prover-project.json
"$prover" project Demo --fill --offline --no-model
"$prover" review --project prover-project.json --dependents
cmp Spec/First.lean Demo/First.lean
cmp Spec/Second.lean Demo/Second.lean
"$prover" review --project prover-project.json --dependents --apply
lake build
"$prover" check Demo/First.lean --against Spec/First.lean
"$prover" check Demo/Second.lean --against Spec/Second.lean
"$prover" steps Demo/First.lean
"$prover" status
if "$prover" check Ready.lean --against Spec/First.lean >wrong-spec.log; then
    echo 'Unexpectedly accepted a different specification' >&2
    exit 1
fi
grep -q missing wrong-spec.log
