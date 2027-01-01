"""Use the Echo Show's camera: take a picture and show it on the display."""
from __future__ import annotations

import random
from typing import Any

from server.config import Settings
from server.ui_bus import UI_BUS

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "camera",
        "description": (
            "Take a picture with the display's built-in camera and show it on screen. Use for 'take a picture', "
            "'take a photo', 'selfie', 'what do you see', 'look at me', 'room check'. Torva cannot describe images, "
            "only capture and show them; say so if asked to describe what is in the picture."
        ),
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}

_LINES = ["Say cheese.", "Hold still.", "Smile. Or don't, I'm not the boss of you.", "Got my eye on you. Taking it now."]


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    sent = await UI_BUS.send({"type": "open_card", "card_type": "camera"})
    if not sent:
        return {"summary": "The display isn't connected, so I can't reach the camera."}
    # The UI owns the camera and the privacy shutter; it shows the picture, or explains if the shutter is shut.
    return {"summary": random.choice(_LINES), "data": {"action": "take_picture"}}
