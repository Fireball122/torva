"""Create, list, run, pause and delete multi-step automations by voice."""
from __future__ import annotations

from typing import Any

from server.action_safety import assess_action
from server.config import Settings
from server.routines import FORBIDDEN_TOOLS, ROUTINES, RoutineError, describe_when, validate_definition
from server.timers import DAYS_SCHEMA, day_numbers

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "routines",
        "description": (
            "Multi-step automations that run when a phrase is spoken or at a time of day. Use create for 'every weekday "
            "at 6:45 turn on the kitchen lights and give me my briefing' or 'when I say good morning, ...'. "
            "Each step is either {\"tool\": name, \"args\": {...}} or {\"say\": text}."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "list", "run", "pause", "resume", "delete"]},
                "name": {"type": "string", "description": "Routine name, for example weekday mornings."},
                "phrase": {"type": "string", "description": "Spoken trigger phrase (voice routines)."},
                "time": {"type": "string", "description": "24-hour HH:MM (time routines)."},
                "days": {**DAYS_SCHEMA, "description": "Days for a time routine."},
                "steps": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Up to 12 steps, each a tool call or a sentence to say.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}

_REFUSAL = "I won't automate that one, do it by hand."


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    store, runner = ROUTINES.store, ROUTINES.runner
    if store is None or runner is None:
        return {"summary": "Routines are not available right now."}
    action = str(args.get("action") or "list")
    name = str(args.get("name") or "").strip()

    if action == "list":
        items = store.list()
        if not items:
            return {"summary": "You have no routines yet.", "data": {"routines": []}}
        parts = [f"{r.name} {describe_when(r.trigger)}{'' if r.enabled else ', paused'}" for r in items]
        return {"summary": f"You have {len(items)}: " + "; ".join(parts) + ".", "data": {"routines": [{**r.to_dict(), "when": describe_when(r.trigger)} for r in items]}}

    if action == "create":
        return _create(args, name)

    routine = store.get(name)
    if routine is None:
        return {"summary": f"I don't have a routine called {name or 'that'}."}
    if action == "run":
        done = await runner.run(routine)
        return {"summary": f"Ran {routine.name}, {done} of {len(routine.steps)} steps worked."}
    if action in {"pause", "resume"}:
        store.set_enabled(routine.id, action == "resume")
        return {"summary": f"{routine.name} is {'paused' if action == 'pause' else 'back on'}."}
    if action == "delete":
        store.delete(routine.id)
        return {"summary": f"Deleted {routine.name}."}
    return {"summary": "I can create, list, run, pause, resume or delete routines."}


def _create(args: dict[str, Any], name: str) -> dict[str, Any]:
    store = ROUTINES.store
    assert store is not None
    phrase, when = str(args.get("phrase") or "").strip(), str(args.get("time") or "").strip()
    if bool(phrase) == bool(when):
        return {"summary": "Tell me either a phrase to listen for or a time of day, not both."}
    trigger: dict[str, Any] = {"kind": "voice", "phrase": phrase} if phrase else {
        "kind": "time", "time": when, "days": day_numbers(args["days"]) if isinstance(args.get("days"), list) else list(range(7)),
    }
    steps = args.get("steps")
    try:
        if not isinstance(steps, list):
            raise RoutineError("a routine needs steps")
        validate_definition(trigger, steps)
        known = set(ROUTINES.tool_names())
        for step in steps:
            tool = step.get("tool")
            if tool is None:
                continue
            if tool in FORBIDDEN_TOOLS or tool not in known:
                return {"summary": f"I can't use {tool} in a routine."}
            if assess_action(str(tool), dict(step.get("args") or {}), "") is not None:
                return {"summary": _REFUSAL}
        routine = store.create(name or phrase or "routine", trigger, steps)
    except RoutineError as exc:
        return {"summary": f"I couldn't save that: {exc}."}
    count = len(routine.steps)
    if count == 1 and trigger["kind"] == "time":
        said = str(steps[0].get("say") or "")
        words = f"I'll remind you {describe_when(trigger)}: {said[10:]}" if said.startswith("Reminder: ") else f"{routine.name}, {describe_when(trigger)}."
        return {"summary": f"Okay, {words}", "data": routine.to_dict()}
    return {
        "summary": f"Okay, {routine.name} runs {describe_when(trigger)} and does {count} thing{'s' if count != 1 else ''}.",
        "data": routine.to_dict(),
    }
