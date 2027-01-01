"""Read-only disk usage check on another machine via SSH."""

from __future__ import annotations

import asyncio
from typing import Any

from server.config import Settings

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "server_disk",
        "description": "Check root filesystem space and top directory disk usage on the server named in SERVER_SSH_TARGET via read-only SSH.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
}

_REMOTE_CMD = "df -h / && du -xhd 2 /var /home /tmp 2>/dev/null | sort -rh | head -n 8"


def parse_disk_output(raw: str) -> dict[str, Any]:
    """Parse df -h / and du top entries from remote stdout."""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    root_info: dict[str, str] = {}
    top_dirs: list[dict[str, str]] = []

    for ln in lines:
        if ln.startswith("Filesystem"):
            continue
        parts = ln.split()
        if not root_info and len(parts) >= 6 and parts[-1] == "/":
            root_info = {
                "size": parts[1],
                "used": parts[2],
                "avail": parts[3],
                "use_pct": parts[4],
            }
        elif len(parts) == 2 and parts[1].startswith("/"):
            top_dirs.append({"size": parts[0], "path": parts[1]})

    return {"root": root_info, "top_dirs": top_dirs}


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Run read-only df/du command on another machine via SSH."""
    del args
    target = settings.server_ssh_target
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=4",
            target,
            _REMOTE_CMD,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10.0)
    except (FileNotFoundError, TimeoutError) as exc:
        return {
            "summary": f"Could not reach {target} for disk check: {exc}",
            "telemetry": {
                "title": "Server disk",
                "subtitle": target,
                "status": "warn",
                "metrics": [{"label": "SSH", "value": "Timed out or unavailable"}],
            },
        }

    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}"
        # Spoken aloud, so keep raw ssh output out of it; the full error stays in the card.
        refused = "Permission denied" in err or "Connection refused" in err or "timed out" in err
        reason = "it won't let me in" if "Permission denied" in err else "it isn't answering"
        return {
            "summary": (
                f"I can't check the server's disk because {reason}."
                if refused
                else f"The disk check failed: {err[:120]}"
            ),
            "telemetry": {
                "title": "Server disk",
                "subtitle": target,
                "status": "warn",
                "metrics": [{"label": "SSH Error", "value": err[:40]}],
            },
        }

    parsed = parse_disk_output(stdout.decode("utf-8", errors="replace"))
    root = parsed["root"]
    top_dirs = parsed["top_dirs"]
    use_pct_str = root.get("use_pct", "unknown")
    avail_str = root.get("avail", "unknown")
    used_str = root.get("used", "unknown")
    size_str = root.get("size", "unknown")

    pct_num = 0
    if use_pct_str.endswith("%") and use_pct_str[:-1].isdigit():
        pct_num = int(use_pct_str[:-1])

    metrics = [
        {"label": "Root /", "value": f"{used_str} / {size_str} ({use_pct_str})"},
        {"label": "Available", "value": avail_str},
    ]
    for item in top_dirs[:3]:
        metrics.append({"label": item["path"], "value": item["size"]})

    top_note = f" Top directory is {top_dirs[0]['path']} at {top_dirs[0]['size']}." if top_dirs else ""
    summary = (
        f"The server's main disk is {use_pct_str} full with {avail_str} available.{top_note}"
    )

    return {
        "summary": summary,
        "telemetry": {
            "title": "Server disk",
            "subtitle": target,
            "status": "warn" if pct_num >= 85 else "ok",
            "metrics": metrics,
        },
        "data": parsed,
    }
