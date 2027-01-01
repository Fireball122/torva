"""Self-improvement tool: report capability gaps, queue a confirmed build, undo it, review the logs."""

from __future__ import annotations

from typing import Any

from server import sandbox
from server import self_improve as si
from server.config import Settings

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "self_improve",
        "description": (
            "Torva's way to grow itself. When the user asks for something no tool supports (live data or a "
            "lookup that needs a new tool), call report_gap with the request and what is missing, then ask "
            "'want me to build that?'. build only queues the offer; a spoken yes from the user is required "
            "before anything is written. undo removes the most recent tool Torva built. list_changes shows "
            "what it built; failures shows what it could not do."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["report_gap", "build", "undo", "list_changes", "failures", "promote"],
                },
                "request": {"type": "string", "description": "The user's request in their words."},
                "what_is_missing": {
                    "type": "string",
                    "description": "One plain sentence naming the missing capability.",
                },
                "limit": {"type": "integer", "description": "Max entries for failures (default 10)."},
                "name": {"type": "string", "description": "promote only: the staged tool name to put live."},
                "confirm": {
                    "type": "boolean",
                    "description": "promote only: true only after the user explicitly said yes to going live.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    action = str(args.get("action") or "list_changes").lower()
    improver = si.get_improver()
    request = str(args.get("request") or "").strip()
    missing = str(args.get("what_is_missing") or "").strip()

    if action in {"report_gap", "build"}:
        if not request:
            return {"ok": False, "summary": "Tell me what you wanted so I can note the gap."}
        si.record_failure(si.current_utterance() or request, "gap", missing or request)
        if si.needs_core_change(request):
            return {"ok": True, "summary": si.BEYOND_PLUGINS_REPLY}
        if improver is None:
            return {"ok": False, "summary": "Self-improvement is not available right now."}
        try:
            improver.check_rate_limit()
        except si.BuildRefused as exc:
            return {"ok": False, "summary": str(exc)}
        si.set_offer(request, missing)
        return {
            "ok": True,
            "summary": (
                "Gap noted and an offer is waiting for the user's yes. Now say in ONE sentence what is "
                "missing and ask 'want me to build that?' Do not claim anything is built yet."
            ),
            "data": {"offered": True, "request": request, "what_is_missing": missing},
        }

    if improver is None:
        return {"ok": False, "summary": "Self-improvement is not available right now."}

    if action == "promote":
        # Never a side effect of a build or run: needs confirm=true, and the result records it.
        name = str(args.get("name") or "").strip()
        result = sandbox.promote(
            improver.staging_dir / f"{name}.py", name, live_dir=improver.tools_dir,
            confirm=args.get("confirm") is True,
            backup_dir=improver.project_root / "data" / "promote_backups",
        )
        if result.get("promoted"):
            return {"ok": True, "summary": f"Done, {name} is now live.", "data": result}
        return {"ok": False, "summary": f"I didn't promote it: {result.get('reason')}.", "data": result}

    if action == "undo":
        return {"summary": await improver.undo()}

    if action == "list_changes":
        changes = improver.list_changes()
        if not changes:
            return {"summary": "I haven't built any tools yet.", "data": {"changes": []}}
        live = [c for c in changes if not c.get("undone")]
        names = ", ".join(str(c.get("name")) for c in live) or "none still active"
        return {
            "summary": f"I've built {len(changes)} tools so far; active: {names}.",
            "data": {"changes": changes},
        }

    if action == "failures":
        limit = max(1, min(int(args.get("limit") or 10), 50))
        items = si.read_failures(limit)
        if not items:
            return {"summary": "Nothing has failed that I noticed.", "data": {"failures": []}}
        newest = items[-1]
        return {
            "summary": f"I logged {len(items)} recent failures; the latest was {newest.get('reason')}.",
            "data": {"failures": items},
        }

    return {"ok": False, "summary": f"Unknown self_improve action: {action}"}
