"""House-wide announcement/broadcast tool (Home Assistant notify + Torva speech)."""

from __future__ import annotations

from typing import Any

import httpx

from server.config import Settings

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "announce",
        "description": (
            "Broadcast an announcement to the house (e.g. 'announce dinner is ready', "
            "'tell everyone I am leaving'). Sends a notification through Home Assistant when configured."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "Announcement text."},
                "title": {"type": "string", "description": "Optional notification title."},
            },
            "required": ["message"],
            "additionalProperties": False,
        },
    },
}


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    message = " ".join(str(args.get("message") or args.get("text") or "").strip().split())
    if not message:
        return {"summary": "What would you like me to announce?", "data": {"sent": False}}
    title = str(args.get("title") or "Torva announcement").strip()
    sent = False
    error = None
    base = str(settings.ha_url or "").rstrip("/")
    token = str(settings.ha_token or "").strip()
    if base and token:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        for service in ("notify/notify", "notify/mobile_app_torva", "persistent_notification/create"):
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.post(
                        f"{base}/services/{service}",
                        headers=headers,
                        json={"message": message, "title": title},
                    )
                if resp.status_code < 300:
                    sent = True
                    break
                error = f"{service}: HTTP {resp.status_code}"
            except Exception as exc:
                error = str(exc)
    summary = "Announcement sent to the house." if sent else message
    return {
        "summary": summary,
        "data": {"sent": sent, "message": message, "title": title, "error": error},
    }
