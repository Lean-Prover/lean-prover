#!/usr/bin/env bash
# Build both sibling checkouts. Requires an editable install and npm dependencies.
set -euo pipefail
cd "$(dirname "$0")/.."
root=$PWD
web=${PROVER_WEB_DIR:-"$root/../lean-prover-web"}
export ASTRO_TELEMETRY_DISABLED=1
if [[ -x "$root/.venv/bin/prover" ]]; then
    export PATH="$root/.venv/bin:$PATH"
fi
for tool in uv python prover lake node npm ruff; do
    command -v "$tool" >/dev/null || { echo "Missing $tool. See the local build instructions in README.md." >&2; exit 1; }
done
if [[ ! -x "$web/node_modules/.bin/astro" || ! -x clients/typescript/node_modules/.bin/tsc ]]; then
    echo "Install npm dependencies in clients/typescript and the web repo first." >&2
    exit 1
fi
ruff check agent tests benchmark clients
(cd lean && lake build Prover ProverSupport)
uv build --wheel "$@"
node --test editors/vscode/extension.test.js
(cd clients/typescript && npm run build && npm test)
(
    cd "$web"
    npm run check:tools -- "$(command -v prover)"
    npm test
    npm run check
    npm run build
    python scripts/check-docs.py
)
printf 'Local builds complete.\nPython: %s/dist\nTypeScript: %s/clients/typescript/dist\nSite: %s/dist\n' "$root" "$root" "$web"
