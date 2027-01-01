"""Morning/daily briefing tool: weather + today's reminders + timers + local status."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from server.config import Settings
from server.tools import lists as lists_tool
from server.tools import timers as timers_tool
from server.tools import weather as weather_tool

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "briefing",
        "description": (
            "Build a daily briefing combining current weather, today's reminders, active timers, "
            "and notable schedule items. Use for 'good morning', 'what's my day', 'brief me', "
            "or 'morning briefing'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get"], "default": "get"},
                "greeting": {"type": "string", "description": "Optional greeting override."},
            },
            "additionalProperties": False,
        },
    },
}


def _default_greeting(hour: int) -> str:
    if hour < 12:
        return "Good morning"
    if hour < 18:
        return "Good afternoon"
    return "Good evening"


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Assemble live weather, reminders, and timers into a single briefing card."""
    try:
        weather_res = await weather_tool.run({"action": "current"}, settings)
    except Exception as exc:
        weather_res = {"summary": f"Weather unavailable: {exc}", "card": {"type": "weather", "error": str(exc)}}
    try:
        lists_res = await lists_tool.run({"action": "list"}, settings)
    except Exception as exc:
        lists_res = {"summary": f"Lists unavailable: {exc}", "card": {"type": "lists"}}
    try:
        timers_res = await timers_tool.run({"action": "list"}, settings)
    except Exception as exc:
        timers_res = {"summary": f"Timers unavailable: {exc}", "card": {"type": "timer", "timers": [], "alarms": []}}

    now = datetime.now()
    greeting = str(args.get("greeting") or _default_greeting(now.hour))
    weather_card = weather_res.get("card") or {}
    lists_card = lists_res.get("card") or {}
    timers_card = timers_res.get("card") or {}

    parts: list[str] = [f"{greeting}."]
    if weather_card.get("temperature") is not None:
        parts.append(
            f"It's {weather_card['temperature']} degrees and {str(weather_card.get('condition', 'clear')).lower()} "
            f"in {weather_card.get('location', 'your area')}, with a high of {weather_card.get('high')} "
            f"and a low of {weather_card.get('low')}."
        )
        daily = weather_card.get("daily") or []
        if len(daily) >= 2 and daily[1].get("precip", 0) >= 30:
            parts.append(f"Tomorrow has a {daily[1]['precip']} percent chance of precipitation.")
    reminders = lists_card.get("reminders") or {}
    today = reminders.get("today") or []
    upcoming = reminders.get("upcoming") or []
    if today:
        titles = ", ".join(str(r.get("title")) for r in today[:4])
        parts.append(f"Today's reminders: {titles}.")
    elif upcoming:
        titles = ", ".join(str(r.get("title")) for r in upcoming[:3])
        parts.append(f"Nothing due today. Coming up: {titles}.")
    else:
        parts.append("You have no reminders scheduled for today.")
    timers = timers_card.get("timers") or []
    alarms = timers_card.get("alarms") or []
    if timers:
        first = timers[0]
        mins = max(1, int(first.get("remaining_seconds", 0)) // 60)
        parts.append(f"You have {len(timers)} active timer" + ("s" if len(timers) != 1 else "") + f"; {first.get('label', 'Timer')} has about {mins} minute" + ("s" if mins != 1 else "") + " left.")
    if alarms:
        parts.append(f"{len(alarms)} alarm" + ("s" if len(alarms) != 1 else "") + " set.")
    summary = " ".join(parts)

    card = {
        "type": "briefing",
        "greeting": greeting,
        "date": now.strftime("%A, %B %d"),
        "weather": weather_card,
        "lists": lists_card,
        "timers": timers_card,
        "summary": summary,
        "updated": time.time(),
    }
    return {
        "summary": summary,
        "card": card,
        "data": card,
        "telemetry": {
            "title": "Daily Briefing",
            "subtitle": now.strftime("%A, %B %d"),
            "status": "ok",
            "metrics": [
                {"label": "Weather", "value": f"{weather_card.get('temperature', '--')}{weather_card.get('unit', '')}"},
                {"label": "Today", "value": str(len(today))},
                {"label": "Timers", "value": str(len(timers) + len(alarms))},
            ],
        },
    }
