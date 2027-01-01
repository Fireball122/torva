"""Desktop PC reachability check and Wake-on-LAN tool."""

from __future__ import annotations

import asyncio
import re
import socket
from typing import Any

from server.config import Settings

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "desktop_pc",
        "description": "Check if the desktop PC is online via ping, and optionally send a Wake-on-LAN magic packet.",
        "parameters": {
            "type": "object",
            "properties": {
                "wake": {
                    "type": "boolean",
                    "description": "If true, send a Wake-on-LAN magic packet to turn the desktop PC on.",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
}


def build_magic_packet(mac_address: str) -> bytes:
    """Build a 102-byte Wake-on-LAN magic packet from a MAC string."""
    hex_digits = re.sub(r"[^0-9A-Fa-f]", "", mac_address)
    if len(hex_digits) != 12:
        raise ValueError(f"Invalid MAC address: {mac_address!r}")
    mac_bytes = bytes.fromhex(hex_digits)
    return b"\xff" * 6 + mac_bytes * 16


def send_wol(mac_address: str, broadcast_ip: str = "255.255.255.255", port: int = 9) -> None:
    """Send UDP Wake-on-LAN magic packet."""
    packet = build_magic_packet(mac_address)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast_ip, port))


async def ping_host(ip: str, timeout_s: int = 1) -> bool:
    """Return True if host responds to a single ICMP ping."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping",
            "-c",
            "1",
            "-W",
            str(timeout_s),
            ip,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=timeout_s + 2.0)
        return proc.returncode == 0
    except (FileNotFoundError, TimeoutError):
        return False


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Ping desktop PC and optionally transmit Wake-on-LAN magic packet."""
    wake = bool(args.get("wake", False))
    ip = settings.desktop_pc_ip
    mac = settings.desktop_pc_mac
    broadcast = settings.desktop_pc_broadcast

    online = await ping_host(ip)
    wol_sent = False
    if wake and not online and not mac:
        return {"summary": "I can't wake it yet. Add its MAC address to Torva's settings file.", "not_set_up": ["DESKTOP_PC_MAC"]}
    if wake and not online:
        await asyncio.to_thread(send_wol, mac, broadcast, 9)
        wol_sent = True
    elif wake and online:
        # Still honor explicit wake only if offline; report already awake
        wol_sent = False

    if online:
        summary = f"The desktop PC at {ip} is online."
    elif wol_sent:
        summary = f"The desktop PC at {ip} is offline, and I sent a Wake-on-LAN packet to {mac}."
    else:
        summary = f"The desktop PC at {ip} is currently offline."

    return {
        "summary": summary,
        "telemetry": {
            "title": "Desktop PC",
            "subtitle": ip,
            "status": "ok" if online else ("warn" if wol_sent else "offline"),
            "metrics": [
                {"label": "State", "value": "Online" if online else "Offline"},
                {"label": "MAC", "value": mac},
                {"label": "Wake-on-LAN", "value": f"Sent to {broadcast}:9" if wol_sent else "Not sent"},
            ],
        },
        "data": {"ip": ip, "mac": mac, "online": online, "wol_sent": wol_sent},
    }
