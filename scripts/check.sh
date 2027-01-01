#!/usr/bin/env bash
# The checks to run before a commit. Needs `pip install -r server/requirements.txt ruff` and Node.
#   scripts/check.sh            lint, eye motion, secrets, tests
#   scripts/check.sh --lint     without the tests
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

PY="${PYTHON:-python3}"
echo "== ruff"
"$PY" -m ruff check server scripts

echo "== eye motion"
node scripts/eye_motion_check.mjs

echo "== secrets and private addresses"
"$PY" scripts/scan_secrets.py

if [ "${1:-}" = "--lint" ]; then
  exit 0
fi

echo "== tests"
"$PY" -m pytest -q
