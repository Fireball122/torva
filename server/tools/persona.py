"""Switch Torva's personality (straight, relaxed, wild) for this device or for everyone."""
from __future__ import annotations

from typing import Any

from server.config import Settings
from server.personas import PERSONA, PERSONA_IDS
from server.ui_bus import CURRENT_DEVICE

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "persona",
        "description": (
            "Switch Torva's personality. Personalities: straight (short and direct), relaxed (laid-back and funny), "
            "wild (blunt, opinionated, mild swearing). Use for 'go wild', 'be straight with me', 'switch to relaxed'. "
            "pace changes how fast Torva talks, for 'speak slower'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["set", "list", "describe", "pace"]},
                "pace": {"type": "string", "enum": ["slower", "faster"], "description": "With pace: how to change the speaking speed."},
                "persona": {"type": "string", "description": "straight, relaxed or wild."},
                "scope": {
                    "type": "string",
                    "enum": ["device", "default"],
                    "description": "device = only this display or phone (default); default = everywhere.",
                },
            },
            "additionalProperties": False,
        },
    },
}


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    action = str(args.get("action") or "set")
    device = CURRENT_DEVICE.get()
    if action == "list":
        names = [p.id for p in PERSONA.all()]
        return {"summary": f"I can be {', '.join(names[:-1])} or {names[-1]}."}
    if action == "describe":
        return {"summary": f"I'm in {PERSONA.for_device(device).name} mode."}
    if action == "pace":
        now = PERSONA.for_device(device)
        step = 0.1 if args.get("pace") == "faster" else -0.1
        speed = round(min(1.3, max(0.7, now.speed + step)), 2)
        if speed == round(now.speed, 2):
            return {"summary": f"This is as {'fast' if step > 0 else 'slow'} as I can talk."}
        PERSONA.save_override(now.id, {"speed": speed})
        return {"summary": f"Okay, I'll talk {'faster' if step > 0 else 'slower'} from now on."}
    pid = str(args.get("persona") or "").strip().lower()
    if pid not in PERSONA_IDS:
        return {"summary": "I only have straight, relaxed and wild."}
    if str(args.get("scope") or "device") == "default" or not isinstance(device, str):
        PERSONA.set_default(pid)
    else:
        PERSONA.set_device(device, pid)
    persona = PERSONA.get(pid)
    return {"summary": persona.switch_line, "data": {"persona": pid}}
