#!/usr/bin/env bash
# Wait for retry2 bench, merge into report.json, log results.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${1:-$(cd "$SCRIPT_DIR/.." && pwd)}"
cd "$REPO"
if [ ! -f report-retry2.json ]; then
  while pgrep -f "prover bench --problems benchmark/retry2.json" >/dev/null; do sleep 30; done
fi
if [ -f report-retry2.json ]; then
  if [ -f .venv/bin/activate ]; then
    # shellcheck disable=SC1091
    source .venv/bin/activate
  fi
  python3 benchmark/merge_reports.py report-retry2.json report.json > merge-results2.log 2>&1
  echo "merged." >> merge-results2.log
else
  echo "report-retry2.json not found" >> merge-results2.log
  exit 1
fi
