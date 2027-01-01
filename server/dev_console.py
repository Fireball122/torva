"""Developer console: a live copy of the display plus injectors, mounted only when TORVA_DEV=1.

The production server never imports the routes (DEV_MODE is False there), so nothing here can reach the Echo.
A dev instance is its own process with its own data folder, no Home Assistant token and the model switched off
until you switch it on from the page.
"""
from __future__ import annotations

import collections
import itertools
import json
import os
import re
import socket
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response

DEV_MODE = os.environ.get("TORVA_DEV") == "1"
PREVIEW_DEVICE = "dev-preview"
AI_OFF_MESSAGE = "AI is switched off on this dev instance."
DEVTOOLS_DIR = Path(__file__).resolve().parent / "devtools"

_FRAMES: collections.deque[dict[str, Any]] = collections.deque(maxlen=600)
_SEQ = itertools.count(1)
_QUIET_TYPES = {"mic_rms", "pong", "ping"}
_SECRET_KEY = re.compile(r"key|token|secret|passw|credential", re.IGNORECASE)
_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_DEVICE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_FRAME_BYTES = 1_000_000
_PERSONA_IDS = ("straight", "relaxed", "wild")


def _shorten(value: Any) -> Any:
    """Keep log rows readable: long strings (audio, base64 art) become a length marker."""
    if isinstance(value, str) and len(value) > 240:
        return f"<{len(value)} chars>"
    if isinstance(value, dict):
        return {k: _shorten(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shorten(v) for v in value[:40]]
    return value


def record_frame(direction: str, device_id: str | None, payload: dict[str, Any]) -> None:
    """Remember a frame sent to (out) or received from (in) a display socket."""
    kind = str(payload.get("type") or "?")
    if kind in _QUIET_TYPES:
        return
    body = json.dumps(_shorten(payload), default=str)
    _FRAMES.append(
        {
            "seq": next(_SEQ),
            "t": time.time(),
            "dir": direction,
            "device": device_id or "untagged",
            "type": kind,
            "body": body[:6000],
        }
    )


def mask_secrets(value: Any, key: str = "") -> Any:
    """Copy of a config tree with anything that looks like a credential replaced by ***."""
    if isinstance(value, dict):
        return {k: mask_secrets(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_secrets(v, key) for v in value]
    if value and _SECRET_KEY.search(key):
        return "***"
    return value


def register_dev_routes(app: FastAPI, runtime: Any, card_defaults: dict[str, Any]) -> None:
    def _static_state() -> dict[str, Any]:
        from server.main import STATIC_DIR, compute_ui_hash

        index = STATIC_DIR / "index.html"
        return {
            "ui_hash": compute_ui_hash(),
            "built_at": index.stat().st_mtime if index.exists() else None,
        }

    @app.get("/dev")
    async def dev_page() -> FileResponse:
        return FileResponse(DEVTOOLS_DIR / "dev.html")

    @app.get("/api/dev/ui_version")
    async def dev_ui_version() -> dict[str, Any]:
        return {**_static_state(), "connected_displays": runtime.hub.ui_devices()}

    @app.get("/api/dev/info")
    async def dev_info() -> dict[str, Any]:
        from server.ui_theme import THEMES

        tools = [
            {
                "name": t.get("function", {}).get("name"),
                "description": t.get("function", {}).get("description"),
            }
            for t in runtime.registry.openai_tools()
        ]
        return {
            "host": socket.gethostname(),
            "preview_device": PREVIEW_DEVICE,
            "version": "3.0.0-dev",
            "ai": {
                "enabled": not runtime.llm.blocked,
                "base_url": runtime.settings.llm_base_url,
                "model": runtime.settings.llm_model,
            },
            "ha_enabled": bool(getattr(runtime.settings, "ha_token", "")),
            "tools": tools,
            "cards": sorted(card_defaults.keys()),
            "themes": list(THEMES),
            "connected_displays": runtime.hub.ui_devices(),
            "data_dir": runtime.cfg.get("_data_dir_abs"),
            **_static_state(),
        }

    @app.post("/api/dev/ai")
    async def dev_ai(payload: dict[str, Any]) -> dict[str, Any]:
        enabled = bool(payload.get("enabled"))
        runtime.llm.blocked = "" if enabled else AI_OFF_MESSAGE
        return {"enabled": enabled}

    @app.post("/api/dev/push")
    async def dev_push(payload: dict[str, Any]) -> dict[str, Any]:
        frame = payload.get("frame")
        if not isinstance(frame, dict) or not _TYPE_RE.match(str(frame.get("type") or "")):
            raise HTTPException(status_code=422, detail="frame must be an object with a snake_case string type")
        if len(json.dumps(frame, default=str)) > _MAX_FRAME_BYTES:
            raise HTTPException(status_code=413, detail="frame too large")
        target = str(payload.get("device_id") or PREVIEW_DEVICE)
        if not _DEVICE_RE.match(target):
            raise HTTPException(status_code=422, detail="invalid device_id")
        await runtime.hub.broadcast(frame, kinds=("ui",), device_id=target)
        return {"sent": True, "target": target, "reached": target in runtime.hub.ui_devices()}

    @app.post("/api/dev/tool")
    async def dev_tool(payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("tool") or "")
        if name not in runtime.registry.names():
            raise HTTPException(status_code=404, detail=f"Unknown tool: {name}")
        args = payload.get("args") or {}
        if not isinstance(args, dict):
            raise HTTPException(status_code=422, detail="args must be an object")
        result = await runtime.registry.execute(name, args)
        card = result.get("card") or result.get("telemetry")
        if isinstance(card, dict) and payload.get("push", True):
            await runtime.hub.broadcast({"type": "card", "card": card}, kinds=("ui",), device_id=PREVIEW_DEVICE)
        return result

    @app.get("/api/dev/frames")
    async def dev_frames(after: int = 0, limit: int = 300) -> dict[str, Any]:
        rows = [f for f in _FRAMES if f["seq"] > after][-max(1, min(limit, 600)):]
        return {"frames": rows, "last": rows[-1]["seq"] if rows else after}

    @app.post("/api/dev/frames/clear")
    async def dev_frames_clear() -> dict[str, bool]:
        _FRAMES.clear()
        return {"cleared": True}

    # ------------------------------------------------------------- voice audition (proxied to the main server)
    upstream = os.environ.get("TORVA_UPSTREAM", "http://127.0.0.1:8765").rstrip("/")

    async def _forward(method: str, path: str, payload: dict[str, Any] | None = None) -> Response:
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                if method == "GET":
                    resp = await client.get(f"{upstream}{path}")
                else:
                    resp = await client.post(f"{upstream}{path}", json=payload or {})
        except httpx.HTTPError:
            return JSONResponse({"detail": "Torva server unreachable"}, status_code=502)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/octet-stream"),
        )

    @app.get("/api/dev/voice/voices")
    async def dev_voice_voices() -> Response:
        return await _forward("GET", "/api/tts/voices")

    @app.post("/api/dev/voice/preview")
    async def dev_voice_preview(payload: dict[str, Any]) -> Response:
        return await _forward("POST", "/api/tts/preview", payload)

    def _picks_path() -> Path:
        return Path(str(runtime.cfg["_data_dir_abs"])) / "voice_picks.json"

    @app.get("/api/dev/voice/picks")
    async def dev_voice_picks_get() -> dict[str, Any]:
        path = _picks_path()
        if not path.exists():
            return {"favorites": [], "personas": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"favorites": [], "personas": {}}
        return data if isinstance(data, dict) else {"favorites": [], "personas": {}}

    @app.post("/api/dev/voice/picks")
    async def dev_voice_picks_post(payload: dict[str, Any]) -> dict[str, Any]:
        favorites = payload.get("favorites", [])
        personas = payload.get("personas", {})
        if not isinstance(favorites, list) or not all(isinstance(f, str) and len(f) <= 80 for f in favorites):
            raise HTTPException(status_code=422, detail="favorites must be a list of strings")
        if not isinstance(personas, dict):
            raise HTTPException(status_code=422, detail="personas must be an object")
        for pid, pick in personas.items():
            if pid not in _PERSONA_IDS:
                raise HTTPException(status_code=422, detail=f"unknown persona {pid}")
            if not isinstance(pick, dict) or not isinstance(pick.get("voice"), str) or len(pick["voice"]) > 120:
                raise HTTPException(status_code=422, detail="each persona needs a voice string")
            try:
                speed = float(pick.get("speed", 1.0))
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail="speed must be a number") from None
            if not 0.7 <= speed <= 1.3:
                raise HTTPException(status_code=422, detail="speed must be between 0.7 and 1.3")
        clean = {
            "favorites": favorites,
            "personas": {pid: {"voice": p["voice"], "speed": float(p.get("speed", 1.0))} for pid, p in personas.items()},
        }
        path = _picks_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(clean, indent=2), encoding="utf-8")
        return {"saved": True}

    @app.get("/api/dev/config")
    async def dev_config() -> dict[str, Any]:
        cfg = {k: v for k, v in runtime.cfg.items() if not str(k).startswith("_")}
        return mask_secrets(cfg)
