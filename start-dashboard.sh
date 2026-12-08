#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILDS_DIR="${LARP_QA_BUILDS_DIR:-$REPO_ROOT/qa-data/builds}"
RUNS_DIR="${LARP_QA_RUNS_DIR:-$REPO_ROOT/qa-data/runs}"
FIXTURES_DIR="${LARP_QA_FIXTURES_DIR:-$REPO_ROOT/qa-data/fixtures}"
COPILOT_DIR="${LARP_QA_COPILOT_DIR:-$REPO_ROOT/qa-data/copilot}"
PORT="${LARP_QA_PORT:-${1:-8765}}"

export PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONDONTWRITEBYTECODE=1

PY_BIN="$(command -v python3 || command -v python || true)"
if [[ -z "$PY_BIN" ]]; then
  echo "error: python3/python not found on PATH; install Python 3.11+ first." >&2
  exit 1
fi

echo "Starting LARP QA Command Center on http://127.0.0.1:$PORT"
echo "  BuildsDir:   $BUILDS_DIR"
echo "  RunsDir:     $RUNS_DIR"
echo "  FixturesDir: $FIXTURES_DIR"
echo "  CopilotDir:  $COPILOT_DIR"
exec "$PY_BIN" -B -m larp_qa.cli dashboard \
  --builds-dir "$BUILDS_DIR" \
  --runs-dir "$RUNS_DIR" \
  --fixtures-dir "$FIXTURES_DIR" \
  --copilot-dir "$COPILOT_DIR" \
  --port "$PORT"
