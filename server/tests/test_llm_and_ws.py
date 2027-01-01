"""Tests for sentence chunking, LLM tool loop, REST API, and WebSocket barge-in."""

from __future__ import annotations

import asyncio
import json
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.config import Settings
from server.llm import LLMBrain, SentenceAccumulator, sanitize_spoken_text
from server.tool_loader import ToolRegistry


def test_sentence_accumulator_and_sanitization() -> None:
    """SentenceAccumulator handles decimals, IPs, abbreviations, and markdown stripping."""
    acc = SentenceAccumulator()
    chunks = ["Host 192.168.50.10 ", "uses **3.5** GB. ", "Dr. Smith is ", "online! Next"]
    out: list[str] = []
    for c in chunks:
        out.extend(acc.feed(c))
    tail = acc.flush()
    if tail:
        out.append(tail)

    assert out == [
        "Host 192.168.50.10 uses 3.5 GB.",
        "Dr. Smith is online!",
        "Next",
    ]
    assert sanitize_spoken_text("Hello **world** `code`") == "Hello world code"


@pytest.mark.asyncio
async def test_llm_streaming_tool_loop() -> None:
    """LLMBrain executes tool calls, emits telemetry, and streams sentences incrementally."""
    call_count = 0

    def sse_bytes(events: list[dict | str]) -> bytes:
        lines = []
        for ev in events:
            if ev == "[DONE]":
                lines.append("data: [DONE]\n\n")
            else:
                lines.append(f"data: {json.dumps(ev)}\n\n")
        return "".join(lines).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            body = sse_bytes([
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "tc1", "function": {"name": "desktop_pc", "arguments": "{\"wake\": false}"}}]}}]},
                "[DONE]",
            ])
        else:
            body = sse_bytes([
                {"choices": [{"delta": {"content": "The desktop PC is offline. "}}]},
                {"choices": [{"delta": {"content": "Let me know if you want me to wake it."}}]},
                "[DONE]",
            ])
        return httpx.Response(200, content=body, headers={"Content-Type": "text/event-stream"})

    settings = Settings(llm_base_url="http://mock-llm/v1", llm_fallback_url="")
    reg = ToolRegistry(settings)

    async def fake_execute(name: str, args: dict | None = None) -> dict:
        return {
            "summary": "The desktop PC at 192.168.50.50 is currently offline.",
            "telemetry": {"title": "Desktop PC", "subtitle": "192.168.50.50", "status": "offline", "metrics": []},
        }

    reg.execute = fake_execute  # type: ignore[method-assign]
    brain = LLMBrain(settings, reg)
    await brain._client.aclose()
    brain._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    sentences: list[str] = []
    telemetries: list[dict] = []

    async def on_sentence(s: str) -> None:
        sentences.append(s)

    async def on_telemetry(card: dict) -> None:
        telemetries.append(card)

    reply = await brain.run_turn("check my desktop", [], on_sentence, on_telemetry, asyncio.Event())
    await brain.close()

    assert call_count == 2
    assert len(telemetries) == 1
    assert telemetries[0]["title"] == "Desktop PC"
    assert sentences == [
        "The desktop PC is offline.",
        "Let me know if you want me to wake it.",
    ]
    assert "desktop PC is offline" in reply


def test_rest_and_websocket_router_and_barge_in() -> None:
    """Verify REST endpoints, WS timer route, and immediate cancel barge-in."""
    settings = Settings(wyoming_piper_host="", kokoro_base_url="")
    app = create_app(settings=settings, preload_stt=False)

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"
        tools = h.json()["tools"]
        builtin = [t for t in tools if not getattr(sys.modules.get(f"server.tools.{t}"), "SELF_BUILT", False)]
        # EXPECTED_TOOLS in test_tools.py pins the exact list; here only guard against a plugin failing to load.
        assert len(builtin) >= 26
        assert "calendar" in tools and "units" in tools
        assert "self_improve" in tools
        assert "sports" in tools
        assert "media_grabber" in tools
        assert "memory" in tools
        assert "capabilities" in tools

        wp = client.get("/api/wallpapers")
        assert wp.status_code == 200
        assert len(wp.json()["wallpapers"]) >= 3

        with client.websocket_connect("/ws") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "init"

            ws.send_json({"type": "text_query", "text": "set a 2 minute timer for tea"})
            seen_types = []
            for _ in range(10):
                msg = ws.receive_json()
                seen_types.append(msg["type"])
                if msg["type"] == "tts_done":
                    break
            assert "telemetry" in seen_types
            assert "tts_chunk" in seen_types
            assert "tts_done" in seen_types

            ws.send_json({"type": "cancel"})
            got_cancelled = False
            for _ in range(6):
                msg = ws.receive_json()
                if msg["type"] == "cancelled":
                    got_cancelled = True
                    break
            assert got_cancelled is True
