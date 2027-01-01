"""Says in plain words what .env is missing or has wrong: `python -m server.config_check`.

Problems stop something you asked for (exit code 1). Notes are features you left switched off.
"""
from __future__ import annotations

import os
import sys
from typing import Any

from pydantic import ValidationError

from server.config import ENV_OVERRIDES, ENV_PATH, Settings, load_runtime_config
from server.diagnostics import find_config_problems

# Settings field -> (.env variables, what stays off without them).
_OPTIONAL = (
    ("ha_url", "HA_URL and HA_TOKEN", "lights, switches and scenes (Home Assistant)"),
    ("jellyfin_url", "JELLYFIN_URL and JELLYFIN_API_KEY", "your own music and movies (Jellyfin)"),
    ("immich_url", "IMMICH_URL and IMMICH_API_KEY", "your photos on the idle screen (Immich)"),
    ("desktop_pc_ip", "DESKTOP_PC_IP and DESKTOP_PC_MAC", "checking and waking your PC"),
    ("server_ssh_target", "SERVER_SSH_TARGET", "disk checks on another machine"),
)


def check() -> tuple[list[str], list[str]]:
    """(problems, notes) for the current environment, .env and config.yaml."""
    problems: list[str] = []
    for name, (_path, read) in ENV_OVERRIDES.items():
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        try:
            read(raw)
        except ValueError as exc:
            text = str(exc)
            problems.append(text if text.startswith(name) else f"{name} should be a number, not {raw!r}")
    try:
        settings = Settings()
    except ValidationError as exc:
        return problems + [_plain(error) for error in exc.errors()], []

    cfg = load_runtime_config()
    problems += find_config_problems(settings, cfg)
    if not settings.llm_base_url and not (cfg.get("llm") or {}).get("endpoints"):
        problems.append(
            "LLM_BASE_URL is empty, so Torva can only do simple commands. Use any OpenAI-compatible address, for example "
            "http://ollama:11434/v1 for the bundled model"
        )
    notes = [f"{names} not set: {what} stay off" for field, names, what in _OPTIONAL if not getattr(settings, field)]
    loc = cfg.get("location") or {}
    if loc.get("latitude") in (None, "") or loc.get("longitude") in (None, ""):
        notes.append("TORVA_LATITUDE and TORVA_LONGITUDE not set: weather and directions need a place name every time")
    return problems, notes


def _plain(error: Any) -> str:
    name = str(error["loc"][0]).upper()
    kind = {"int_parsing": "a whole number", "float_parsing": "a number", "bool_parsing": "true or false"}.get(error["type"])
    return f"{name} should be {kind}, not {error['input']!r}" if kind else f"{name}: {error['msg']}"


def main() -> int:
    problems, notes = check()
    print(f"Settings file: {ENV_PATH}" + ("" if ENV_PATH.is_file() else " (not found; using environment variables only)"))
    for line in notes:
        print(f"  off      {line}.")
    for line in problems:
        print(f"  PROBLEM  {line}.")
    print(f"{len(problems)} problem(s). Fix them in the settings file, then start Torva again." if problems else "Configuration looks good.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
