#!/usr/bin/env bash
# Build the Torva display app (com.torva.checkers) and the phone app.
#
#   scripts/build_apk.sh             build both into dist/
#   scripts/build_apk.sh --publish   also offer the display app to the displays, which then update themselves
set -euo pipefail

PUBLISH=0
case "${1:-}" in
  "") ;;
  --publish) PUBLISH=1 ;;
  *) echo "unknown option: $1" >&2; exit 2 ;;
esac

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ANDROID_HOME="${ANDROID_HOME:-$HOME/android-sdk}"
export ANDROID_HOME ANDROID_SDK_ROOT="${ANDROID_SDK_ROOT:-$ANDROID_HOME}"

GRADLE_BIN="${GRADLE_BIN:-$(ls -d "$HOME"/.gradle/wrapper/dists/gradle-8.10.2-bin/*/gradle-8.10.2/bin/gradle 2>/dev/null | head -1)}"
if [ -z "${GRADLE_BIN}" ]; then
  echo "Gradle 8.10.2 not found; install it or set GRADLE_BIN" >&2
  exit 1
fi

cd "${PROJECT_DIR}/android-launcher"
# nice: a build must never slow down the voice pipeline running on this machine.
nice -n 19 "${GRADLE_BIN}" --no-daemon testDebugUnitTest assembleDebug
mkdir -p "${PROJECT_DIR}/dist"
cp app/build/outputs/apk/debug/app-debug.apk "${PROJECT_DIR}/dist/torva.apk"
cp phone/build/outputs/apk/debug/phone-debug.apk "${PROJECT_DIR}/dist/torva-phone.apk"
ls -la "${PROJECT_DIR}/dist/torva.apk" "${PROJECT_DIR}/dist/torva-phone.apk"

if [ "${PUBLISH}" = 1 ]; then
  RELEASE="${PROJECT_DIR}/apps"
  mkdir -p "${RELEASE}"
  python3 - app/build/outputs/apk/debug/output-metadata.json "${PROJECT_DIR}/dist/torva.apk" "${RELEASE}" <<'PY'
import hashlib, json, os, shutil, sys
from pathlib import Path

built = json.loads(Path(sys.argv[1]).read_text())["elements"][0]
apk, release = Path(sys.argv[2]), Path(sys.argv[3])
meta = {
    "version_code": built["versionCode"],
    "version_name": built["versionName"],
    "sha256": hashlib.sha256(apk.read_bytes()).hexdigest(),
    "size": apk.stat().st_size,
}
# The apk first: until the json follows, the server sees a size that does not fit and offers nothing.
shutil.copyfile(apk, release / "torva.apk.new")
os.replace(release / "torva.apk.new", release / "torva.apk")
(release / "torva.json.new").write_text(json.dumps(meta, indent=2) + "\n")
os.replace(release / "torva.json.new", release / "torva.json")
print(f"published {meta['version_name']} ({meta['version_code']})")
PY
fi
