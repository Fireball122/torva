#!/usr/bin/env bash
# Build the Torva UI into server/static.
# Default: modern ES2020 assets served directly to the Echo Show 5 WebView.
# Legacy Chrome 74 transpilation remains available with TORVA_UI_LEGACY=1.
set -euo pipefail

PROJECT_DIR="${TORVA_PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
SRC="${PROJECT_DIR}/ui-src"
OUT="${PROJECT_DIR}/server/static"
BUILD_DIR="${PROJECT_DIR}/.ui-build"
ESBUILD="${BUILD_DIR}/node_modules/.bin/esbuild"

mkdir -p "${OUT}"
if [ "${TORVA_UI_LEGACY:-0}" = "1" ]; then
  mkdir -p "${BUILD_DIR}"
  if [ ! -x "${ESBUILD}" ]; then
    npm install --prefix "${BUILD_DIR}" --silent --no-audit --no-fund esbuild@0.24.0
  fi
  for name in eyes.js cards.js player.js theme.js app.js demo-data.js demo.js; do
    "${ESBUILD}" "${SRC}/${name}" --target=chrome74 --log-level=warning --outfile="${OUT}/${name}"
  done
else
  # ui-src is clean ES2020; ship it untranspiled for the Echo Show 5 WebView 146.
  for name in eyes.js cards.js player.js theme.js app.js demo-data.js demo.js compat.js; do
    cp "${SRC}/${name}" "${OUT}/${name}"
  done
fi

python3 "${PROJECT_DIR}/scripts/build_ui_legacy.py"
