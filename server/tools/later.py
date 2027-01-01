"""Do one house or music command at another time: in ten minutes, at 11, at sunset, or back again after a while."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from server.action_safety import assess_action
from server.config import Settings
from server.later import _UNLOCKS_RE, LATER, _command, is_music, spoken_when
from server.timers import MAX_TIMER_SECONDS, format_duration, timer_card
from server.tools.timers import get_manager
from server.ui_bus import CURRENT_DEVICE

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "later",
        "description": (
            "Schedule ONE smart home or music command for another time: 'turn off the lights in ten minutes', 'stop the "
            "music at 11'. When the user gives a time or a delay, use this and never do the command right away. For "
            "something that repeats use routines. It cannot wait for an event such as a door opening or a film ending; "
            "say so. Use list for 'what do you have planned', cancel to drop one."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["add", "list", "cancel"]},
                "command": {"type": "string", "description": "The command alone, without the time: turn off the kitchen lights."},
                "in_seconds": {"type": "integer", "description": "Delay in seconds."},
                "time": {"type": "string", "description": "24-hour HH:MM, instead of in_seconds."},
                "date": {"type": "string", "description": "YYYY-MM-DD, only for a later day."},
                "sun": {"type": "string", "enum": ["sunset", "sunrise"], "description": "Instead of a time."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}


_UNATTENDED = "I won't do that one on a timer, with nobody watching. Ask me when you're there."


async def _preview(command: str, settings: Settings) -> str:
    """Why the command could not work, checked now rather than in ten minutes when nobody is listening; "" when fine."""
    from server.router import _parse_home_command
    from server.tools import homelab

    if is_music(command):
        return ""
    args = _parse_home_command(command)
    if args is None:
        return "I can't schedule that. I can do lights, switches, scenes, the thermostat and music."
    result = await homelab.run({**args, "preview": True}, settings)
    entities = result.get("entities")
    if not entities:
        return str(result.get("summary") or "I couldn't find that device.")
    for entity in entities:
        # Locking a door or closing the garage later is fine; every other use of a protected device needs a person there.
        if args.get("command") == "off" and entity.split(".", 1)[0] in {"lock", "cover"}:
            continue
        if assess_action("home_assistant", {"action": "call_service", "entity_id": entity}, "") is not None:
            return _UNATTENDED
    return ""


async def _when(args: dict[str, Any], settings: Settings, now: datetime) -> datetime | str:
    seconds = args.get("in_seconds")
    if seconds:
        return now + timedelta(seconds=int(seconds))
    clock = str(args.get("time") or "")
    if args.get("sun"):
        from server.tools.weather import fetch_weather

        try:
            clock = datetime.strptime(str((await fetch_weather("")).get(args["sun"]) or ""), "%I:%M %p").strftime("%H:%M")
        except Exception:
            return f"I couldn't look up {args['sun']}. Give me a time instead."
    try:
        at = datetime.strptime(clock, "%H:%M")
        day = date.fromisoformat(str(args["date"])[:10]) if args.get("date") else now.date()
    except ValueError:
        return "When should I do that?"
    when = datetime.combine(day, at.time())
    if when <= now:
        if args.get("date"):
            return "That time has already passed."
        when += timedelta(days=1)
    return when


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    if LATER.manager is None:
        return {"summary": "I can't schedule things right now."}
    action, now = str(args.get("action") or "list"), datetime.now()
    waiting = LATER.waiting()

    if action == "list":
        if not waiting:
            return {"summary": "Nothing is scheduled."}
        parts = [f"{w['label']} {spoken_when(datetime.fromtimestamp(w['fire_at']), now)}" for w in waiting[:5]]
        return {"summary": "Coming up: " + "; ".join(parts) + ".", "data": {"waiting": waiting}}

    if action == "cancel":
        wanted = str(args.get("id") or args.get("command") or "").lower().strip()
        found = [w for w in waiting if wanted in w["label"] or wanted == w["id"].lower()] if wanted else waiting
        if not found:
            return {"summary": "There is nothing like that scheduled." if waiting else "Nothing is scheduled."}
        if len(found) > 1 and not wanted:
            return {"summary": f"There are {len(found)}: {'; '.join(w['label'] for w in found[:4])}. Which one should I cancel?"}
        for w in found:
            await LATER.manager.cancel_by_id(w["id"])
        result: dict[str, Any] = {"summary": f"Okay, I won't {found[0]['label']}."}
        if args.get("id"):  # the button on the timers card
            result["card"] = timer_card(get_manager(settings))
        return result

    command = _command(" ".join(str(args.get("command") or "").lower().strip(" .!?").split()))
    if command is None:
        return {"summary": "I can't schedule that. I can do lights, switches, scenes, the thermostat and music."}
    if _UNLOCKS_RE.match(command):
        return {"summary": _UNATTENDED}
    try:
        when = await _when(args, settings, now)
    except (TypeError, ValueError, OverflowError):
        when = "When should I do that?"
    if isinstance(when, str):
        return {"summary": when}
    delay = (when - now).total_seconds()
    if not 0 < delay <= MAX_TIMER_SECONDS:
        return {"summary": f"I can schedule things up to {MAX_TIMER_SECONDS // 86400} days ahead."}
    first = _command(str(args.get("first") or ""))
    for each in filter(None, (command, first)):
        if problem := await _preview(each, settings):
            return {"summary": problem}

    if first:  # "turn on the fan for 20 minutes": on now, off later; no promise about later when now did not work
        from server.llm import tool_result_failed
        from server.router import _parse_home_command
        from server.tools import homelab, music

        if is_music(first):
            done = await music.run({"action": "pause"}, settings)
        else:
            done = await homelab.run(_parse_home_command(first) or {}, settings)
        if tool_result_failed("home", done):
            return done
    device = CURRENT_DEVICE.get()
    await LATER.manager.add_reminder(command, when.timestamp(), media={"device": device if isinstance(device, str) else None})
    spoken = f"in {format_duration(int(args['in_seconds']))}" if args.get("in_seconds") else spoken_when(when, now)
    return {"summary": f"{'Done' if first else 'Okay'}, I'll {command} {spoken}.", "data": {"command": command, "at": when.isoformat()}}
