"""Self-extension tool: let Torva inspect, propose, install, and open app capabilities."""

from __future__ import annotations

from typing import Any

from server import capabilities as caps
from server.config import Settings

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "capabilities",
        "description": (
            "Inspect or extend Torva's own app-view capabilities. Use action=propose when the user asks "
            "for something Torva cannot do yet (for example opening an app or website inside the display); "
            "this saves the proposal and asks the user for confirmation. The system will install and open "
            "it automatically when the user says yes. Actions: list, propose, install, open, remove."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "propose", "install", "open", "remove"],
                    "default": "list",
                },
                "name": {
                    "type": "string",
                    "description": "Human name of the app/capability, for example Jellyfin.",
                },
                "url": {
                    "type": "string",
                    "description": "Web app URL to open inside the display (for web_app capabilities).",
                },
                "description": {
                    "type": "string",
                    "description": "Short description of what the capability does.",
                },
                "triggers": {
                    "type": "string",
                    "description": "Optional comma-separated phrases that should open the app.",
                },
                "id": {
                    "type": "string",
                    "description": "Capability id or name for open/remove.",
                },
            },
            "additionalProperties": False,
        },
    },
}


def _spec_from_args(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    name = str(args.get("name") or args.get("id") or "").strip()
    url = str(args.get("url") or "").strip()
    if not url and name:
        # Reuse the known app table so the LLM does not need exact internal URLs.
        match = caps.match_open_request(f"open {name}", settings)
        if match and match.get("kind") == "proposal":
            return match["proposal"]
        if match and match.get("kind") == "installed":
            return match["capability"]
    return caps.make_proposal(
        name,
        url,
        str(args.get("description") or ""),
        args.get("triggers"),
    )


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    action = str(args.get("action") or "list").lower()
    identifier = str(args.get("id") or args.get("name") or "").strip()

    if action == "list":
        installed = caps.list_capabilities()
        pending = caps.get_pending()
        names = ", ".join(c.get("name", "App") for c in installed) or "none"
        summary = f"Installed app views: {names}."
        if pending:
            summary += f" Waiting to build: {pending.get('name')}."
        return {
            "summary": summary,
            "data": {"installed": installed, "pending": pending},
            "telemetry": {
                "title": "Capabilities",
                "subtitle": "Torva",
                "status": "ok",
                "metrics": [
                    {"label": "Installed", "value": str(len(installed))},
                    {"label": "Pending", "value": pending.get("name") if pending else "None"},
                ],
            },
        }

    if action == "propose":
        spec = _spec_from_args(args, settings)
        if spec.get("kind") == "web_app" and not spec.get("url"):
            return {"summary": "I need a web address before I can build that out."}
        caps.set_pending(spec)
        return {
            "summary": f"I don't have {spec['name']} yet. Want me to build that out?",
            "data": {"proposal": spec},
        }

    if action == "install":
        if args.get("name") or args.get("url"):
            spec = _spec_from_args(args, settings)
        elif identifier:
            pending = caps.get_pending()
            if pending and (caps.find_capability(identifier) is None):
                spec = pending
            else:
                spec = {"id": identifier, "name": identifier}
        else:
            pending = caps.get_pending()
            if not pending:
                return {"summary": "There is no pending capability to install."}
            spec = pending
        try:
            record = caps.install_capability(spec)
        except ValueError as exc:
            return {"summary": f"I couldn't install that yet: {exc}"}
        caps.clear_pending()
        return {
            "summary": f"Built and saved {record['name']}.",
            "data": {"capability": record},
        }

    if action == "open":
        cap = caps.find_capability(identifier) if identifier else None
        if not cap:
            match = caps.match_open_request(f"open {identifier}", settings)
            if match and match.get("kind") == "installed":
                cap = match["capability"]
        if not cap:
            return {"summary": f"I don't have an app view called {identifier or 'that'} yet."}
        caps.queue_open(cap)
        return {"summary": f"Opening {cap['name']}."}

    if action == "remove":
        if not identifier:
            return {"summary": "Which capability should I remove?"}
        removed = caps.remove_capability(identifier)
        return {"summary": f"Removed {identifier}." if removed else f"I couldn't find {identifier} to remove."}

    return {"summary": f"Unknown capabilities action: {action}"}
