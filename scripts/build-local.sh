#!/usr/bin/env bash
# Build the two sibling checkouts without contacting a model or publishing.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd -P)
web=${PROVER_WEB_DIR:-"$root/../lean-prover-org-web"}
if [[ ${1:-} == --help || ${1:-} == -h ]]; then
    echo "Usage: ./scripts/build-local.sh [--setup] [--offline] [uv build options]"
    echo "Use --setup to prepare Python, npm and Lake dependencies. It can download packages."
    echo "Set PROVER_WEB_DIR to use a different web checkout."
    exit 0
fi
[[ -f "$web/scripts/check-docs.py" ]] || { echo "Set PROVER_WEB_DIR to the lean-prover-org-web checkout." >&2; exit 1; }
web=$(cd "$web" && pwd -P)
cd "$root"
export ASTRO_TELEMETRY_DISABLED=1
export PATH="$root/.venv/bin:$PATH"
missing=0
for tool in uv lake node npm; do
    if ! command -v "$tool" >/dev/null; then
        echo "Missing $tool. See README.md." >&2
        missing=1
    fi
done
if (( missing )); then exit 1; fi
node -e 'if (Number(process.versions.node.split(".")[0]) < 20) { console.error("Use Node 20 or newer."); process.exit(1) }'
offline=false
for arg in "$@"; do
    if [[ "$arg" == --offline ]]; then
        offline=true
        export UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never npm_config_offline=true GIT_ALLOW_PROTOCOL=file
        if command -v elan >/dev/null; then
            elan run "$(cat lean/lean-toolchain)" lake --version >/dev/null
        fi
    fi
done
if [[ ${1:-} == --setup ]]; then
    shift
    if [[ ! -x .venv/bin/python ]]; then uv venv --python '>=3.11' .venv; fi
    options=()
    if "$offline" && .venv/bin/python -c 'import setuptools' >/dev/null 2>&1; then
        options+=(--no-build-isolation)
        if [[ ! -w "$(uv cache dir)" ]]; then options+=(--no-cache); fi
    fi
    uv pip install --python .venv/bin/python "${options[@]}" -e '.[all]'
    for dir in clients/typescript "$web"; do
        if [[ ! -d "$dir/node_modules" ]]; then
            (cd "$dir" && npm ci --ignore-scripts --no-audit --no-fund)
        fi
    done
    if ! "$offline"; then (cd lean && lake exe cache get); fi
fi
if ! command -v python >/dev/null || ! command -v ruff >/dev/null || \
        [[ ! -x "$web/node_modules/.bin/astro" || ! -x clients/typescript/node_modules/.bin/tsc ]]; then
    echo "Missing development dependencies. Run ./scripts/build-local.sh --setup first." >&2
    exit 1
fi
exec python scripts/build_local.py "$web" "$@"
