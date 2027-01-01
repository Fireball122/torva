"""What the display apps report about themselves, and the commands they take back.

An app from version 1.8 on sends a `device_status` frame when it connects and every minute after. Until one arrives the
app is an older one that ignores these commands, so nobody may be told that one was carried out.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from server.config import PROJECT_ROOT
from server.ui_bus import CURRENT_DEVICE

logger = logging.getLogger("torva.devices")

FIRST_VERSION = "1.8"
RELEASE_DIR = PROJECT_ROOT / "apps"  # torva.apk and torva.json, written by scripts/build_apk.sh --publish
ALARM_MARGIN_S = 5 * 60  # the app keeps the same distance (DeviceRules.kt)
_CLOCK_SKEW_WARN_S = 30.0
_TEXT_MAX = 80
_CRASH_MAX = 2000
_KEYS = (
    "app_version", "app_code", "owner", "kiosk_locked", "webview", "model", "android", "sdk", "display", "ip",
    "wifi_ssid", "wifi_rssi", "wifi_mhz", "wifi_mbps", "mem_avail_mb", "mem_total_mb", "storage_free_mb",
    "volume_percent", "muted", "battery_percent", "ac_powered", "uptime_seconds",
)
# /health answers anybody who asks, so the network name, address and the like stay out of it.
_PUBLIC = ("app_version", "app_code", "owner", "kiosk_locked", "android", "wifi_rssi", "wifi_mhz", "uptime_seconds", "clock_skew_s")

Sender = Callable[[dict[str, Any], str], Awaitable[None]]


class Devices:
    def __init__(self) -> None:
        self._send: Sender | None = None
        self._online: Callable[[], list[str]] = list
        self._drops: Callable[[str], int] = lambda _device_id: 0
        self._timers: Any = None
        self._info: dict[str, dict[str, Any]] = {}

    def attach(
        self, sender: Sender, online: Callable[[], list[str]], drops: Callable[[str], int], timers: Any
    ) -> None:
        self._send, self._online, self._drops, self._timers = sender, online, drops, timers
        self._info.clear()

    def report(self, device_id: str, info: Any) -> None:
        if not isinstance(info, dict):
            return
        clean: dict[str, Any] = {}
        for key in _KEYS:
            value = info.get(key)
            if isinstance(value, str):
                clean[key] = value[:_TEXT_MAX]
            elif isinstance(value, (bool, int, float)):
                clean[key] = value
        clock = info.get("clock")
        if isinstance(clock, (int, float)) and not isinstance(clock, bool):
            clean["clock_skew_s"] = round(clock - time.time(), 1)
        before = self._info.get(device_id) or {}
        self._info[device_id] = clean
        if before.get("app_version") != clean.get("app_version"):
            logger.info("%s runs app %s", device_id, clean.get("app_version"))
        skew = abs(clean.get("clock_skew_s", 0.0))
        if skew > _CLOCK_SKEW_WARN_S >= abs(before.get("clock_skew_s", 0.0)):
            logger.warning("the clock of %s is %.0f seconds off: alarms it rings by itself will be too", device_id, skew)
        if crash := info.get("last_crash"):
            logger.warning("the app on %s crashed: %s", device_id, str(crash)[:_CRASH_MAX])

    def forget(self, device_id: str) -> None:
        self._info.pop(device_id, None)

    def online(self) -> list[str]:
        """Connected displays; phones have no kiosk to control."""
        return sorted(d for d in self._online() if not d.startswith("phone-"))

    def info(self, device_id: str) -> dict[str, Any] | None:
        return self._info.get(device_id)

    def target(self) -> str | None:
        """The display that was asked, or the only one there is; None when there is none or too many."""
        online = self.online()
        asked = CURRENT_DEVICE.get()
        if isinstance(asked, str) and asked in online:
            return asked
        return online[0] if len(online) == 1 else None

    def drops(self, device_id: str) -> int:
        """How often it had to reconnect in the last hour."""
        return self._drops(device_id)

    def alarm_close(self) -> bool:
        """An alarm rings, or something is due before a restarted display is back. A timer that has already gone off
        does not count: it stays "ringing" for minutes after its chime."""
        if self._timers is None:
            return False
        if self._timers.ringing("alarm") is not None:
            return True
        return any(t["remaining_seconds"] <= ALARM_MARGIN_S and not t.get("paused") for t in self._timers.list_active())

    async def send(self, device_id: str, action: dict[str, Any]) -> bool:
        if self._send is None:
            return False
        await self._send({"type": "device_action", "action": action}, device_id)
        return True

    def public(self) -> dict[str, dict[str, Any]]:
        return {d: {k: i[k] for k in _PUBLIC if k in i} for d in self.online() if (i := self._info.get(d)) is not None}


DEVICES = Devices()


def published_app(directory: Path | None = None) -> dict[str, Any] | None:
    """The app version `scripts/build_apk.sh --publish` left for the displays; None when there is none or it is broken."""
    base = directory or RELEASE_DIR
    try:
        meta = json.loads((base / "torva.json").read_text(encoding="utf-8"))
        release = {
            "version_code": int(meta["version_code"]),
            "version_name": str(meta["version_name"]),
            "sha256": str(meta["sha256"]),
            "size": int(meta["size"]),
        }
        actual = (base / "torva.apk").stat().st_size
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("the published app cannot be used: %s", exc)
        return None
    if actual != release["size"]:
        logger.warning("the published app is %d bytes instead of %d", actual, release["size"])
        return None
    return {**release, "url": "/api/device/app/torva.apk"}
