"""GPU telemetry tool for the machine Torva runs on, via nvidia-smi."""

from __future__ import annotations

import asyncio
from typing import Any

from server.config import Settings

TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "gpu_status",
        "description": (
            "Query the server's GPU: VRAM usage, GPU utilization, and temperature. "
            "Also shows a live GPU monitor on the screen, so use this when asked to show, display or make one."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
}

_CMD = [
    "nvidia-smi",
    "--query-gpu=memory.used,memory.total,utilization.gpu,temperature.gpu",
    "--format=csv,noheader,nounits",
]


def parse_nvidia_smi(output: str) -> dict[str, int]:
    """Parse first GPU line from nvidia-smi CSV output."""
    line = next((ln.strip() for ln in output.splitlines() if ln.strip()), "")
    parts = [p.strip() for p in line.split(",")]
    if len(parts) < 4:
        raise ValueError(f"Unexpected nvidia-smi output: {output!r}")
    return {
        "memory_used_mib": int(float(parts[0])),
        "memory_total_mib": int(float(parts[1])),
        "utilization_pct": int(float(parts[2])),
        "temperature_c": int(float(parts[3])),
    }


async def run(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Run nvidia-smi asynchronously and return summary plus telemetry card."""
    del args, settings
    try:
        proc = await asyncio.create_subprocess_exec(
            *_CMD,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=4.0)
    except FileNotFoundError:
        return {
            "summary": "nvidia-smi is not installed on this host.",
            "card": {"type": "gpu", "error": "nvidia-smi is not installed on this host."},
            "telemetry": {
                "title": "Server GPU",
                "subtitle": "Unavailable",
                "status": "warn",
                "metrics": [{"label": "Driver", "value": "nvidia-smi missing"}],
            },
        }
    except TimeoutError:
        return {
            "summary": "nvidia-smi timed out.",
            "card": {"type": "gpu", "error": "nvidia-smi timed out."},
            "telemetry": {
                "title": "Server GPU",
                "subtitle": "Timeout",
                "status": "warn",
                "metrics": [{"label": "Status", "value": "Timeout"}],
            },
        }

    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}"
        return {
            "summary": f"GPU check failed: {err}",
            "card": {"type": "gpu", "error": f"GPU check failed: {err[:80]}"},
            "telemetry": {
                "title": "Server GPU",
                "subtitle": "Error",
                "status": "warn",
                "metrics": [{"label": "Error", "value": err[:40]}],
            },
        }

    stats = parse_nvidia_smi(stdout.decode("utf-8", errors="replace"))
    used_gb = stats["memory_used_mib"] / 1024.0
    total_gb = stats["memory_total_mib"] / 1024.0
    util = stats["utilization_pct"]
    temp = stats["temperature_c"]
    status = "warn" if (temp >= 80 or util >= 90) else "ok"

    return {
        "summary": (
            f"The GPU is at {util} percent utilization, {temp} degrees Celsius, "
            f"using {used_gb:.1f} of {total_gb:.1f} gigabytes of VRAM."
        ),
        "telemetry": {
            "title": "Server GPU",
            "subtitle": "This server",
            "status": status,
            "metrics": [
                {"label": "VRAM", "value": f"{stats['memory_used_mib']} / {stats['memory_total_mib']} MiB"},
                {"label": "Utilization", "value": f"{util}%"},
                {"label": "Temperature", "value": f"{temp} C"},
            ],
        },
        "card": {"type": "gpu", "name": "Server", **stats},
        "data": stats,
    }
