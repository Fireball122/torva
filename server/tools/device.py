"""The display as a device: restart it or its app, update the app, how its Wi-Fi is, and into the Android settings."""
from __future__ import annotations

from typing import Any

from server.config import Settings
from server.device_control import DEVICES, FIRST_VERSION, published_app
from server.link_log import LINKS

ACTIONS = ("restart_app", "restart_device", "update_app", "status", "unlock", "lock")
_ALARM_CLOSE = "An alarm is ringing or something is about to go off. Ask me again after that."

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "device",
        "description": (
            "The Torva display this was asked on (the Echo or tablet Torva runs on), never another screen, the server, a PC, a router or music. Actions: "
            "restart_app (start the Torva screen afresh, for a stuck screen), restart_device (reboot the whole display), "
            "update_app (install the newest Torva app on it), status (about: wifi for its connection and how often it dropped in the last day, version for the app "
            "version and whether there is an update, all for both), "
            "unlock (leave the kiosk for five minutes and open the Android settings), lock (back into the kiosk)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(ACTIONS)},
                "about": {"type": "string", "enum": ["wifi", "version", "all"], "description": "For status."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}


def _wifi(device_id: str, info: dict[str, Any]) -> str:
    rssi = info.get("wifi_rssi")
    if not isinstance(rssi, (int, float)) or not -120 < rssi < 0:
        said = "I can't read the screen's Wi-Fi signal"
    else:
        strength = "strong" if rssi >= -60 else "fair" if rssi >= -70 else "weak" if rssi >= -80 else "very weak"
        said = f"The screen's Wi-Fi signal is {strength}"
        if mhz := info.get("wifi_mhz"):
            said += f", on the {'2.4' if mhz < 3000 else '5' if mhz < 5925 else '6'} gigahertz band"
    if record := LINKS.summary(device_id):
        return f"{said}. {record['spoken']}"
    drops = DEVICES.drops(device_id)
    if drops:
        return f"{said}. It had to reconnect {'once' if drops == 1 else f'{drops} times'} in the last hour."
    return f"{said}, and the connection has held for the last hour."


def _version(info: dict[str, Any]) -> str:
    release = published_app()
    if release and release["version_code"] > int(info.get("app_code") or 0):
        return f"The screen runs version {info.get('app_version')}, and {release['version_name']} is ready. Say update the app to install it."
    return f"The screen runs version {info.get('app_version')}. There's no newer one."


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    if action not in ACTIONS:
        return {"summary": f"I don't know the device action {action or '(missing)'}. I can do {', '.join(ACTIONS)}."}
    device_id = DEVICES.target()
    if device_id is None:
        if DEVICES.online():
            return {"summary": "More than one screen is connected. Ask me on the one you mean."}
        return {"summary": "The screen isn't connected right now."}
    info = DEVICES.info(device_id)
    if info is None:
        return {"summary": f"The app on the screen is too old for that. It needs version {FIRST_VERSION}."}

    if action == "status":
        about = str(args.get("about") or "all")
        parts = [_wifi(device_id, info)] if about in {"wifi", "all"} else []
        if about in {"version", "all"} or not parts:
            parts.append(_version(info))
        return {"summary": " ".join(parts), "data": {"device_id": device_id, **info}}

    if action == "restart_app":
        command, spoken = {"action": "restart_app"}, "Restarting the screen."
    elif action == "unlock":
        command, spoken = {"action": "kiosk_unlock"}, "The Android settings are open for five minutes."
    elif action == "lock":
        command, spoken = {"action": "kiosk_lock"}, "The screen is locked again."
    elif action == "restart_device":
        if not info.get("owner"):
            return {"summary": "Torva isn't set up as the owner of that device, so I can only restart the app. Say restart the app for that."}
        if DEVICES.alarm_close():
            return {"summary": _ALARM_CLOSE}
        command, spoken = {"action": "reboot"}, "Restarting the device. I'll be back in a minute or two."
    else:
        release = published_app()
        if release is None:
            return {"summary": "No app update has been published."}
        if release["version_code"] <= int(info.get("app_code") or 0):
            return {"summary": f"The screen already runs the newest version, {info.get('app_version')}."}
        if DEVICES.alarm_close():
            return {"summary": _ALARM_CLOSE}
        command = {"action": "update_app"}
        spoken = f"Updating the screen to version {release['version_name']}."
        spoken += " It restarts by itself." if info.get("owner") else " Android will ask on the screen, so tap install there."
    if not await DEVICES.send(device_id, command):
        return {"summary": "The screen isn't connected right now."}
    return {"summary": spoken, "data": {"device_id": device_id, "action": action}}
