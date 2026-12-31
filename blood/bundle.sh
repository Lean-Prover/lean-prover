#!/usr/bin/env bash
# Package a fixed resource list. Never include local projects, traces or Lake caches.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p target
target="${PROVER_DIST_DIR:-$PWD/target}"
mkdir -p "$target"
target=$(cd "$target" && pwd -P)
sdk="${BLOOD_SDK:-$(dirname "$(readlink -f "$(command -v "${BLOOD:-blood}")")")}"
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
place_file() {
    mkdir -p "$(dirname "$3")"
    install -m "$1" "$2" "$3"
}
pack_release() {
    if [[ $(uname -s) == Darwin ]]; then
        COPYFILE_DISABLE=1 tar -czf "$scratch/$1.tar.gz" -C "$scratch" "$1"
    else
        tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -C "$scratch" -czf "$scratch/$1.tar.gz" "$1"
    fi
}
name="lean-prover-blood-$(uname -s)-$(uname -m)"
dest="$scratch/$name"
place_file 755 "${PROVER_BINARY:-$PWD/target/prover}" "$dest/bin/prover"
place_file 644 README.md "$dest/blood/README.md"
place_file 644 extension_host.py "$dest/blood/extension_host.py"
place_file 644 templates.json "$dest/blood/templates.json"
for notice in LICENSE UNICODE-LICENSE.txt THIRD-PARTY-NOTICES.md; do
    place_file 644 "$sdk/$notice" "$dest/notices/blood/$notice"
done
cd ..
license=LICENSE
if [[ ! -f "$license" ]]; then license=notices/Lean-Prover-LICENSE; fi
place_file 644 "$license" "$dest/notices/Lean-Prover-LICENSE"
for file in agent/proofkit/*.py agent/proofkit/verification-report.schema.json; do
    place_file 644 "$file" "$dest/$file"
done
place_file 755 benchmark/finetune_lora.sh "$dest/benchmark/finetune_lora.sh"
for file in README.md agent/leantools/ProverTool.lean \
    agent/{__init__,paths,provider_config,types,version}.py \
    agent/extensions/{__init__,api,loader,runtime}.py data/examples/extensions/hello_tool.py \
    lean/{lakefile.toml,lake-manifest.json,lean-toolchain} \
    lean/src/{Prover.lean,Physics/Dimension.lean,ProverSupport/ProverSupport.lean} \
    benchmark/{sets/core.toml,projects/batteries.json,problems.json,physics.json,physics_hard.json,trivial.json} \
    benchmark/{formalqual,formalqual_test,minif2f_test,minif2f_valid,putnam}.json; do
    place_file 644 "$file" "$dest/$file"
done
sed -nE 's/^\{ id = "([[:alnum:]_]+)", revision = [0-9]+ \},?$/\1/p' benchmark/sets/core.toml > "$scratch/pins"
if [[ ! -s "$scratch/pins" ]] || (( $(wc -l < "$scratch/pins") != $(grep -c '{' benchmark/sets/core.toml) )); then
    echo "Cannot package all frozen benchmark pins" >&2
    exit 1
fi
while IFS= read -r id; do
    place_file 644 "benchmark/problems/$id.toml" "$dest/benchmark/problems/$id.toml"
done < "$scratch/pins"

# A relocatable bundle must work with neither a configured checkout nor Lean.
(
    unset PROVER_ROOT PROVER_LEAN_DIR PROVER_CONFIG_DIR PROVER_PROVIDERS_PATH PROVER_SESSIONS_DIR
    export PROVER_NO_MODEL=1 PROVER_OFFLINE=1 HOME="$scratch/home"
    mkdir -p "$HOME"
    cd "$HOME"
    "$dest/bin/prover" init --demo >/dev/null
    "$dest/bin/prover" init --dir pinned >/dev/null
    "$dest/bin/prover" project prover-demo/Demo --plan >/dev/null
    "$dest/bin/prover" call problems '{"difficulty":"easy"}' >/dev/null
    "$dest/bin/prover" connect mcp --test --offline >/dev/null
    "$dest/bin/prover" connect acp --test --offline >/dev/null
    if command -v python3 >/dev/null; then
        printf '/hello\n/quit\n' | "$dest/bin/prover" tui --offline --no-model \
            --extensions "$dest/data/examples/extensions/hello_tool.py" >hello.txt 2>hello.log
        grep -q "Hello from the hello-tool extension!" hello.txt
        grep -q "hello-tool saw session_end" hello.log
    fi
    test -x "$dest/benchmark/finetune_lora.sh"
    test -f "pinned/src/Prover.lean"
)
(
    cd "$dest"
    export LC_ALL=C
    version=$(bin/prover version)
    printf 'lean-prover-blood %s\n' "${version#lean-prover }"
    if [[ $(uname -s) == Darwin ]]; then
        # All paths here come from the fixed file list above.
        find . -type f | sed 's|^\./||' | sort | tr '\n' '\0' | xargs -0 /usr/bin/shasum -a 256
    else
        find . -type f -printf '%P\0' | sort -z | xargs -0 sha256sum --
    fi
) > "$scratch/BLOOD-RELEASE"
mv -- "$scratch/BLOOD-RELEASE" "$dest/BLOOD-RELEASE"
"$dest/bin/prover" update --offline --check --from "$dest"
pack_release "$name"
mv -- "$scratch/$name.tar.gz" "$target/$name.tar.gz"
printf 'Built %s\n' "$target/$name.tar.gz"

# Build the standalone source kit from exactly the same resources. The
# executable and its integrity manifest apply only to the binary release.
source_name="lean-prover-blood-source"
source_root="$scratch/$source_name"
mkdir -p "$source_root/blood/tests"
tar -C "$dest" --exclude='./bin' --exclude='./BLOOD-RELEASE' -cf - . |
    tar -C "$source_root" -xf -
install -m644 blood/*.blood blood/.gitignore blood/Makefile "$source_root/blood/"
install -m755 blood/bundle.sh "$source_root/blood/"
install -m644 blood/tests/*.py blood/tests/*.mjs blood/tests/*.blood.in "$source_root/blood/tests/"
install -m755 blood/tests/toolchain.py blood/tests/*.sh "$source_root/blood/tests/"
cat > "$source_root/BUILD.md" <<'GUIDE'
# Building Lean Prover in Blood

Start in this directory with Blood 0.0.25, Clang and GNU Make on your path.

```sh
make -C blood
blood/target/prover version
blood/target/prover connect mcp --offline --test
make -C blood test
make -C blood sdk-test
```

The process tests need Python 3.11 or newer. The SDK test builds a separate Blood package that imports the public API. Use `make -C blood lean-test` with the matching Lean and Lake installation to verify the demo. The native core runs without Python.

See the [Blood guide](blood/README.md) for usage and configuration. This archive includes the resources, Lean helper, optional Python extension host, and tests for building the native package independently. Run `compat-test`, `mathlib-test`, `client-test` and `verify-19` from the full repository. The Mathlib comparison also needs local Mathlib sources.
GUIDE
test ! -e "$source_root/bin"
test ! -e "$source_root/BLOOD-RELEASE"
pack_release "$source_name"
mv -- "$scratch/$source_name.tar.gz" "$target/$source_name.tar.gz"
printf 'Built %s\n' "$target/$source_name.tar.gz"
