#!/usr/bin/env bash
# Point git at the tracked .githooks directory. Safe to run repeatedly.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

current="$(git config --local --get core.hooksPath || true)"
if [ "$current" = ".githooks" ]; then
  echo "core.hooksPath already .githooks (no change)"
else
  git config --local core.hooksPath .githooks
  echo "set core.hooksPath=.githooks (was: ${current:-unset})"
fi
chmod +x .githooks/pre-commit 2>/dev/null || echo "note: could not chmod .githooks/pre-commit"
git update-index --chmod=+x .githooks/pre-commit 2>/dev/null || echo "note: pre-commit not yet tracked; mode set on first git add"
echo "pre-commit hook active: scripts/scan_secrets.py --staged"
