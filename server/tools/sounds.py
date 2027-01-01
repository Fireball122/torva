"""Sleep sounds on the display: rain, ocean, a fan, white noise."""
from __future__ import annotations

from typing import Any

from server import sounds
from server.config import Settings
from server.later import LATER
from server.local_player import PLAYER

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "sounds",
        "description": (
            "Sleep and focus sounds on this display: rain, thunder, ocean, stream, wind, fireplace, fan, white, pink or "
            "brown noise. \"Something soothing to fall asleep to\" and \"white noise for an hour\" (minutes 60) are this "
            "tool, never music or media_jellyfin. Songs are music."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["play", "stop", "list", "sleep_timer"]},
                "sound": {"type": "string", "enum": list(sounds.SOUNDS)},
                "minutes": {"type": "integer", "description": "Stop by itself after this long; 0 keeps playing."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}


async def _stop_after(minutes: int, settings: Settings) -> str:
    """Replace the sleep timer. Returns what to add to the reply, "" when it plays on."""
    from server.tools import later

    if LATER.manager is not None:
        for waiting in LATER.waiting():
            if waiting["label"] == "stop the music":
                await LATER.manager.cancel_by_id(waiting["id"])
    if minutes <= 0:
        return ""
    result = await later.run({"action": "add", "command": "stop the music", "in_seconds": minutes * 60}, settings)
    return str(result["summary"]).replace("Okay, I'll stop the music", "I'll stop it")


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    action = str(args.get("action") or "list")
    try:
        minutes = int(args["minutes"]) if args.get("minutes") is not None else None
    except (TypeError, ValueError):
        minutes = None
    playing = sounds.card()["playing"]

    if action == "play":
        name = sounds.find(str(args.get("sound") or "")) or "rain"
        if not await PLAYER.play([sounds.item(name)]):
            return {"summary": "The display isn't connected right now, so I can't play that.", "card": sounds.card()}
        PLAYER.set_repeat("one")
        # Changing the sound keeps a sleep timer that was set for the last one.
        after = await _stop_after(minutes, settings) if minutes is not None else ""
        return {"summary": " ".join(filter(None, (f"{sounds.SOUNDS[name]}.", after))), "card": sounds.card()}
    if action == "stop":
        if not playing:
            return {"summary": "No sound is playing.", "card": sounds.card()}
        await _stop_after(0, settings)
        await PLAYER.stop()
        return {"summary": "Stopped.", "card": sounds.card()}
    if action == "sleep_timer":
        if not playing:
            return {"summary": "No sound is playing.", "card": sounds.card()}
        after = await _stop_after(minutes or 0, settings)
        return {"summary": after or "It will keep playing.", "card": sounds.card()}
    names = [n.lower() for n in sounds.SOUNDS.values()]
    return {"summary": f"I have {', '.join(names[:-1])} and {names[-1]}.", "card": sounds.card()}
