#!/usr/bin/env bash
# Keep the Echo on its access point. With several access points under one name, its Android keeps switching to a
# slightly stronger one, every switch fails, and Torva is offline for five seconds up to three times a minute.
#
#   scripts/display_wifi.sh <ip>            only look: is the fix in place, how often did the link drop since the last start
#   scripts/display_wifi.sh <ip> --apply    add the fix (one file in /vendor/overlay) and restart the Echo
#   scripts/display_wifi.sh <ip> --undo     remove that file and restart the Echo
#
# --apply and --undo need "Rooted debugging" (Settings, System, Developer options); turn it off again afterwards.
# A new system image removes the file: run --apply again. <ip> is the address of the display.
set -euo pipefail

[ $# -ge 1 ] || { echo "usage: scripts/display_wifi.sh <ip of the display> [--apply | --undo]" >&2; exit 2; }
ECHO="$1:5555"
ANDROID_HOME="${ANDROID_HOME:-$HOME/android-sdk}"
ADB="${ADB:-$ANDROID_HOME/platform-tools/adb}"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/android-launcher/wifi-overlay"
FILE=/vendor/overlay/TorvaWifiStay.apk
SETTING=com.android.wifi.resources:bool/config_wifi_framework_enable_associated_network_selection
die() { echo "$*" >&2; exit 1; }
sh_echo() { "$ADB" -s "$ECHO" shell "$@" </dev/null; }

connect() {
  "$ADB" connect "$ECHO" >/dev/null
  [ "$("$ADB" devices | awk -v d="$ECHO" '$1 == d { print $2 }')" = device ]
}

look() {
  echo "leave a working access point for a stronger one: $(sh_echo cmd overlay lookup com.android.wifi.resources "$SETTING" | tr -d '\r')"
  echo "failed switches in the log: $(sh_echo "logcat -d | grep -c 'CTRL-EVENT-DISCONNECTED.*locally_generated=1'; true" | tr -d '\r')"
}

root() {
  "$ADB" -s "$ECHO" root </dev/null || die "root failed"
  sleep 4
  connect || die "the Echo did not come back after switching to root"
  [ "$(sh_echo id -u | tr -d '\r')" = 0 ] || die "no root: turn on \"Rooted debugging\" in the Developer options of the Echo"
}

restart() {
  sh_echo "sync; mount -o ro,remount /" || echo "still writable until the restart, which is next"
  "$ADB" -s "$ECHO" reboot </dev/null
  "$ADB" disconnect "$ECHO" >/dev/null
  echo "restarting the Echo"
  for _ in $(seq 1 40); do
    sleep 5
    if connect && [ "$(sh_echo getprop sys.boot_completed | tr -d '\r')" = 1 ]; then
      look
      return
    fi
  done
  die "the Echo did not come back within 200 seconds"
}

build() { # the overlay holds no code: a manifest and one value
  local tools
  tools="$(ls -d "$ANDROID_HOME"/build-tools/* | sort -V | tail -1)"
  "$tools/aapt2" compile --dir "$SRC/res" -o "$1/res.zip"
  "$tools/aapt2" link --manifest "$SRC/AndroidManifest.xml" -I "$ANDROID_HOME/platforms/android-34/android.jar" \
    --min-sdk-version 30 --target-sdk-version 30 -o "$1/plain.apk" "$1/res.zip"
  "$tools/zipalign" -f 4 "$1/plain.apk" "$1/TorvaWifiStay.apk"
  "$tools/apksigner" sign --ks "$HOME/.android/debug.keystore" --ks-pass pass:android "$1/TorvaWifiStay.apk"
}

connect || die "the Echo is not connected over adb"
case "${2:-}" in
  "") look ;;
  --apply)
    WORK="$(mktemp -d)"
    trap 'rm -r "$WORK"' EXIT
    build "$WORK"
    root
    "$ADB" -s "$ECHO" push "$WORK/TorvaWifiStay.apk" /data/local/tmp/TorvaWifiStay.apk </dev/null >/dev/null
    # Android checks the file before it goes near the system folder.
    sh_echo "cd /data/local/tmp && idmap2 create --target-apk-path /apex/com.android.wifi/priv-app/ServiceWifiResources/ServiceWifiResources.apk \
      --overlay-apk-path TorvaWifiStay.apk --idmap-path check.idmap --policy vendor --policy public && rm check.idmap" \
      || die "Android rejects the overlay; nothing was changed"
    sh_echo "mount -o rw,remount / && cp /data/local/tmp/TorvaWifiStay.apk $FILE && chown root:root $FILE && chmod 644 $FILE \
      && chcon u:object_r:vendor_overlay_file:s0 $FILE && rm /data/local/tmp/TorvaWifiStay.apk && ls -lZ $FILE" \
      || die "could not write $FILE"
    restart
    ;;
  --undo)
    root
    sh_echo "mount -o rw,remount / && rm $FILE" || die "could not remove $FILE"
    restart
    ;;
  *) die "unknown option: $2" ;;
esac
