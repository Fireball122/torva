"""Change the display's colour theme (blue, green, red, ...)."""
from __future__ import annotations

from typing import Any

from server.config import Settings
from server.ui_theme import THEME, THEMES, resolve

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "theme",
        "description": (
            "Change the colour theme of the display UI and the eyes. "
            f"Colours: {', '.join(THEMES)}. Pick the closest theme from the list when a user asks for "
            "a shade or colour that is not listed (for example peach -> orange, light blue -> blue, yellow -> amber). "
            "Use for 'make it green', 'change the theme to red', 'go back to blue'. "
            "Omit `color` to say which colours are available."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "color": {
                    "type": "string",
                    "enum": list(THEMES),
                    "description": "Closest theme colour from the available enum, e.g. green.",
                },
            },
            "additionalProperties": False,
        },
    },
}


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    color = str(args.get("color") or "").strip()
    if not color:
        return {"summary": f"I can do {', '.join(THEMES[:-1])} and {THEMES[-1]}. Currently {THEME.name}."}
    key = resolve(color)
    if key is None:
        return {"summary": f"I don't have a {color} theme. I can do {', '.join(THEMES[:-1])} and {THEMES[-1]}."}
    if key == THEME.name:
        return {"summary": f"Already {key}."}
    await THEME.set(key)
    return {"summary": f"{key.capitalize()} it is.", "data": {"theme": key}}
