"""Coin, dice, a random number, or a pick from a few options. Really random: a language model asked to flip a coin is not."""
from __future__ import annotations

import random
from typing import Any

from server.config import Settings

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "chance",
        "description": (
            "Flip a coin, roll dice, draw a random number (low, high), or pick for the user: \"pizza or tacos, you pick\" is "
            "choose with both options. Always call it for these; a result you make up yourself is not random."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["coin", "dice", "number", "choose"]},
                "count": {"type": "integer", "description": "How many dice."},
                "sides": {"type": "integer", "description": "Sides per die, normally 6."},
                "low": {"type": "integer"},
                "high": {"type": "integer"},
                "options": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}

_RANDOM = random.SystemRandom()


def _whole(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    action = str(args.get("action") or "coin")
    dice: list[int] = []
    again: dict[str, Any] = {"action": action}
    if action == "dice":
        count, sides = _whole(args.get("count"), 1, 1, 6), _whole(args.get("sides"), 6, 2, 100)
        dice = [_RANDOM.randint(1, sides) for _ in range(count)]
        again |= {"count": count, "sides": sides}
        result = str(sum(dice))
        summary = f"{result}." if count == 1 else f"{', '.join(map(str, dice[:-1]))} and {dice[-1]}. That's {result}."
    elif action == "number":
        low, high = _whole(args.get("low"), 1, -(10**9), 10**9), _whole(args.get("high"), 100, -(10**9), 10**9)
        low, high = min(low, high), max(low, high)
        again |= {"low": low, "high": high}
        result = str(_RANDOM.randint(low, high))
        summary = f"{result}."
    elif action == "choose":
        options = [" ".join(str(o).split())[:80] for o in args.get("options") or [] if str(o).strip()][:20]
        if len(options) < 2:
            return {"summary": "Give me at least two things to pick from."}
        again["options"] = options
        result = _RANDOM.choice(options)
        summary = f"{result[0].upper()}{result[1:]}."
    else:
        action, again = "coin", {"action": "coin"}
        result = _RANDOM.choice(("Heads", "Tails"))
        summary = f"{result}."
    card = {"type": "chance", "kind": action, "result": result, "again": again}
    if dice:
        card |= {"dice": dice, "sides": again["sides"]}
    return {"summary": summary, "card": card}
