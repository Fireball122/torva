"""One stopwatch for the household. It counts from a start time, so nothing has to run while it does."""
from __future__ import annotations

import time
from typing import Any

from server.config import Settings
from server.timers import format_duration

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "stopwatch",
        "description": "A stopwatch that counts up. \"Time how long this takes\" is start, \"how long has it been running\" is show. Counting down is timers.",
        "parameters": {
            "type": "object",
            "properties": {"action": {"type": "string", "enum": ["start", "stop", "lap", "reset", "restart", "show"]}},
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}

MAX_LAPS = 50
_state: dict[str, Any] = {"since": None, "banked": 0.0, "laps": []}


def elapsed() -> float:
    since = _state["since"]
    return _state["banked"] + (max(0.0, time.time() - since) if since is not None else 0.0)


def _spoken(seconds: float) -> str:
    return format_duration(int(seconds)) if seconds >= 1 else "less than a second"


def _card() -> dict[str, Any]:
    now, total = time.time(), elapsed()
    return {
        "type": "stopwatch", "running": _state["since"] is not None, "elapsed": round(total, 1),
        "since": now - total, "laps": list(_state["laps"]), "updated": now,
    }


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    action, running, total = str(args.get("action") or "show"), _state["since"] is not None, elapsed()
    if action == "restart":
        _state.update(since=None, banked=0.0, laps=[])
        action, running, total = "start", False, 0.0
    if action == "start":
        if running:
            summary = f"It's already running, at {_spoken(total)}."
        else:
            _state["since"] = time.time()
            summary = f"Going on from {_spoken(total)}." if total >= 1 else "Stopwatch started."
    elif action == "stop":
        if running:
            _state.update(since=None, banked=total)
            summary = f"Stopped at {_spoken(total)}."
        else:
            summary = f"It's stopped at {_spoken(total)}." if total else "The stopwatch isn't running."
    elif action == "lap":
        if not running:
            summary = "The stopwatch isn't running."
        elif len(_state["laps"]) >= MAX_LAPS:
            summary = f"That's {MAX_LAPS} laps, which is all I can keep."
        else:
            lap = total - sum(_state["laps"])
            _state["laps"].append(round(lap, 1))
            summary = f"Lap {len(_state['laps'])}, {_spoken(lap)}."
    elif action == "reset":
        _state.update(since=None, banked=0.0, laps=[])
        summary = "Stopwatch reset."
    else:
        summary = f"{_spoken(total).capitalize()}{'' if running else ', stopped'}." if total else "The stopwatch isn't running."
    return {"summary": summary, "card": _card()}
