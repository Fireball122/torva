#!/usr/bin/env bash
# Puts Torva on an Android display over the network with adb.
#
#   scripts/display.sh 192.168.1.60              only look: is adb allowed, are there accounts, who owns the device
#   scripts/display.sh 192.168.1.60 --install    install or update the app and open it
#   scripts/display.sh 192.168.1.60 --kiosk      the same, and make Torva the device owner: nobody can swipe out of it,
#                                                updates install silently, "restart the display" works
#   scripts/display.sh 192.168.1.60 --release    give the device back (Torva becomes an ordinary app again)
#
# With Docker:  docker compose run --rm torva scripts/display.sh 192.168.1.60 --install
# Turn on "USB debugging" and "ADB over network" in the Developer options of the display first.
# Android only accepts an owner while the device has no accounts. TORVA_APK picks another app file.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

die() { echo "$*" >&2; exit 1; }
[ -n "${1:-}" ] && [ "${1#-}" = "$1" ] || die "usage: scripts/display.sh <address of the display> [--install | --kiosk | --release]"
DISPLAY_ADB="$1"
case "$DISPLAY_ADB" in *:*) ;; *) DISPLAY_ADB="$DISPLAY_ADB:5555" ;; esac
APK="${TORVA_APK:-apps/torva.apk}"
PKG=com.torva.checkers
OWNER="${PKG}/.TorvaAdminReceiver"
ADB="${ADB:-$(command -v adb || echo "$HOME/android-sdk/platform-tools/adb")}"
[ -x "$ADB" ] || die "adb not found. Install Android platform-tools, or use the Docker command at the top of this file."
mkdir -p "$HOME" # adb keeps its key there, so the display asks only once
on_display() { "$ADB" -s "$DISPLAY_ADB" shell "$@" </dev/null; }

state() { "$ADB" devices | awk -v d="$DISPLAY_ADB" '$1 == d { print $2 }'; }
"$ADB" connect "$DISPLAY_ADB"
for _ in $(seq 1 30); do
  [ "$(state)" = unauthorized ] || break
  [ -n "${ASKED:-}" ] || { ASKED=1; echo "Look at the display and allow debugging (tick \"Always allow\")."; }
  sleep 2
done
[ "$(state)" = device ] || die "The display is not reachable (adb says '$(state)'). Is ADB over network on, and is the address right?"

echo "device:   $(on_display getprop ro.product.model | tr -d '\r'), Android $(on_display getprop ro.build.version.release | tr -d '\r')"
# "dpm list-owners" only exists from Android 12 on.
owner() {
  on_display dumpsys device_policy | tr -d '\r' | awk '
    /Device Owner:/ { inside = 1 }
    inside && /package=/ { sub(/.*package=/, ""); print $1; exit }'
}
OWNERS="$(owner)"
echo "owner:    ${OWNERS:-nobody}"
# Names of accounts are personal: only their number is shown.
ACCOUNTS="$(on_display dumpsys account | tr -d '\r' | awk '/Account \{name=/ { n++ } END { print n + 0 }')"
echo "accounts: ${ACCOUNTS}"

install() {
  [ -f "$APK" ] || die "no such file: $APK"
  case "$OWNERS" in *"$PKG"*) on_display am task lock stop ;; esac
  "$ADB" -s "$DISPLAY_ADB" install -r -g "$APK"
}
open() {
  on_display am start -n "${PKG}/.MainActivity"
  on_display dumpsys package "$PKG" | grep -m1 versionName
}

case "${2:-}" in
  "") ;;
  --install) install; open ;;
  --kiosk)
    case "$OWNERS" in *"$PKG"*) echo "Torva already owns this device" ;; *)
      [ "$ACCOUNTS" = 0 ] || die "remove the accounts first (Settings, Accounts); Android refuses an owner while there are any" ;;
    esac
    install
    case "$OWNERS" in *"$PKG"*) ;; *) on_display dpm set-device-owner "$OWNER" ;; esac
    open
    ;;
  --release)
    on_display am broadcast -a "${PKG}.RELEASE_OWNER" -n "${PKG}/.ReleaseReceiver"
    sleep 2
    echo "owner:    $(owner)"
    ;;
  *) die "unknown option: $2" ;;
esac
