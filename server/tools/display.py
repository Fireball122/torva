"""Display controls: close open app views/cards, return home, and toggle night mode."""
from __future__ import annotations

from typing import Any

from server.config import Settings
from server.local_player import PLAYER
from server.ui_bus import UI_BUS

ACTIONS = (
    "close", "home", "night_on", "night_off", "menu", "timers_small", "timers_full", "volume", "volume_change",
    "video_fill", "video_fit", "brightness", "brightness_change", "screen_off", "mic_off",
)

# action -> what the display is told, and what Torva says
_MODES = {
    "menu": ("menu", "Here you go."),
    "timers_small": ("timers_small", "Okay, I'll keep timers small."),
    "timers_full": ("timers_full", "Okay, timers can fill the screen."),
    "mic_off": ("mic_off", "Microphone off. Tap the microphone on the screen to turn it back on."),
    "video_fill": ("video_fill", "Filling the screen."),
    "video_fit": ("video_fit", "Showing the whole picture."),
}

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "display",
        "description": (
            "Control the display UI view and night mode. Actions: "
            "close (close any open app view or card), "
            "home (same as close, return to the Torva home screen), "
            "night_on (turn on night mode), "
            "night_off (end, stop, exit, or turn off night mode), "
            "menu (open the settings menu), "
            "timers_small (timers must not fill the screen), timers_full (timers may fill the screen), "
            "volume (set the speaker volume to level 0-100; an alarm's own volume is timers update_alarm), "
            "volume_change (louder or quieter by level percent, negative for quieter; the current volume need not be known), "
            "brightness (set this screen's brightness to level 0-100), brightness_change (brighter or dimmer by level percent), "
            "screen_off (turn this screen off until someone talks to or touches it), "
            "mic_off (stop listening altogether; only a tap on the screen turns the microphone back on), "
            "video_fill (a movie fills the screen, no black bars), video_fit (show the whole picture)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(ACTIONS),
                    "description": "Display action to perform.",
                },
                "level": {"type": "integer", "minimum": -100, "maximum": 100, "description": "Volume or brightness, or the change."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    if action in {"close", "home"}:
        sent = await UI_BUS.send({"type": "app_view", "action": "close"})
        if not sent:
            return {"summary": "The display isn't connected, so I can't change what's on screen."}
        summary = "Heading back to the home screen." if action == "home" else "Closed that."
        return {"summary": summary, "data": {"action": action}}
    if action == "night_on":
        sent = await UI_BUS.send({"type": "display_mode", "mode": "night"})
        if not sent:
            return {"summary": "The display isn't connected, so I can't turn on night mode."}
        return {"summary": "Night mode is on.", "data": {"action": action, "mode": "night"}}
    if action == "night_off":
        sent = await UI_BUS.send({"type": "display_mode", "mode": "day"})
        if not sent:
            return {"summary": "The display isn't connected, so I can't turn off night mode."}
        return {"summary": "Night mode is off.", "data": {"action": action, "mode": "day"}}
    if action == "screen_off":
        if not await UI_BUS.send({"type": "sleep"}):
            return {"summary": "The display isn't connected, so I can't turn it off."}
        return {"summary": "Okay, screen off.", "data": {"action": action}}
    if action in {"brightness", "brightness_change"}:
        change = action == "brightness_change"
        try:
            level = max(-100 if change else 0, min(100, int(args["level"])))
        except (KeyError, TypeError, ValueError):
            return {"summary": "How bright should the screen be, from 0 to 100?"}
        frame = {"type": "display_mode", "mode": "brightness", "delta" if change else "level": level}
        if not await UI_BUS.send(frame):
            return {"summary": "The display isn't connected, so I can't change its brightness."}
        spoken = f"Brightness set to {level} percent." if not change else "A bit brighter." if level > 0 else "A bit dimmer."
        return {"summary": spoken, "data": {"action": action, "level": level}}
    if action == "volume":
        try:
            level = max(0, min(100, int(args["level"])))
        except (KeyError, TypeError, ValueError):
            return {"summary": "What volume should I set, from 0 to 100?"}
        return {"summary": f"Volume set to {level} percent.", "device_action": {"action": "volume_set", "level": level}}
    if action == "volume_change":
        try:
            delta = max(-100, min(100, int(args["level"])))
        except (KeyError, TypeError, ValueError):
            delta = 0
        if not delta:
            return {"summary": "How much louder or quieter?"}
        spoken = f"{'Up' if delta > 0 else 'Down'} {abs(delta)} percent."
        return {"summary": spoken, "device_action": {"action": "volume_delta", "delta": delta}}
    if action in {"video_fill", "video_fit"} and not (PLAYER.active and PLAYER.snapshot()["kind"] == "video"):
        return {"summary": "There's no video playing right now."}
    if action in _MODES:
        mode, spoken = _MODES[action]
        if not await UI_BUS.send({"type": "display_mode", "mode": mode}):
            return {"summary": "The display isn't connected, so I can't change what's on screen."}
        return {"summary": spoken, "data": {"action": action}}
    return {"summary": f"I don't know the display action {action or '(missing)'}. I can do {', '.join(ACTIONS)}."}
